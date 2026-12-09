"""Exercise the Actions run block with synthetic routing and a no-op pipeline."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml


def test_nikke_member_route_is_not_printed_in_step_header(tmp_path):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/nikke_pipeline_run.yml"
    job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["nikke_batch_pipeline"]
    step = next(step for step in job["steps"] if step.get("id") == "nikke")
    bash = shutil.which("bash")
    if sys.platform == "win32" and not bash:
        fallback = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        bash = str(fallback) if fallback.is_file() else None
    if not bash:
        pytest.skip("requires bash")

    assert "MEMBER_ID" not in step["env"] and "MEMBER_SHEET_ID" not in step["env"]
    assert "member_id }}" not in workflow.read_text(encoding="utf-8")
    assert "member_sheet_id }}" not in workflow.read_text(encoding="utf-8")
    script = tmp_path / "step.sh"
    script.write_bytes(step["run"].encode("utf-8"))
    tmp_path.joinpath("python3").write_bytes(b'#!/bin/bash\nexec "$FIXTURE_PYTHON" "$@"\n')
    tmp_path.joinpath("python").write_bytes(b'#!/bin/bash\nprintf "STUB %s\\n" "$@"\n')
    for executable in ("python", "python3"):
        tmp_path.joinpath(executable).chmod(0o700)
    event = tmp_path / "event.json"
    env = {
        **os.environ,
        "FIXTURE_PYTHON": Path(sys.executable).as_posix(),
        "FIXTURE_BIN": tmp_path.as_posix(),
        "FIXTURE_STEP": script.as_posix(),
        "GITHUB_EVENT_PATH": event.as_posix(),
        "REQUIRE_MEMBER_REPORT_RECEIPT": "true",
        "SCOPE": "all",
        "ACCOUNT": "",
        "VERIFY_PARALLEL_READ": "false",
    }

    def execute(inputs, **env_patch):
        event.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
        return subprocess.run(
            [bash, "-e", "-o", "pipefail", "-c", 'if command -v cygpath >/dev/null; then FIXTURE_BIN=$(cygpath -u "$FIXTURE_BIN"); fi; export PATH="$FIXTURE_BIN:$PATH"; source "$FIXTURE_STEP"'],
            env={**env, **env_patch}, capture_output=True, text=True, timeout=15, check=False,
        )

    member, sheet = "987654321234567", "synthetic%20sheet"
    verified = execute({"member_id": member, "member_sheet_id": sheet})
    assert verified.returncode == 0, verified.stderr
    lines = verified.stdout.splitlines()
    assert lines[:2] == [f"::add-mask::{member}", "::add-mask::synthetic%2520sheet"]
    assert lines[-5:] == [
        "STUB --member-id", f"STUB {member}", "STUB --member-sheet-id",
        f"STUB {sheet}", "STUB --require-member-report-receipt",
    ]
    missing = execute({"member_id": member})
    assert missing.returncode != 0 and "STUB" not in missing.stdout
    invalid = execute({"member_id": "invalid\nroute", "member_sheet_id": sheet})
    assert invalid.returncode != 0 and not invalid.stdout
    ordinary = execute(None, REQUIRE_MEMBER_REPORT_RECEIPT="false")
    assert ordinary.returncode == 0
    assert "::add-mask" not in ordinary.stdout and "STUB --member-id" not in ordinary.stdout
