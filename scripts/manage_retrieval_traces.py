"""Inspect integrity/replay or prune expired artifacts without any model calls."""
import argparse
import json
from pathlib import Path

from backend.retrieval_trace import digest, replay_trace
from backend.retrieval_trace_store import prune_expired


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="Trusted exported trace or server artifact")
    parser.add_argument("--prune-expired", action="store_true")
    args = parser.parse_args()
    if args.replay:
        value = json.loads(args.replay.read_text(encoding="utf-8"))
        if "payload" in value:
            if digest(value["payload"]) != value["payload_hash"]:
                raise SystemExit("Artifact hash mismatch")
            value = value["payload"]
        report = replay_trace(value)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["valid"] else 1
    if args.prune_expired:
        print(json.dumps({"removed": prune_expired()}))
        return 0
    parser.error("Choose --replay or --prune-expired")


if __name__ == "__main__":
    raise SystemExit(main())
