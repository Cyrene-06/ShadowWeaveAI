"""Add the phase 3-5 creative tables: life events, embeddings, intents and storyboards."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "0003_creative_events_reshoot"
# Parent is ``0002_media_catalog.py``; this repo keys revisions by their short id
# ("0001", "0002"), so the linked value is "0002". Changing it to the file name would
# break every database whose ``alembic_version`` already holds "0002".
down_revision = "0002"
branch_labels = None
depends_on = None


def _tables():
    # Reuse the frozen snapshots instead of reflecting a live connection, so
    # ``alembic upgrade --sql`` also works offline and the DDL is reviewable.
    snapshots = Path(__file__).parents[1] / "snapshots"
    foundation = run_path(str(snapshots / "foundation_schema.py"))["metadata"]
    phase_two = run_path(str(snapshots / "phase_two_schema.py"))["phase_two_schema"]
    phase_three = run_path(str(snapshots / "phase_three_schema.py"))["phase_three_schema"]
    phase_two(foundation)
    return phase_three(foundation)


def upgrade():
    for table in _tables():
        table.create(op.get_bind())


def downgrade():
    # Destructive: drops the phase 3-5 creative tables. Back up before downgrading.
    bind = op.get_bind()
    for table in reversed(_tables()):
        table.drop(bind)
