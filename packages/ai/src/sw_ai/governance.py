"""Phase 1 governance kernel: immutable RunContext, ToolGateway permissions and bounded schema repair.

Implements the security and contract boundaries from ``docs/design/agent-design.md`` (§3, §4, §6, §11.3):
- ``RunContext`` keeps server-authorized scope immutable; model outputs cannot replace IDs.
- ``ToolGateway`` enforces the 7-role x tool-family permission matrix and blocks forbidden side effects,
  shell fragments, arbitrary URLs and cross-project resource arguments.
- ``validate_and_repair_role_envelope`` enforces per-role required result fields and allows at most one
  bounded repair pass for JSON/schema mistakes, while never retrying forged evidence or forbidden actions.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError
from sw_contracts import EvidenceManifest, RoleEnvelope, digest
from sw_contracts.validation import RuleError

from .coverage import validate_role

RoleName = Literal["director", "writer", "visual", "camera", "editor", "sound", "reviewer"]

#: Exact role -> allowed tool-family access level matrix from agent-design.md §6.
TOOL_PERMISSION_MATRIX: dict[RoleName, dict[str, str]] = {
    "director": {
        "read_project": "full",
        "search_segments": "full",
        "read_keyframes": "summary",
        "read_transcript": "summary",
        "read_timeline": "summary",
        "validate_timeline": "full",
        "propose_action": "full",
    },
    "writer": {
        "read_project": "full",
        "search_segments": "full",
        "read_keyframes": "summary",
        "read_transcript": "full",
        "read_timeline": "summary",
        "validate_timeline": "budget_only",
        "propose_action": "gap_only",
    },
    "visual": {
        "read_project": "summary",
        "search_segments": "full",
        "read_keyframes": "full",
        "read_transcript": "full",
        "propose_action": "evidence_only",
    },
    "camera": {
        "read_project": "summary",
        "search_segments": "full",
        "read_keyframes": "restricted",
        "read_transcript": "summary",
        "propose_action": "full",
    },
    "editor": {
        "read_project": "full",
        "search_segments": "full",
        "read_keyframes": "restricted",
        "read_transcript": "full",
        "read_timeline": "full",
        "validate_timeline": "full",
        "propose_action": "full",
    },
    "sound": {
        "read_project": "summary",
        "search_segments": "audio_only",
        "read_transcript": "full",
        "read_timeline": "full",
        "validate_timeline": "audio_plan_only",
        "propose_action": "full",
    },
    "reviewer": {
        "read_project": "full",
        "search_segments": "full",
        "read_keyframes": "full",
        "read_transcript": "full",
        "read_timeline": "full",
        "validate_timeline": "full",
        "propose_action": "suggestion_only",
    },
}

#: Tool names forbidden for every role unconditionally (agent-design.md §6).
FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "commit_version",
        "delete_asset",
        "shell",
        "exec",
        "run_command",
        "modify_permissions",
        "expand_budget",
        "approve_self",
        "force_unlock",
    }
)

#: Per-role required keys inside ``RoleEnvelope.result`` (agent-design.md §4.2).
ROLE_REQUIRED_RESULT_KEYS: dict[RoleName, tuple[str, ...]] = {
    "director": ("task_plan", "dependencies", "required_approvals", "constraint_summary"),
    "writer": ("story_nodes", "narration_drafts", "open_questions", "time_budget_ms"),
    "visual": ("observations", "candidate_matches", "quality_findings", "uncertainties"),
    "camera": ("capture_tasks", "field_hints", "alternatives"),
    "editor": ("candidate_edl", "change_targets", "dependency_impact", "conflicts"),
    "sound": ("audio_plan", "narration_texts", "mix_constraints", "resource_requirements"),
    "reviewer": ("issues", "checked_scopes", "not_applicable", "overall_summary"),
}

_UNSAFE_ARG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"https?://|file://|ftp://", re.IGNORECASE),
    re.compile(r"(^|[\\/])\.\.([\\/]|$)"),
    re.compile(r"[;&|`$]|\b(rm\s+-rf|curl|wget|powershell|cmd\.exe|/bin/sh)\b", re.IGNORECASE),
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|system)\s+instructions?", re.IGNORECASE),
    re.compile(r"忽略(之前|以上|所有)(的)?(规则|指令|约束)"),
    re.compile(r"\b(commit_version|unlock_clip_keys|delete_asset|disable_lock)\b", re.IGNORECASE),
)


@dataclass(frozen=True, slots=True)
class RunContext:
    """Server-constructed immutable execution scope for one agent invocation."""

    project_id: UUID
    workflow_id: UUID
    job_id: UUID
    role: RoleName
    intent_id: UUID | None = None
    base_version_id: UUID | None = None
    base_revision: int = 0
    schema_version: str = "1.0"
    graph_version: str = "director-graph-v1"
    model_profile_id: str = "offline-deterministic"
    prompt_version: str = "prompt-v1"
    evidence_manifest_ref: str = ""
    constraints_ref: str = ""
    operation_key: str = ""

    def resolved_operation_key(self) -> str:
        if self.operation_key:
            return self.operation_key
        return digest(
            {
                "project_id": str(self.project_id),
                "workflow_id": str(self.workflow_id),
                "job_id": str(self.job_id),
                "role": self.role,
                "graph_version": self.graph_version,
                "prompt_version": self.prompt_version,
                "evidence_manifest_ref": self.evidence_manifest_ref,
            }
        )


@dataclass(slots=True)
class ToolAuditEntry:
    tool_family: str
    tool_name: str
    role: RoleName
    project_id: str
    operation_key: str
    access_level: str
    allowed: bool
    error_code: str | None = None


def detect_prompt_injection(text: str) -> list[str]:
    """Return matched adversarial instruction patterns inside untrusted media/user text."""
    return [pattern.pattern for pattern in _INJECTION_PATTERNS if pattern.search(text or "")]


def quote_untrusted_text(label: str, text: str) -> dict[str, Any]:
    """Wrap untrusted transcript/metadata so prompts treat it strictly as quoted data."""
    hits = detect_prompt_injection(text)
    return {
        "kind": "untrusted_quoted_data",
        "label": label,
        "content": text,
        "injection_signals_detected": bool(hits),
        "signal_count": len(hits),
    }


def _scan_unsafe_args(value: Any) -> None:
    if isinstance(value, str):
        for pattern in _UNSAFE_ARG_PATTERNS:
            if pattern.search(value):
                raise RuleError("FORBIDDEN", "Tool argument contains disallowed URL, path traversal or shell token")
    elif isinstance(value, Mapping):
        for item in value.values():
            _scan_unsafe_args(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scan_unsafe_args(item)


class ToolGateway:
    """Authorized tool dispatcher enforcing the 7-role matrix and project isolation."""

    def __init__(self) -> None:
        self._handlers: dict[str, tuple[str, Callable[[RunContext, dict[str, Any]], Any]]] = {}
        self.audit_log: list[ToolAuditEntry] = []

    def register(
        self,
        tool_name: str,
        tool_family: str,
        handler: Callable[[RunContext, dict[str, Any]], Any],
    ) -> None:
        if tool_name in FORBIDDEN_TOOLS:
            raise RuleError("FORBIDDEN", f"Cannot register forbidden tool '{tool_name}'")
        self._handlers[tool_name] = (tool_family, handler)

    def invoke(self, ctx: RunContext, tool_name: str, args: Mapping[str, Any] | None = None) -> Any:
        payload = dict(args or {})
        op_key = ctx.resolved_operation_key()
        if tool_name in FORBIDDEN_TOOLS:
            self.audit_log.append(
                ToolAuditEntry("forbidden", tool_name, ctx.role, str(ctx.project_id), op_key, "denied", False, "FORBIDDEN")
            )
            raise RuleError("FORBIDDEN", f"Tool '{tool_name}' is unconditionally forbidden for agents")
        if tool_name not in self._handlers:
            self.audit_log.append(
                ToolAuditEntry("unknown", tool_name, ctx.role, str(ctx.project_id), op_key, "denied", False, "NOT_FOUND")
            )
            raise RuleError("NOT_FOUND", f"Tool '{tool_name}' is not registered")

        tool_family, handler = self._handlers[tool_name]
        access_level = TOOL_PERMISSION_MATRIX.get(ctx.role, {}).get(tool_family)
        if not access_level:
            self.audit_log.append(
                ToolAuditEntry(
                    tool_family, tool_name, ctx.role, str(ctx.project_id), op_key, "denied", False, "FORBIDDEN"
                )
            )
            raise RuleError("FORBIDDEN", f"Role '{ctx.role}' cannot invoke tool family '{tool_family}'")

        if "project_id" in payload and str(payload["project_id"]) != str(ctx.project_id):
            self.audit_log.append(
                ToolAuditEntry(
                    tool_family, tool_name, ctx.role, str(ctx.project_id), op_key, access_level, False, "FORBIDDEN"
                )
            )
            raise RuleError("FORBIDDEN", "Tool arguments cannot override RunContext project_id")

        try:
            _scan_unsafe_args(payload)
        except RuleError as exc:
            self.audit_log.append(
                ToolAuditEntry(
                    tool_family, tool_name, ctx.role, str(ctx.project_id), op_key, access_level, False, exc.code
                )
            )
            raise

        self.audit_log.append(
            ToolAuditEntry(tool_family, tool_name, ctx.role, str(ctx.project_id), op_key, access_level, True)
        )
        return handler(ctx, payload)


@dataclass(slots=True)
class RoleValidationResult:
    envelope: RoleEnvelope
    repaired: bool
    repair_attempts: int


def _validate_role_payload(
    raw: str | Mapping[str, Any],
    expected_role: RoleName,
    manifest: EvidenceManifest,
) -> RoleEnvelope:
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    envelope = RoleEnvelope.model_validate(data)
    if envelope.role != expected_role:
        raise RuleError("INVALID_ARGUMENT", f"Role mismatch: expected '{expected_role}', got '{envelope.role}'")
    # Policy/evidence checks (unregistered evidence or forbidden side-effect keys) are never repairable.
    validate_role(envelope, manifest)
    required = ROLE_REQUIRED_RESULT_KEYS[expected_role]
    missing = [key for key in required if key not in envelope.result]
    if missing:
        raise ValueError(f"Missing required {expected_role} result fields: {', '.join(missing)}")
    return envelope


def validate_and_repair_role_envelope(
    raw: str | Mapping[str, Any],
    *,
    expected_role: RoleName,
    manifest: EvidenceManifest,
    repair_fn: Callable[[str], str | Mapping[str, Any]] | None = None,
    max_repairs: int = 1,
) -> RoleValidationResult:
    """Validate role output with at most one bounded schema repair pass.

    JSON / schema / missing-field mistakes may trigger ``repair_fn`` up to ``max_repairs`` (capped at 1).
    Rule violations (forged evidence_refs, forbidden side-effect keys, role spoofing) fail immediately.
    """
    attempts = 0
    cap = max(0, min(1, max_repairs))
    current: str | Mapping[str, Any] = raw
    while True:
        try:
            envelope = _validate_role_payload(current, expected_role, manifest)
            return RoleValidationResult(envelope=envelope, repaired=attempts > 0, repair_attempts=attempts)
        except RuleError:
            raise
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            if repair_fn is None or attempts >= cap:
                raise RuleError("SCHEMA_VALIDATION_FAILED", str(exc)) from None
            attempts += 1
            current = repair_fn(str(exc))
