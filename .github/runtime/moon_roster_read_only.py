"""Run counts-only evidence inside the original ephemeral GitHub runner."""
import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from unittest.mock import patch

from lib.jobs.moon_read_only_probe import check_using_existing_api, moon_account


def mapping(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return json.loads(base64.b64decode(raw, validate=True).decode("utf-8"))


def main():
    out = {"state": "read_unconfirmed"}
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            from lib import api, utils

            slug = moon_account(mapping(os.environ.pop("BLABLALINK_UNION_ACCOUNT_MAP_JSON", "")))
            if not slug:
                out = {"state": "account_mapping_unconfirmed"}
            else:
                with patch.object(api, "log_exc"), patch.object(utils, "log_exc"):
                    state = utils.load_session(slug)
                    if not state:
                        out = {"state": "session_unavailable"}
                    else:
                        out = asyncio.run(utils.run_with_session_context(state, check_using_existing_api))
    except Exception:
        pass
    print(json.dumps(out, sort_keys=True))
    return int(out.get("state") != "roster_read")


if __name__ == "__main__":
    raise SystemExit(main())
