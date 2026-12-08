# -*- coding: utf-8 -*-
"""Google Sheets 認證：建立 gspread client。"""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
from threading import get_ident
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials

from ..constants import GOOGLE_CRED_FILE, GOOGLE_SCOPES
from ..log import log_exc
from .transport import SheetsSession, get_request_limiter


# Opt-in only: one GUI operation may use multiple snapshots and tabs, but all
# remote reads and validations still execute. Only the authenticated transport
# is kept alive: no values, worksheet handles or version metadata are cached.
_operation_clients: ContextVar[tuple[int, dict] | None] = ContextVar(
    "sheets_operation_clients", default=None,
)


@contextmanager
def reuse_gspread_client_for_operation():
    """Reuse same-credential gspread clients during one synchronous operation."""
    existing = _operation_clients.get()
    if existing is not None and existing[0] == get_ident():
        yield
        return
    clients = {}
    token = _operation_clients.set((get_ident(), clients))
    try:
        yield
    finally:
        _operation_clients.reset(token)
        for _, session in clients.values():
            _close_session(session)


def _close_session(session):
    try:
        session.close()
    except Exception as exc:
        # Connection disposal is not part of the sheet operation's result.
        log_exc(exc)


def get_gspread_client(cred_path: Optional[Path] = None) -> gspread.client.Client:
    """
    讀取 service account 憑證，建立並回傳 gspread client。
    cred_path 預設為 constants.GOOGLE_CRED_FILE。
    """
    path = cred_path or GOOGLE_CRED_FILE
    if not path.exists():
        raise FileNotFoundError(f"service account json not found: {path}")

    content = path.read_text(encoding="utf-8")
    scope = _operation_clients.get()
    clients = scope[1] if scope is not None and scope[0] == get_ident() else None
    key = None
    if clients is not None:
        # Read the credentials file as before: a changed/missing file must
        # never silently reuse an earlier identity, even inside an operation.
        key = (path.resolve(), hashlib.sha256(content.encode("utf-8")).digest(), tuple(GOOGLE_SCOPES))
        if key in clients:
            return clients[key][0]
    creds = Credentials.from_service_account_info(json.loads(content), scopes=GOOGLE_SCOPES)
    limiter = get_request_limiter(creds.project_id, creds.service_account_email)
    session = SheetsSession(creds, limiter)
    try:
        client = gspread.Client(auth=creds, session=session)
    except Exception:
        _close_session(session)
        raise
    if clients is not None:
        clients[key] = (client, session)
    return client
