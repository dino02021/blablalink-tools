#!/usr/bin/env bash
set -euo pipefail

runtime="$RUNNER_TEMP/blablalink-training-runtime"
export PYTHONPATH="$runtime/python"
export PLAYWRIGHT_BROWSERS_PATH="$runtime/chromium"
if [ "${RUNTIME_CACHE_HIT:-false}" != "true" ] || \
    ! python -c 'import gspread, google.auth, playwright' || \
    ! compgen -G "$PLAYWRIGHT_BROWSERS_PATH/chromium_headless_shell-*/INSTALLATION_COMPLETE" >/dev/null; then
  python -m pip install --disable-pip-version-check --upgrade --target "$PYTHONPATH" -r .github/runtime/nikke_actions_requirements.txt
  python -m playwright install chromium --only-shell
fi
printf 'PYTHONPATH=%s\nPLAYWRIGHT_BROWSERS_PATH=%s\n' "$PYTHONPATH" "$PLAYWRIGHT_BROWSERS_PATH" >> "$GITHUB_ENV"
