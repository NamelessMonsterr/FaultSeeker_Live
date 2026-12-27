"""Subprocess entry point: runs one analysis and reports through stdout markers.

Each run executes in its own process so that it can be cancelled, so its secrets live only in
that process's environment, and so a crash cannot take the web server down.
"""
import argparse
import json
import os
import sys
import traceback

MARKER = "##FS##"


def emit(payload: dict):
    print(f"{MARKER} {json.dumps(payload)}", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hash", required=True)
    parser.add_argument("--chain", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--carry-out", default="")
    parser.add_argument("--carry-in", default="")
    parser.add_argument("--carry-in-label", default="")
    parser.add_argument("--work-dir", default="")
    args = parser.parse_args(argv)

    # This run's own scratch root. Two runs in one service share the repository, and the source downloader deletes its
    # output folder after every address, so a run without a private root deletes another run's files mid-parse.
    if args.work_dir:
        os.makedirs(args.work_dir, exist_ok=True)
        os.environ["FAULTSEEKER_WORK_DIR"] = args.work_dir

    emit({"event": "start"})
    try:
        from faultseeker.core.config import FaultSeekerConfig
        from faultseeker.core.pipeline import FaultSeekerPipeline

        pipeline = FaultSeekerPipeline(config=FaultSeekerConfig(
            forensics_model=args.model, function_analysis_model=args.model,
            carry_out=args.carry_out, carry_in=args.carry_in, carry_in_label=args.carry_in_label,
            **({"cache_dir": os.path.join(args.work_dir, "cache")} if args.work_dir else {})))
        result = pipeline.analyze_transaction(txn_hash=args.hash, chain=args.chain)
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, default=str)
        os.replace(tmp, args.out)
        emit({"event": "result"})
        return 0
    except Exception as exc:  # noqa: BLE001 - report every failure to the supervisor
        traceback.print_exc()
        emit({"event": "error", "type": type(exc).__name__, "message": str(exc)[:500]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
