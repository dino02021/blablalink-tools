from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from lib.google_sheets import auth


@pytest.fixture
def fake_sheet_clients(monkeypatch, tmp_path):
    default = tmp_path / "default.json"
    other = tmp_path / "other.json"
    default.write_text('{"revision": 1}', encoding="utf-8")
    other.write_text('{"revision": 1}', encoding="utf-8")
    monkeypatch.setattr(auth, "GOOGLE_CRED_FILE", default)
    monkeypatch.setattr(auth.Credentials, "from_service_account_info", lambda info, scopes: SimpleNamespace(
        project_id="project", service_account_email="account", info=info, scopes=scopes,
    ))
    monkeypatch.setattr(auth, "get_request_limiter", lambda *args: "same-limiter")
    monkeypatch.setattr(auth, "SheetsSession", lambda creds, limiter: SimpleNamespace(
        creds=creds, limiter=limiter, closed=False,
    ))
    def make_client(auth, session):
        session.close = lambda: setattr(session, "closed", True)
        return SimpleNamespace(creds=auth, session=session)
    monkeypatch.setattr(auth.gspread, "Client", make_client)
    return default, other


def test_operation_reuses_same_credentials_only_and_closes_after_operation(fake_sheet_clients):
    default, other = fake_sheet_clients
    outside = auth.get_gspread_client()
    with auth.reuse_gspread_client_for_operation():
        first = auth.get_gspread_client()
        assert first is not outside
        assert auth.get_gspread_client(default) is first
        with auth.reuse_gspread_client_for_operation():
            assert auth.get_gspread_client() is first
        assert not first.session.closed
        other_client = auth.get_gspread_client(other)
        assert other_client is not first
        default.write_text('{"revision": 2}', encoding="utf-8")
        changed = auth.get_gspread_client()
        assert changed is not first
        assert changed.creds.info == {"revision": 2}
        assert changed.creds.scopes == auth.GOOGLE_SCOPES
        assert changed.session.limiter == first.session.limiter
        default.unlink()
        with pytest.raises(FileNotFoundError):
            auth.get_gspread_client()
    assert all(client.session.closed for client in (first, other_client, changed))
    assert not outside.session.closed


def test_exception_resets_operation_and_other_thread_cannot_reuse_session(fake_sheet_clients):
    with pytest.raises(RuntimeError, match="forced"):
        with auth.reuse_gspread_client_for_operation():
            first = auth.get_gspread_client()
            with ThreadPoolExecutor(max_workers=1) as executor:
                other = executor.submit(auth.get_gspread_client).result()
            assert other is not first
            raise RuntimeError("forced")
    assert first.session.closed
    assert not other.session.closed
    assert auth.get_gspread_client() is not first

def test_cleanup_failure_does_not_replace_workflow_result(fake_sheet_clients, monkeypatch):
    failures = []
    monkeypatch.setattr(auth, "log_exc", failures.append)

    def fail_to_close():
        raise OSError("socket already closed")

    with pytest.raises(RuntimeError, match="operation failure"):
        with auth.reuse_gspread_client_for_operation():
            auth.get_gspread_client().session.close = fail_to_close
            raise RuntimeError("operation failure")
    assert len(failures) == 1 and isinstance(failures[0], OSError)
