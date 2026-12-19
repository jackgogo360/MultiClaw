"""CLI runner for MultiClaw agent evaluation benchmarks."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from multiclaw.evals.harness import run_offline_evals, run_online_evals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MultiClaw evaluation benchmarks")
    parser.add_argument("--mode", choices=("offline", "online"), default="offline")
    parser.add_argument("--scenarios", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--min-pass-rate", type=float, default=1.0)
    parser.add_argument("--base-url", default=os.environ.get("MULTICLAW_EVAL_BASE_URL", ""))
    parser.add_argument("--model", default=os.environ.get("MULTICLAW_EVAL_MODEL", "gpt-4o-mini"))
    args = parser.parse_args(argv)

    if args.mode == "offline":
        report = asyncio.run(run_offline_evals(args.scenarios))
    else:
        api_key = os.environ.get("MULTICLAW_EVAL_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        if not args.base_url or not api_key:
            print(
                "Online eval mode requires --base-url (or MULTICLAW_EVAL_BASE_URL) and API key.",
                file=sys.stderr,
            )
            return 2
        report = asyncio.run(
            run_online_evals(
                base_url=args.base_url,
                api_key=api_key,
                model=args.model,
            )
        )

    payload = json.dumps(report.to_dict(), indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")

    print(payload)
    if report.pass_rate < args.min_pass_rate:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
