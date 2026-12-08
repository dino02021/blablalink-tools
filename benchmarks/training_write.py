"""Isolated benchmark for training apply (value comparison through HTTP write).

Run python -m benchmarks.training_write --runs 9
This never opens a real spreadsheet or sends an Apps Script notification.
The local sink applies Sheets updateCells semantics as a sparse cell map.
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import random
import statistics
import subprocess
from threading import Thread
import time
from types import ModuleType

import requests

from lib.gui.dialogs.nikke_upload import _apply_updates, _filter_unchanged_updates


class Worksheet:
    def __init__(self, sheet_id, book, width):
        self.title = f"training-{sheet_id}"
        self.id = sheet_id
        self.col_count = width
        self.row_count = 40
        self.spreadsheet = book


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return None

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        cells = {}
        for request in body["requests"]:
            item = request["updateCells"]
            assert item["fields"] == "userEnteredValue"
            start = item["start"]
            for dy, row in enumerate(item["rows"]):
                for dx, cell in enumerate(row["values"]):
                    key = (start["sheetId"], start["rowIndex"] + dy, start["columnIndex"] + dx)
                    assert key not in cells
                    cells[key] = cell.get("userEnteredValue")
        response = json.dumps({
            "request_count": len(body["requests"]),
            "bytes": len(raw),
            "cells": len(cells),
            "fingerprint": hashlib.sha256(json.dumps(sorted(cells.items()), sort_keys=True).encode()).hexdigest(),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class Book:
    id = "training-replay"

    def __init__(self, address):
        self.address = address
        self.session = requests.Session()
        self.session.trust_env = False
        self.calls = []

    def batch_update(self, payload):
        response = self.session.post(self.address, json=payload, timeout=5)
        response.raise_for_status()
        self.calls.append(response.json())


def make_workload(book, mode):
    roster = 32
    widths = [9, 8, 9, 9, 8, 43]
    rng = random.Random(675)
    data, desired = {}, {}
    for sheet_id, characters in enumerate(widths):
        ws = Worksheet(sheet_id + 1, book, characters * 12 + 1)
        original = [["header"], []]
        items = []
        for member in range(roster):
            prior_row = [f"Member{member:02}"]
            for role in range(characters):
                old = [2, 7, 7, 10, "T9", 5, 3, 5, "SR15", 13.56, 32.88, 42.00]
                new = list(old)
                if mode == "dense":
                    new = [3, 8, 8, 9, 5, 3, "T9", 4, "R15", 6.51, 24.11, 22.00]
                elif mode == "typical":
                    for col, val in enumerate(old):
                        if rng.random() < .075:
                            new[col] = val + 1 if isinstance(val, (int, float)) else str(val) + "+"
                elif mode == "consecutive":
                    if role % 2 == 0 and member % 8 != 7:
                        new[9:12] = [13.23, 32.87, 39.00]
                prior_row.extend(old)
                items.append((member + 3, role * 12 + 2, new))
            original.append(prior_row)
        desired[ws] = items
        data[ws] = original
    return desired, data


def run(mode, repeats, address, *, label='', filter_updates=_filter_unchanged_updates, apply_updates=_apply_updates):
    book = Book(address)
    times = []
    desired, data = make_workload(book, mode)
    summaries = []
    try:
        for index in range(repeats + 2):
            started = time.perf_counter()
            ok, notifications = apply_updates(filter_updates(desired, data))
            duration = time.perf_counter() - started
            assert ok and len(book.calls) == index + 1
            if index >= 2:
                times.append(duration)
                summaries.append(book.calls[-1])
                summaries[-1]["notification_fingerprint"] = hashlib.sha256(
                    json.dumps(notifications, sort_keys=True).encode()
                ).hexdigest()
        assert summaries[0] == summaries[-1]
        low, high = min(times), max(times)
        print(label + mode, f"{statistics.median(times)*1000:.2f} ms [{low*1000:.2f}, {high*1000:.2f}]",
              json.dumps(summaries[-1], sort_keys=True), flush=True)
        return summaries[-1]
    finally:
        book.session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--baseline-ref", help="Compare with the training writer at a trusted local Git revision.")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    baseline = None
    if args.baseline_ref:
        ref = subprocess.check_output([
            "git", "rev-parse", "--verify", "--end-of-options", args.baseline_ref + "^{commit}",
        ], text=True).strip()
        code = subprocess.check_output(["git", "show", f"{ref}:lib/gui/dialogs/nikke_upload.py"])
        baseline = ModuleType("lib.gui.dialogs._training_baseline")
        exec(compile(code, "<trusted Git training writer>", "exec"), baseline.__dict__)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            address = f"http://127.0.0.1:{server.server_port}/values"
            for index, mode in enumerate(("typical", "consecutive", "dense")):
                if baseline is None:
                    run(mode, args.runs, address)
                    continue
                versions = (
                    ("before ", baseline._filter_unchanged_updates, baseline._apply_updates),
                    ("after ", _filter_unchanged_updates, _apply_updates),
                )
                if index % 2:
                    versions = versions[::-1]
                first, second = (run(
                    mode, args.runs, address, label=label,
                    filter_updates=filter_updates, apply_updates=apply_updates,
                ) for label, filter_updates, apply_updates in versions)
                for key in ("cells", "fingerprint", "notification_fingerprint"):
                    assert first[key] == second[key], (mode, key)
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
