"""Audit the OpenProject corpus or score/compare bound real-service recordings."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.evaluation_artifacts import write_once
from backend.openproject_evaluation import audit, compare, score
from scripts.prepare_openproject_evaluation import DEFAULT_OUTPUT


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("audit", "score", "compare"))
    parser.add_argument("--cases", type=Path, default=DEFAULT_OUTPUT / "cases.jsonl")
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--experiment", choices=("pipeline", "splitter"), default="pipeline")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("Output exists; choose a new run path")
    if args.action != "audit" and not args.runs:
        parser.error("--runs is required")
    if args.action == "compare" and not args.baseline:
        parser.error("--baseline is required")
    try:
        if args.action == "audit":
            result = audit(args.cases)
        elif args.action == "score":
            result = score(args.cases, json.loads(args.runs.read_bytes()))
        else:
            result = compare(args.cases, json.loads(args.baseline.read_bytes()),
                             json.loads(args.runs.read_bytes()), args.experiment)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {"status": "invalid", "error": str(exc), "release_approved": False}
    write_once(args.output, result)
    print(json.dumps({"output": str(args.output), "status": result.get("status", "measured"),
                      "metrics": result.get("metrics"), "error": result.get("error")}, ensure_ascii=False))
    return 1 if result.get("status") == "invalid" else 0


if __name__ == "__main__":
    raise SystemExit(main())
