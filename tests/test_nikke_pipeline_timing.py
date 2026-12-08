from contextlib import contextmanager

from lib.jobs import nikke_pipeline, nikke_timing
from lib.jobs.common import JobResult


def test_training_scope_reuses_transport_but_keeps_account_read_write_order(monkeypatch):
    order = []
    snapshot = object()
    open_scope = False

    @contextmanager
    def operation():
        nonlocal open_scope
        order.append("enter")
        open_scope = True
        try:
            yield
        finally:
            order.append("leave")
            open_scope = False

    def load_snapshot():
        assert open_scope
        order.append("snapshot")
        return snapshot

    def download(**kwargs):
        assert open_scope and kwargs["healthcheck_snapshot"] is snapshot
        assert kwargs["target_member_id"] == "synthetic"
        account = kwargs["account"]
        order.append(f"download {account}")
        return JobResult(ok=True, outputs={"guild_id": account, "files": [account], "expected_members": [{"member_id": "synthetic"}]},
                         stats={"total_count": 1})

    def upload(**kwargs):
        assert open_scope and kwargs["healthcheck_snapshot"] is snapshot
        assert kwargs["files"] == [kwargs["account"]]
        assert kwargs["sheet_id"] == kwargs["account"]
        assert kwargs["expected_members"] == [{"member_id": "synthetic"}]
        order.append(f"upload {kwargs['account']}")
        return JobResult(ok=True, stats={"ok_count": 1, "total_count": 1})

    monkeypatch.setattr(nikke_pipeline, "reuse_gspread_client_for_operation", operation)
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *_args: ["first", "second"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", load_snapshot)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", download)
    monkeypatch.setattr(nikke_pipeline, "resolve_character_sheet_target", lambda guild: (guild, "Example"))
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", upload)
    result = nikke_pipeline.run_nikke_pipeline(scope="all", target_member_id="synthetic")
    assert result.ok
    assert result.stats["upload_total_count"] == result.stats["upload_ok_count"] == 2
    assert order == ["enter", "snapshot", "download first", "upload first", "download second", "upload second", "leave"]


def test_phase_logging_is_opt_in_and_contains_only_label_ordinal_elapsed(monkeypatch):
    captured = []
    monkeypatch.setattr(nikke_timing, "log_msg", captured.append)
    monkeypatch.delenv("BLABLALINK_NIKKE_PHASE_LOG", raising=False)
    with nikke_timing.nikke_phase("download", 2):
        pass
    assert captured == []
    monkeypatch.setenv("BLABLALINK_NIKKE_PHASE_LOG", "1")
    values = iter((12.0, 13.25))
    monkeypatch.setattr(nikke_timing, "perf_counter", lambda: next(values))
    with nikke_timing.nikke_phase("write", 2):
        pass
    assert captured == ["nikke_timing stage=write account_index=2 seconds=1.250"]
