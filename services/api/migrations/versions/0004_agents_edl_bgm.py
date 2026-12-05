"""Add the phase 6-8 tables: preset BGM library, agent audit trail, EDL versions."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "0004_agents_edl_bgm"
# Parent is ``0003_creative_events_reshoot.py``; revisions are keyed by their id
# ("0001" ... "0003_creative_events_reshoot"), so the linked value must match that
# file's ``revision`` string exactly.
down_revision = "0003_creative_events_reshoot"
branch_labels = None
depends_on = None


def _tables():
    # Reuse the frozen snapshots instead of reflecting a live connection, so
    # ``alembic upgrade --sql`` also works offline and the DDL is reviewable.
    snapshots = Path(__file__).parents[1] / "snapshots"
    foundation = run_path(str(snapshots / "foundation_schema.py"))["metadata"]
    phase_two = run_path(str(snapshots / "phase_two_schema.py"))["phase_two_schema"]
    phase_three = run_path(str(snapshots / "phase_three_schema.py"))["phase_three_schema"]
    phase_six = run_path(str(snapshots / "phase_six_schema.py"))["phase_six_schema"]
    phase_two(foundation)
    phase_three(foundation)
    return phase_six(foundation)


def upgrade():
    for table in _tables():
        table.create(op.get_bind())


def downgrade():
    # Destructive: drops the phase 6-8 tables. Back up before downgrading.
    bind = op.get_bind()
    for table in reversed(_tables()):
        table.drop(bind)
