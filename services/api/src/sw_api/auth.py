import hashlib
import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import unquote
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi.security import HTTPBearer
from sqlalchemy import insert

from sw_contracts import Contract
from sw_contracts.validation import RuleError

from .db import now, sessions

passwords = PasswordHasher()
bearer_auth = HTTPBearer(scheme_name="BearerAuth", bearerFormat="JWT", auto_error=False)

_QUERY_PARAMETER = re.compile(r"([?&])([^=&?#\s\"'<>]+)=([^&#\s\"'<>]+)")


def _redact_tokens(value: str) -> str:
    def redact(match: re.Match[str]) -> str:
        if unquote(match[2]).lower() == "token":
            return f"{match[1]}token=[REDACTED]"
        return match[0]

    return _QUERY_PARAMETER.sub(redact, value)


class ScopedTokenResponse(Contract):
    token: str
    expires_in: int


class TokenQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's access formatter unpacks the original arguments.
        if isinstance(record.args, tuple):
            record.args = tuple(
                _redact_tokens(value) if isinstance(value, str) else value
                for value in record.args
            )
        message = record.getMessage()
        redacted = _redact_tokens(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


def install_token_redaction() -> None:
    for name in ("uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, TokenQueryFilter) for item in logger.filters):
            logger.addFilter(TokenQueryFilter())


def decode_token(token: str, secret: str, *, audience: str) -> tuple[str, dict]:
    try:
        claims = jwt.decode(
            token, secret, algorithms=["HS256"], audience=audience, issuer="shadowweave",
            options={"require": ["sub", "exp"], "strict_aud": True},
        )
        return str(UUID(claims["sub"])), claims
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        raise RuleError("UNAUTHENTICATED", "A valid token is required") from None


def access_identity(headers, secret: str) -> str:
    scheme, _, token = headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise RuleError("UNAUTHENTICATED", "A valid access token is required")
    try:
        uid, _ = decode_token(token, secret, audience="shadowweave-api")
    except RuleError:
        raise RuleError("UNAUTHENTICATED", "A valid access token is required") from None
    return uid


def verify_password(stored, supplied):
    try:
        return passwords.verify(stored, supplied)
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue_tokens(db, user_id, client_kind, secret, family=None):
    current = now()
    access = jwt.encode(
        {
            "sub": user_id,
            "iat": current,
            "exp": current + timedelta(minutes=15),
            "iss": "shadowweave",
            "aud": "shadowweave-api",
        },
        secret,
        algorithm="HS256",
    )
    refresh = secrets.token_urlsafe(48)
    db.execute(
        insert(sessions).values(
            user_id=user_id,
            token_hash=token_hash(refresh),
            family_id=family or str(uuid4()),
            expires_at=current + timedelta(days=7),
            client_kind=client_kind,
        )
    )
    return {"access_token": access, "token_type": "bearer", "expires_in": 900}, refresh
