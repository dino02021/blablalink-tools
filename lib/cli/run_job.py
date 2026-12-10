# -*- coding: utf-8 -*-
"""CLI entrypoint for headless jobs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Callable

from ..jobs.common import JobResult
from ..jobs.moon_shadow_transport import moon_shadow_target_from_actions
from ..jobs.nikke_batch_download import run_nikke_batch_download
from ..jobs.nikke_pipeline import run_nikke_pipeline
from ..jobs.nikke_receipt import REPORT_STATES
from ..jobs.nikke_upload import run_nikke_upload
from ..jobs.sync_upload import run_sync_upload
from ..jobs.union_raid_download import run_union_raid_download
from ..jobs.union_raid_pipeline import run_union_raid_pipeline
from ..jobs.union_raid_upload import run_union_raid_upload


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run BlaBlaLink headless jobs.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON result.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_union_download = sub.add_parser("union-raid-download", help="Download union raid data.")
    p_union_download.add_argument("--account", default="", help="Account slug.")
    p_union_download.add_argument("--season", default="", help="Optional season id.")

    p_union_upload = sub.add_parser("union-raid-upload", help="Upload union raid data.")
    p_union_upload.add_argument("--account", default="", help="Account slug.")
    p_union_upload.add_argument("--month", required=True, help="Month text, e.g. 2026/04.")
    p_union_upload.add_argument("--data-file", default="", help="Union raid data file.")
    p_union_upload.add_argument("--sheet-id", default="", help="Override sheet id.")

    p_union_pipeline = sub.add_parser("union-raid-pipeline", help="Run union raid pipeline.")
    p_union_pipeline.add_argument("--mode", default="download", help="download or full.")
    p_union_pipeline.add_argument("--scope", default="single", help="single or all.")
    p_union_pipeline.add_argument("--account", default="", help="Account slug for single scope.")
    p_union_pipeline.add_argument("--month", default="", help="Month text for full mode.")
    p_union_pipeline.add_argument("--season", default="", help="Optional season id for download.")

    p_nikke_batch = sub.add_parser("nikke-batch-download", help="Batch download Nikke data.")
    p_nikke_batch.add_argument("--account", default="", help="Account slug.")

    p_nikke_pipeline = sub.add_parser("nikke-pipeline", help="Run Nikke download and upload pipeline.")
    p_nikke_pipeline.add_argument("--scope", default="single", help="single or all.")
    p_nikke_pipeline.add_argument("--account", default="", help="Account slug.")
    p_nikke_pipeline.add_argument("--member-id", default="", help="Optional BlaBla member ID to update only one member.")

    p_nikke_pipeline.add_argument("--member-sheet-id", default="", help="Exact authoritative spreadsheet route for a member update.")
    p_nikke_pipeline.add_argument("--require-member-report-receipt", action="store_true", help="Emit a verified member report disposition to GitHub Actions.")

    p_nikke_upload = sub.add_parser("nikke-upload", help="Upload Nikke data.")
    p_nikke_upload.add_argument("--account", default="", help="Account slug.")
    p_nikke_upload.add_argument("--files-json", default="", help="JSON array of filenames to upload.")
    p_nikke_upload.add_argument("--input-dir", default="", help="Override character details directory.")
    p_nikke_upload.add_argument("--sheet-id", default="", help="Override sheet id.")

    p_sync = sub.add_parser("sync-upload", help="Upload synchro levels.")
    p_sync.add_argument("--scope", default="single", help="single or all.")
    p_sync.add_argument("--account", default="", help="Account slug.")
    p_sync.add_argument("--worksheet", default="成員名稱", help="Worksheet name.")
    return parser


def _emit_result(result: JobResult, as_json: bool) -> int:
    outputs = result.outputs or {}
    public_outputs = {key: value for key, value in outputs.items() if not str(key).startswith("_")}
    if as_json:
        payload = {
            "ok": result.ok,
            "message": result.message,
            "stats": result.stats,
        }
        if not outputs.get("_summary_only"):
            payload["outputs"] = public_outputs
        print(
            json.dumps(
                payload,
                ensure_ascii=False,
            )
        )
    else:
        print(result.message)
        if outputs.get("_summary_only"):
            return 0 if result.ok else 1
        if result.stats:
            print(f"stats={json.dumps(result.stats, ensure_ascii=False)}")
        if public_outputs:
            print(f"outputs={json.dumps(public_outputs, ensure_ascii=False)}")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    report_output = None
    if args.command == "nikke-pipeline" and args.require_member_report_receipt:
        dest = os.getenv("GITHUB_OUTPUT", "").strip()
        if not dest:
            parser.error("--require-member-report-receipt requires a GitHub Actions output file")
        report_output = Path(dest)
        if not report_output.is_file():
            parser.error("GitHub Actions output file does not exist")

    fn: Callable[[], JobResult]
    if args.command == "union-raid-download":
        fn = lambda: run_union_raid_download(account=args.account, season_id=args.season or None)
    elif args.command == "union-raid-upload":
        fn = lambda: run_union_raid_upload(
            account=args.account,
            month=args.month,
            data_path=args.data_file or None,
            sheet_id=args.sheet_id or None,
        )
    elif args.command == "union-raid-pipeline":
        fn = lambda: run_union_raid_pipeline(
            mode=args.mode,
            scope=args.scope,
            account=args.account or None,
            month=args.month or None,
            season_id=args.season or None,
        )
    elif args.command == "nikke-batch-download":
        fn = lambda: run_nikke_batch_download(account=args.account)
    elif args.command == "nikke-pipeline":
        shadow = moon_shadow_target_from_actions(scope=args.scope, account=args.account,
            member_id=args.member_id, member_sheet_id=args.member_sheet_id,
            require_member_report_receipt=args.require_member_report_receipt)
        if os.getenv("BLABLALINK_MOON_D1_ONCE") == "true" and shadow is None:
            parser.error("The Moon one-shot validation was not armed for this run")
        fn = lambda: run_nikke_pipeline(
            scope=args.scope,
            account=args.account or None,
            target_member_id=args.member_id or None,
            **({"moon_shadow_target": shadow} if shadow is not None else {}),
            **({"target_member_sheet_id": args.member_sheet_id} if args.member_sheet_id else {}),
            **({"require_training_report_receipt": True} if args.require_member_report_receipt else {}),
        )
    elif args.command == "nikke-upload":
        files = None
        if args.files_json:
            try:
                raw_files = json.loads(args.files_json)
            except Exception as exc:
                parser.error(f"Invalid --files-json: {exc}")
                return 2
            if not isinstance(raw_files, list):
                parser.error("--files-json must be a JSON array")
                return 2
            files = [str(item) for item in raw_files]
        fn = lambda: run_nikke_upload(
            account=args.account or None,
            files=files,
            input_dir=args.input_dir or None,
            sheet_id=args.sheet_id or None,
        )
    elif args.command == "sync-upload":
        fn = lambda: run_sync_upload(
            account=args.account or None,
            worksheet_name=args.worksheet,
            scope=args.scope,
        )
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    result = fn()
    if result.ok and report_output is not None:
        state = result.outputs.get("_member_report_state")
        if not isinstance(state, str) or state not in REPORT_STATES:
            return _emit_result(JobResult(ok=False, message="No verified member report disposition"), args.as_json)
        try:
            with report_output.open("a", encoding="utf-8") as stream:
                stream.write(f"member_report_state={state}\n")
        except OSError:
            return _emit_result(JobResult(ok=False, message="Could not save member completion proof"), args.as_json)
    return _emit_result(result, args.as_json)


if __name__ == "__main__":
    raise SystemExit(main())
