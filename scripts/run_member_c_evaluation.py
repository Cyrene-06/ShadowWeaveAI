"""CLI runner for Member C Phase 8 offline five-scenario evaluation and ablation harness."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for rel in ("packages/contracts/src", "packages/ai/src"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from sw_ai.evaluation_harness import run_five_scenario_ablation  # noqa: E402


def _git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip() or "unknown"
    except Exception:
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Member C offline five-scenario ablation benchmark.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic seed metadata.")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON report path.")
    args = parser.parse_args()

    report = run_five_scenario_ablation(seed=args.seed, code_commit=_git_head())
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
        print(f"Wrote evaluation report to {args.out}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
