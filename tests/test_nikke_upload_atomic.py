"""Exercise the GUI pipeline with real gspread and an offline Sheets transport."""
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import gspread
import pytest
import requests
from google.auth.credentials import AnonymousCredentials
from gspread.utils import a1_range_to_grid_range

from lib import healthcheck_config as config
from lib.google_sheets import auth, healthcheck as source
from lib.google_sheets.transport import RequestLimiter, SheetsSession
from lib.gui import nikke_update as gui
from lib.gui.dialogs import nikke_upload as helpers
from lib.jobs import nikke_batch_download as download, nikke_upload as upload


ELEMENTS = [("電擊", 6), ("水冷", 7), ("燃燒", 4), ("風壓", 7), ("鐵甲", 10)]


def _headers(roles):
    names, groups = ["成員"], [""]
    for role in roles:
        names.extend([role["name"]] + [""] * 11)
        block = [""] * 12
        for position, label in [(0, "突破"), (1, "技能"), (4, "裝備 (頭/手/身/腳)"), (8, "收藏品"), (9, "詞條")]:
            block[position] = label
        groups.extend(block)
    return [names, groups]


class SheetsTransport(requests.Session):
    def __init__(self, count):
        super().__init__()
        self.members = [{"nickname": f"Member{i:02}", "member_id": f"id{i:02}"} for i in range(count)]
        self.roles, self.grids = [], {}
        for element, number in ELEMENTS:
            roles = [{"name": f"Role{element}{i}", "name_code": len(self.roles) + i + 1001, "element": element, "type": "輸出"} for i in range(number)]
            self.roles.extend(roles)
            self.grids["角色練度_" + element] = _headers(roles) + [[member["nickname"]] + [1] * (12 * number) for member in self.members]
        self.grids["角色練度_變化"] = [[""]] + _headers(self.roles) + [[member["nickname"]] + ["+5"] * (12 * len(self.roles)) for member in self.members]
        self.grids["成員名稱"] = [["名稱", "同步", "Blabla ID"]] + [[member["nickname"], 400, member["member_id"]] for member in self.members]
        self.common_rows = [{key: role.get(key, "") for key in source.HEALTHCHECK_KEYS} for role in self.roles]
        self.common_grid = [source.HEALTHCHECK_HEADERS] + [[row[key] for key in source.HEALTHCHECK_KEYS] for row in self.common_rows]
        self.calls, self.bodies = [], []
        self.phase = "snapshot"
        self.fail_read_title = ""
        self.fail_write_title = ""
        self.is_timeout_after_commit = False
        self.is_timeout_before_commit = False
        self.read_quota_responses = 0
        self.write_quota_responses = 0
        self.now, self.waits = 0.0, []
        self.limiter = RequestLimiter(clock=lambda: self.now, sleep=self._advance)
        self.notifications, self.results, self.statuses = [], {}, []

    def request(self, method, url, params=None, json=None, **kwargs):
        path, params = unquote(urlsplit(url).path), params or {}
        self.calls.append((self.phase, method.lower(), path))
        if self.phase == "upload" and method.lower() == "get" and self.read_quota_responses:
            self.read_quota_responses -= 1
            return self._response({"error": {"code": 429, "message": "read quota"}}, 429)
        if method.lower() != "get":
            self.bodies.append(deepcopy(json))
            if self.write_quota_responses:
                self.write_quota_responses -= 1
                return self._response({"error": {"code": 429, "message": "write quota"}}, 429)
            if self.is_timeout_before_commit:
                self.is_timeout_before_commit = False
                raise requests.Timeout("connection lost before commit")
            self._write(json)
            if self.is_timeout_after_commit:
                self.is_timeout_after_commit = False
                raise requests.Timeout("response lost after atomic commit")
            return self._response({"replies": [{} for _ in json.get("requests", [])]})
        if path.endswith("/values:batchGet"):
            return self._response({"valueRanges": [self._read(item) for item in params["ranges"]]})
        if "/values/" in path:
            return self._response(self._read(path.split("/values/", 1)[1], params.get("majorDimension", "ROWS")))
        grids = {source.HEALTHCHECK_WORKSHEET: self.common_grid} if path.endswith("/common") else self.grids
        return self._response({"spreadsheetId": "common" if path.endswith("/common") else "target", "properties": {"title": "Audit"}, "sheets": [
            {"properties": {"sheetId": index, "title": title, "gridProperties": {"rowCount": len(grid), "columnCount": max(map(len, grid))}}}
            for index, (title, grid) in enumerate(grids.items())
        ]})

    def _read(self, full_range, major="ROWS"):
        title, notation = full_range.split("!", 1)
        title = title.strip("'").replace("''", "'")
        if self.phase == "upload" and title == self.fail_read_title and not notation.startswith(("1:", "2:", "3:")):
            raise gspread.exceptions.APIError(self._response({"error": {"code": 429, "message": "injected read quota"}}, 429))
        grid = self.common_grid if title == source.HEALTHCHECK_WORKSHEET else self.grids[title]
        bounds = a1_range_to_grid_range(notation)
        first_row, last_row = bounds.get("startRowIndex", 0), bounds.get("endRowIndex", len(grid))
        first_col, last_col = bounds.get("startColumnIndex", 0), bounds.get("endColumnIndex", max(map(len, grid)))
        values = [list(row[first_col:last_col]) for row in grid[first_row:last_row]]
        if major == "COLUMNS":
            values = [[row[col] if col < len(row) else "" for row in values] for col in range(last_col-first_col)]
        return {"range": full_range, "majorDimension": major, "values": values}

    def _write(self, body):
        operations = []
        for item in body.get("data", []):
            title, notation = item["range"].split("!", 1)
            operations.append((title.strip("'"), a1_range_to_grid_range(notation), item["values"]))
        for item in body.get("requests", []):
            assert set(item) == {"updateCells"}, "training upload must never insert or resize rows"
            update = item["updateCells"]
            assert update["fields"] == "userEnteredValue"
            start = update["start"]
            title = list(self.grids)[start["sheetId"]]
            rows = [[next(iter(cell.get("userEnteredValue", {}).values()), "") for cell in row["values"]] for row in update["rows"]]
            operations.append((title, {"startRowIndex": start["rowIndex"], "startColumnIndex": start["columnIndex"]}, rows))
        if any(title == self.fail_write_title for title, _, _ in operations):
            raise gspread.exceptions.APIError(self._response({"error": {"code": 403, "message": "protected target sheet"}}, 403))
        for title, bounds, rows in operations:
            for offset, values in enumerate(rows):
                row = self.grids[title][bounds.get("startRowIndex", 0) + offset]
                col = bounds.get("startColumnIndex", 0)
                assert col + len(values) <= len(row)
                row[col:col + len(values)] = values

    @staticmethod
    def _response(body, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode("utf-8")
        response._content_consumed = True
        return response

    def _advance(self, seconds):
        self.now += seconds
        self.waits.append(seconds)


@pytest.fixture
def pipeline(monkeypatch, tmp_path, request):
    transport = SheetsTransport(getattr(request, "param", 30))
    def client():
        session = SheetsSession(AnonymousCredentials(), transport.limiter, sleep=transport._advance, jitter=lambda: 0)
        monkeypatch.setattr(session, "_request_once", transport.request)
        return gspread.Client(auth=None, session=session)

    def snapshot():
        source.read_healthcheck_rows()
        return config.HealthcheckSnapshot("common", source.healthcheck_rows_fingerprint(transport.common_rows), transport.roles,
            [(role["name_code"], role["name"]) for role in transport.roles], {str(role["name_code"]): [1, 2, 3] for role in transport.roles})

    async def union_info(ctx):
        return "guild", "self", "area"

    async def guild_members(*args, **kwargs):
        return "guild", transport.members

    async def characters(*args, **kwargs):
        return [{"name_code": role["name_code"]} for role in transport.roles]

    async def session_context(state, callback):
        return await callback(object())

    async def details(ctx, checklist, nickname, **kwargs):
        document = {"nickname": nickname, "member_id": kwargs["intl_open_id"], "healthcheck_context": kwargs["healthcheck_context"],
                    "expected_name_codes": [str(role["name_code"]) for role in transport.roles],
                    "character_details": [{**role, "breakthrough": 2, "skill1_lv": 2, "skill2_lv": 2, "ulti_skill_lv": 2,
                       "favorite_item_type": "N", "functions": [{"function_id": value, "function_value": 2} for value in [1, 2, 3]]} for role in transport.roles]}
        (tmp_path / (nickname + ".json")).write_text(json.dumps(document), encoding="utf-8")
        return True

    real_download, real_upload = download.run_nikke_batch_download, upload.run_nikke_upload

    def download_flow(*args, **kwargs):
        transport.phase = "download"
        result = real_download(*args, **kwargs)
        transport.results["download"] = result
        return result

    def upload_flow(*args, **kwargs):
        transport.phase = "upload"
        result = real_upload(*args, **kwargs)
        transport.results["upload"] = result
        return result

    for module, attributes in [
        (source, {"get_gspread_client": client, "get_common_config_spreadsheet_id": lambda: "common"}),
        (auth, {"get_gspread_client": client}),
        (config, {"get_common_config_spreadsheet_id": lambda: "common"}),
        (download, {"get_gspread_client": client, "resolve_account": lambda _: "account", "load_session": lambda _: {"fake": True},
            "run_with_session_context": session_context, "fetch_union_info": union_info, "fetch_guild_members": guild_members,
            "fetch_user_characters": characters, "fetch_user_character_details": details,
            "build_character_details_path": lambda name: tmp_path / (name + ".json"), "resolve_character_sheet_target": lambda _: ("target", "Audit"), "log_exc": lambda *args: None}),
        (upload, {"CHAR_DETAILS_DIR": tmp_path, "resolve_character_sheet_for_account": lambda *args, **kwargs: ("guild", "target", "Audit"), "log_exc": lambda *args: None}),
        (gui, {"load_healthcheck_snapshot": snapshot, "run_nikke_batch_download": download_flow, "run_nikke_upload": upload_flow, "resolve_character_sheet_target": lambda _: ("target", "Audit")}),
        (helpers, {"log_exc": lambda *args: None, "log_msg": lambda *args: None, "_notify_web_app_batch": lambda items, **kwargs: transport.notifications.extend(items)}),
    ]:
        for name, value in attributes.items():
            monkeypatch.setattr(module, name, value)
    app = SimpleNamespace(_last_slug="account", root=SimpleNamespace(after=lambda delay, callback: callback()),
        _set_nikke_status=lambda *args: transport.statuses.append(args), _set_busy=lambda *args: None,
        nikke_status_var=SimpleNamespace(set=lambda msg: None), nikke_status_label=SimpleNamespace(configure=lambda **kwargs: None))
    transport.run = lambda: gui._process_single_account(app)
    transport.run_all = lambda: gui._process_all_accounts(app)
    return transport


def test_thirty_member_update_reads_in_batches_and_writes_atomically(pipeline):
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert len(pipeline.bodies) == 1
    assert sum(method == "get" for _, method, _ in pipeline.calls) <= 22
    assert pipeline.grids["角色練度_電擊"][2][1] == 2
    assert pipeline.grids["角色練度_變化"][3][1] == "+6"


@pytest.mark.parametrize("title", ["角色練度_鐵甲", "角色練度_變化"])
def test_failed_sheet_write_leaves_every_grid_unchanged_and_reports_failure(pipeline, title):
    pipeline.fail_write_title = title
    original = deepcopy(pipeline.grids)
    pipeline.run()
    assert not pipeline.results["upload"].ok
    assert pipeline.results["upload"].stats.get("ok_count", 0) == 0
    assert pipeline.grids == original
    assert pipeline.notifications == []


@pytest.mark.parametrize("title", ["角色練度_鐵甲", "角色練度_變化", "成員名稱"])
def test_failed_source_read_cannot_become_an_empty_mapping(pipeline, title):
    pipeline.fail_read_title = title
    pipeline.run()
    assert not pipeline.results["upload"].ok
    assert pipeline.bodies == []


def test_same_id_rename_updates_training_and_changes(pipeline):
    pipeline.members[0]["nickname"] = "New Name"
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert pipeline.grids["角色練度_電擊"][2][1] == 2
    assert pipeline.grids["角色練度_變化"][3][1] == "+6"


@pytest.mark.parametrize("kind", ["characters", "details", "characters_exception", "details_exception", "missing_file"])
def test_partial_download_uploads_complete_members_and_preserves_failed_member(pipeline, monkeypatch, kind):
    function = "fetch_user_characters" if kind.startswith("characters") else "fetch_user_character_details"
    original = getattr(download, function)
    grids = deepcopy(pipeline.grids)

    async def unavailable(*args, **kwargs):
        if kwargs.get("intl_open_id") == "id01":
            if kind.endswith("exception"):
                raise requests.Timeout("member download timed out")
            return [] if kind == "characters" else kind == "missing_file"
        return await original(*args, **kwargs)

    monkeypatch.setattr(download, function, unavailable)
    pipeline.run()
    assert not pipeline.results["download"].ok
    assert pipeline.results["download"].outputs["is_upload_ready"]
    assert pipeline.results["download"].stats["total_count"] == 30
    assert pipeline.results["download"].stats["failed_count"] == 1
    assert len(pipeline.results["download"].outputs["expected_members"]) == 29
    assert pipeline.results["upload"].ok
    assert pipeline.results["upload"].stats["ok_count"] == 29
    assert len(pipeline.bodies) == 1
    for title, grid in grids.items():
        row = 4 if title == "角色練度_變化" else 2 if title == "成員名稱" else 3
        assert pipeline.grids[title][row] == grid[row]
        assert len(pipeline.grids[title]) == len(grid)
    assert pipeline.grids["角色練度_電擊"][2][1] == 2
    assert pipeline.grids["角色練度_變化"][-1][1] == "+6"
    assert pipeline.statuses[-1][1] == "green"
    assert pipeline.statuses[-1][0] == "練度資料表更新成功"


def test_failed_download_does_not_reuse_an_existing_member_file(pipeline, monkeypatch):
    grids = deepcopy(pipeline.grids)
    pipeline.run()
    pipeline.grids = grids
    pipeline.bodies.clear()
    original = download.fetch_user_character_details

    async def unavailable(*args, **kwargs):
        if kwargs.get("intl_open_id") == "id01":
            return False
        return await original(*args, **kwargs)

    monkeypatch.setattr(download, "fetch_user_character_details", unavailable)
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert pipeline.results["upload"].stats["ok_count"] == 29
    assert pipeline.grids["角色練度_電擊"][3][1] == 1
    assert pipeline.grids["角色練度_變化"][4][1] == "+5"


def test_all_failed_downloads_never_upload_old_files(pipeline, monkeypatch):
    pipeline.run()
    pipeline.results.clear()
    pipeline.bodies.clear()
    grids = deepcopy(pipeline.grids)

    async def unavailable(*args, **kwargs):
        return []

    monkeypatch.setattr(download, "fetch_user_characters", unavailable)
    pipeline.run()
    assert pipeline.results["download"].stats["failed_count"] == 30
    assert not pipeline.results["download"].outputs["is_upload_ready"]
    assert "upload" not in pipeline.results
    assert pipeline.bodies == []
    assert pipeline.grids == grids
    assert pipeline.statuses[-1][1] == "green"


def test_all_accounts_mode_uploads_partial_downloads_and_continues(pipeline, monkeypatch):
    original_download, original_upload = gui.run_nikke_batch_download, gui.run_nikke_upload
    original_characters = download.fetch_user_characters
    calls = []

    async def unavailable(*args, **kwargs):
        if kwargs.get("intl_open_id") == "id01":
            return []
        return await original_characters(*args, **kwargs)

    def download_account(**kwargs):
        calls.append(("download", kwargs["account"]))
        return original_download(**kwargs)

    def upload_account(**kwargs):
        calls.append(("upload", kwargs["account"]))
        return original_upload(**kwargs)

    monkeypatch.setattr(gui, "load_union_account_map", lambda: [{"username": "first"}, {"username": "second"}])
    monkeypatch.setattr(gui, "run_nikke_batch_download", download_account)
    monkeypatch.setattr(gui, "run_nikke_upload", upload_account)
    monkeypatch.setattr(download, "fetch_user_characters", unavailable)
    pipeline.run_all()
    assert calls == [("download", "first"), ("upload", "first"), ("download", "second"), ("upload", "second")]
    assert pipeline.results["upload"].ok
    assert pipeline.statuses[-1][0] == "練度資料表更新成功"
    assert pipeline.grids["角色練度_電擊"][3][1] == 1


def test_rerun_does_not_write_unchanged_training_or_add_changes_again(pipeline):
    pipeline.run()
    original = deepcopy(pipeline.grids)
    pipeline.bodies.clear()
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert pipeline.grids == original
    assert pipeline.bodies == []


def test_lost_write_response_is_verified_without_reapplying_changes(pipeline):
    pipeline.is_timeout_after_commit = True
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert len(pipeline.bodies) == 1
    assert pipeline.grids["角色練度_變化"][3][1] == "+6"


def test_unconfirmed_write_reports_failure_without_retrying_mutation(pipeline):
    pipeline.is_timeout_before_commit = True
    original = deepcopy(pipeline.grids)
    pipeline.run()
    assert not pipeline.results["upload"].ok
    assert len(pipeline.bodies) == 1
    assert pipeline.grids == original
    assert pipeline.notifications == []


@pytest.mark.parametrize("kind", ["read", "write"])
def test_quota_retry_completes_the_same_atomic_upload(pipeline, kind):
    setattr(pipeline, kind + "_quota_responses", 1)
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert pipeline.waits == [1]
    assert pipeline.grids["角色練度_變化"][3][1] == "+6"
    if kind == "write":
        assert len(pipeline.bodies) == 2
        assert pipeline.bodies[0] == pipeline.bodies[1]


def test_multiple_clients_share_a_read_limit_across_updates(pipeline):
    # Deliberately small test budget: the production pipeline now makes fewer reads.
    pipeline.limiter = RequestLimiter(limit=24, clock=lambda: pipeline.now, sleep=pipeline._advance)
    for _ in range(3):
        pipeline.run()
        assert pipeline.results["upload"].ok
    assert pipeline.waits == [60.0]


def test_unowned_roles_are_explicit_skips_without_masking_download_errors(pipeline, monkeypatch):
    original = download.fetch_user_characters

    async def unowned(*args, **kwargs):
        if kwargs.get("intl_open_id") == "id29":
            return [{"name_code": 999999}]
        return await original(*args, **kwargs)

    monkeypatch.setattr(download, "fetch_user_characters", unowned)
    pipeline.run()
    assert pipeline.results["download"].ok
    assert pipeline.results["download"].stats["skipped_count"] == 1
    assert pipeline.results["download"].stats["total_count"] == 30
    assert pipeline.results["upload"].stats["ok_count"] == 29
    assert pipeline.grids["角色練度_電擊"][31][1] == 1


def test_all_unowned_roles_need_no_upload(pipeline, monkeypatch):
    async def unowned(*args, **kwargs):
        return [{"name_code": 999999}]

    monkeypatch.setattr(download, "fetch_user_characters", unowned)
    pipeline.run()
    assert pipeline.results["download"].stats["skipped_count"] == 30
    assert "upload" not in pipeline.results
    assert pipeline.statuses[-1][1] == "green"
    assert pipeline.bodies == []


def test_missing_target_is_not_reported_as_a_successful_single_account_skip(pipeline, monkeypatch):
    def missing_target(union):
        raise ValueError("找不到目標試算表")

    monkeypatch.setattr(download, "resolve_character_sheet_target", missing_target)
    pipeline.run()
    assert not pipeline.results["download"].ok
    assert pipeline.statuses[-1][1] == "red"
    assert "upload" not in pipeline.results


@pytest.mark.parametrize("count", [0, 29])
def test_missing_download_file_cannot_shrink_the_upload_denominator(pipeline, monkeypatch, count):
    original = gui.run_nikke_upload

    def missing_file(*args, **kwargs):
        kwargs["files"] = kwargs["files"][:count]
        return original(*args, **kwargs)

    monkeypatch.setattr(gui, "run_nikke_upload", missing_file)
    pipeline.run()
    assert not pipeline.results["upload"].ok
    assert pipeline.results["upload"].stats["total_count"] == 30
    assert pipeline.bodies == []


@pytest.mark.parametrize("title,row,column", [("成員名稱", 1, 0), ("角色練度_電擊", 2, 1), ("角色練度_變化", 3, 1)])
def test_changes_during_planning_abort_the_write(pipeline, monkeypatch, title, row, column):
    original = helpers._populate_change_updates

    def concurrent_edit(*args, **kwargs):
        original(*args, **kwargs)
        pipeline.grids[title][row][column] = "manually changed"

    monkeypatch.setattr(helpers, "_populate_change_updates", concurrent_edit)
    pipeline.run()
    assert not pipeline.results["upload"].ok
    assert pipeline.bodies == []
    assert pipeline.grids[title][row][column] == "manually changed"


def test_unchanged_fields_keep_their_existing_cumulative_changes(pipeline):
    pipeline.grids["角色練度_電擊"][2][2] = 2
    pipeline.run()
    assert pipeline.results["upload"].ok
    assert pipeline.grids["角色練度_變化"][3][1:3] == ["+6", "+5"]


@pytest.mark.parametrize("is_conflicting", [False, True])
def test_dual_element_roles_do_not_double_count_or_hide_conflicting_baselines(pipeline, is_conflicting):
    role = pipeline.roles[13]
    role["name"] = "拉毗：小紅帽"
    pipeline.common_rows[13]["name"] = role["name"]
    pipeline.common_grid[14][0] = role["name"]
    pipeline.grids["角色練度_燃燒"][0][1] = role["name"]
    pipeline.grids["角色練度_變化"][1][1 + 13 * 12] = role["name"]
    old_iron = pipeline.grids["角色練度_鐵甲"]
    pipeline.grids["角色練度_鐵甲"] = _headers([role] + pipeline.roles[-10:]) + [[row[0]] + [1] * 12 + row[1:] for row in old_iron[2:]]
    if is_conflicting:
        pipeline.grids["角色練度_鐵甲"][2][1] = 0
    pipeline.run()
    assert pipeline.results["upload"].ok is not is_conflicting
    if is_conflicting:
        assert pipeline.bodies == []
    else:
        assert pipeline.grids["角色練度_變化"][3][1 + 13 * 12] == "+6"
        assert len(pipeline.bodies) == 1


def test_member_receipt_checks_commit_then_handles_unchanged_without_second_write(pipeline, monkeypatch):
    snapshot = gui.load_healthcheck_snapshot()
    pipeline.phase = "download"
    selected = download.run_nikke_batch_download(
        account="account", healthcheck_snapshot=snapshot, target_member_id="id00",
        expected_member_route=("guild", "target"),
    )
    assert selected.ok and len(selected.outputs["files"]) == 1
    acks = []

    def verify_ack(items, **kw):
        assert len(pipeline.bodies) == 1
        assert kw == {"spreadsheet_id": "target", "require_training_report_receipt": True}
        acks.append(items)
        return "already_updated"

    monkeypatch.setattr(helpers, "_notify_web_app_batch", verify_ack)
    pipeline.phase = "upload"
    def apply():
        return upload.run_nikke_upload(
            account="account", sheet_id="target", expected_union_id="guild",
            healthcheck_snapshot=snapshot, files=selected.outputs["files"],
            expected_members=selected.outputs["expected_members"],
            require_training_report_receipt=True,
        )

    changed = apply()
    assert changed.ok and changed.outputs["_member_report_state"] == "already_updated"
    assert len(acks) == 1
    unchanged = apply()
    assert unchanged.ok and unchanged.outputs["_member_report_state"] == "rebuild_needed"
    assert len(acks) == 1 and len(pipeline.bodies) == 1

@pytest.mark.parametrize("fault", [
    None, "denied", "ambiguous", "wrong_scope", "write_rejected", "bad_receipt",
    "skipped_report", "old_revision", "drift_after_begin",
])
def test_training_fence_at_real_upload_boundary(pipeline, monkeypatch, fault):
    from lib.jobs.training_writer_fence import TrainingWriterGrant

    snapshot = gui.load_healthcheck_snapshot()
    pipeline.phase = "download"
    selected = download.run_nikke_batch_download(
        account="account", healthcheck_snapshot=snapshot, target_member_id="id00",
        expected_member_route=("guild", "target"),
    )
    assert selected.ok and len(selected.outputs["files"]) == 1
    events = []
    admitted = None
    original_apply = helpers._apply_updates

    class Coordinator:
        def begin_training(self, *, spreadsheet_id, alliance_id, operation_id):
            nonlocal admitted
            assert spreadsheet_id == "target" and alliance_id == "guild"
            assert len(operation_id) == 32
            assert not pipeline.bodies
            events.append("begin")
            if fault == "denied":
                return None
            if fault == "ambiguous":
                raise TimeoutError("ambiguous admission")
            if fault == "drift_after_begin":
                pipeline.grids["\u6210\u54e1\u540d\u7a31"][1][0] = "concurrent change"
            admitted = TrainingWriterGrant(
                "other" if fault == "wrong_scope" else spreadsheet_id,
                alliance_id, operation_id, 2,
            )
            return admitted

        def record_legacy_ready(self, grant):
            assert grant == admitted
            assert events == ["begin", "write", "report"]
            events.append("ready")
            return fault != "old_revision"

    def commit(changed):
        if changed:
            assert events == ["begin"]
            events.append("write")
            if fault == "write_rejected":
                return False, []
        return original_apply(changed)

    def notify(items, **kw):
        assert events == ["begin", "write"]
        assert pipeline.bodies and items and kw == {
            "spreadsheet_id": "target", "require_training_report_receipt": True,
        }
        events.append("report")
        if fault == "bad_receipt":
            raise RuntimeError("incomplete receipt")
        return "rebuild_needed" if fault == "skipped_report" else "already_updated"

    monkeypatch.setattr(helpers, "_apply_updates", commit)
    monkeypatch.setattr(helpers, "_notify_web_app_batch", notify)
    pipeline.phase = "upload"
    coordinator = Coordinator()

    def apply():
        return upload.run_nikke_upload(
            account="account", sheet_id="target", expected_union_id="guild",
            healthcheck_snapshot=snapshot, files=selected.outputs["files"],
            expected_members=selected.outputs["expected_members"],
            training_writer_coordinator=coordinator,
        )

    result = apply()
    if fault in {"denied", "ambiguous", "wrong_scope", "drift_after_begin"}:
        assert events == ["begin"] and not pipeline.bodies
    elif fault == "write_rejected":
        assert events == ["begin", "write"] and not pipeline.bodies
    elif fault in {"bad_receipt", "skipped_report"}:
        assert events == ["begin", "write", "report"] and len(pipeline.bodies) == 1
    else:
        assert events == ["begin", "write", "report", "ready"] and len(pipeline.bodies) == 1
    assert result.ok is (fault is None)
    if fault in {"drift_after_begin", "write_rejected", "bad_receipt", "skipped_report", "old_revision"}:
        assert result.outputs["_training_write_status"] == "reconcile_required"
    if fault is None:
        assert apply().ok  # unchanged: no admission, report callback, or second write
        assert len(events) == 4 and len(pipeline.bodies) == 1


_real_upload_route = upload.resolve_character_sheet_for_account


@pytest.mark.parametrize("pipeline", [32], indirect=True)
@pytest.mark.parametrize("case", ["changed", "unchanged", "sheet-failure"])
def test_moon_real_io_boundaries_and_same_snapshot(pipeline, monkeypatch, tmp_path, case):
    """Use production collection/upload/D1 code; replace only external IO."""
    import sqlite3
    from pathlib import Path
    from lib import api
    from lib.jobs import nikke_pipeline
    from lib.jobs.moon_shadow_direct import direct_target

    guild = "501"
    for i, member in enumerate(pipeline.members):
        member.update(member_id=str(70000 + i), synchro_level=460 + i)
        pipeline.grids["成員名稱"][i + 1][2] = member["member_id"]
    roles = {r["name_code"]: r for r in pipeline.roles}
    events = []
    latest_docs = {}

    class FakeRequest:
        async def post(self, url, *, data):
            if url == api.UNIONINFO_URL:
                body = {"card": {"guild_id": guild, "intl_open_id": "fixture", "nikke_area_id": "area"}}
            elif url == api.GUILDMEMBERS_URL:
                assert data["guild_id"] == guild
                body = {"items": pipeline.members}
                events.append("roster")
            elif url == api.USER_CHARACTERS_URL:
                body = {"characters": [{"name_code": c, "grade": 3, "core": 0} for c in roles]}
            elif url == api.CHAR_DETAILS_URL:
                assert set(data["name_codes"]) == set(roles)
                body = {"state_effects": [], "character_details": [
                    {"name_code": c, "skill1_lv": 8, "skill2_lv": 9, "ulti_skill_lv": 10,
                     "favorite_item_tid": "0", "favorite_item_lv": 0,
                     **{f"{slot}_equip_{prop}": 2 for slot in ("head", "arm", "torso", "leg")
                         for prop in ("tier", "lv")}}
                    for c in data["name_codes"]]}
            else:
                pytest.fail(f"Unexpected outbound route: {url}")

            async def response_json():
                return {"data": body}

            return SimpleNamespace(status=200, json=response_json)

    async def session(_state, handle):
        return await handle(SimpleNamespace(request=FakeRequest()))

    for name in ("fetch_union_info", "fetch_guild_members", "fetch_user_characters", "fetch_user_character_details"):
        monkeypatch.setattr(download, name, getattr(api, name))
    monkeypatch.setattr(download, "build_character_details_path", api.build_character_details_path)
    monkeypatch.setattr(upload, "resolve_character_sheet_for_account", _real_upload_route)
    monkeypatch.setattr(upload, "fetch_union_info", api.fetch_union_info)
    monkeypatch.setattr(upload, "load_session", lambda _slug: {"fixture": True})
    monkeypatch.setattr(upload, "load_sheets", lambda: ([{"type":upload.CHAR_DETAILS_TYPE,
                                                       "union_id":guild,"sheet_id":"target","name":"Audit"}], {}))
    monkeypatch.setattr(upload, "run_with_operation_browser",
                        lambda state, handle, **_: download.run_coro_sync(lambda: session(state, handle)))
    monkeypatch.setattr(nikke_pipeline, "_load_union_account_map_from_env",
                        lambda: [{"union_id":guild,"username":"fixture-moon"},{"union_id":"502","username":"fixture-star"}])
    monkeypatch.setattr(nikke_pipeline, "load_sheets", upload.load_sheets)
    monkeypatch.setattr(nikke_pipeline, "resolve_character_sheet_target", upload.resolve_character_sheet_target)
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", gui.load_healthcheck_snapshot)
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *_a, **_kw: pytest.fail("Must not enumerate accounts"))

    def collect(**kw):
        assert kw["account"] == "fixture-moon"
        pipeline.phase = "download"
        result = download.run_nikke_batch_download(**kw, output_dir=tmp_path, session_runner=session)
        latest_docs.clear()
        for name in result.outputs["files"]:
            doc = json.loads((tmp_path / name).read_text(encoding="utf-8"))
            latest_docs[doc["member_id"]] = doc
        return result

    def commit_sheets(**kw):
        assert kw["account"] == "fixture-moon"
        pipeline.phase = "upload"
        events.append("sheets_started")
        result = upload.run_nikke_upload(**kw)
        events.append("sheets_ok" if result.ok else "sheets_failed")
        return result

    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", collect)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", commit_sheets)
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript((Path(__file__).resolve().parents[1]/"docs/healthcheck-shadow-direct.sql").read_text())

        def query(_path, _token, sql, params):
            action = ("d1_write" if sql.startswith("WITH") else
                      "d1_check_empty" if sql.startswith("SELECT 1") else "d1_readback")
            events.append(action)
            with db:
                return [dict(x) for x in db.execute(sql, params).fetchall()]

        # Establish no-change state through the real legacy path on identical fixture data.
        if case == "unchanged":
            with monkeypatch.context() as local:
                local.setattr(nikke_pipeline, "_resolve_accounts", lambda *_: ["fixture-moon"])
                assert nikke_pipeline._run_nikke_pipeline("single", "fixture-moon", None).ok
            assert len(pipeline.bodies) == 1
            events.clear()
            pipeline.bodies.clear()
            pipeline.notifications.clear()
        if case == "sheet-failure":
            pipeline.fail_write_title = "角色練度_鐵甲"

        # The fake Sheets workbook uses the ID 'target'; route validation requires a
        # realistic ID. Alias that ID in the fixture transport metadata and routing.
        env = {"BLABLALINK_MOON_D1_ACCOUNT_ID": "a"*32,
               "BLABLALINK_MOON_D1_DATABASE_ID": "01234567-abcd-abcd-abcd-0123456789ab",
               "BLABLALINK_MOON_D1_API_TOKEN": "fixture-token-"+"x"*30,
               "BLABLALINK_MOON_SHADOW_UNION_ID": guild,
               "BLABLALINK_MOON_SHADOW_SHEET_ID": "target-sheet-fixture",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}
        target = direct_target(env, query=query)
        assert target is not None
        # Real validators must see the same explicit ID at every edge.
        monkeypatch.setattr(upload, "load_sheets", lambda: ([{"type":upload.CHAR_DETAILS_TYPE,
                                                           "union_id":guild,"sheet_id":"target-sheet-fixture","name":"Audit"}], {}))
        monkeypatch.setattr(nikke_pipeline, "load_sheets", upload.load_sheets)
        monkeypatch.setattr(download, "resolve_character_sheet_target", upload.resolve_character_sheet_target)
        grids_before = deepcopy(pipeline.grids)
        result = nikke_pipeline._run_nikke_pipeline("single", None, None, moon_shadow_target=target)
        assert result.ok is (case != "sheet-failure"), result.message
        actual = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM healthcheck_shadow_latest ORDER BY row_number")]
        if case == "sheet-failure":
            assert not actual and "d1_write" not in events
            assert pipeline.grids == grids_before and not pipeline.notifications
            return
        assert events.index("sheets_ok") < events.index("d1_write") < events.index("d1_readback")
        assert len(actual) == 32 and len(latest_docs) == 32
        for wrapped in actual:
            snap = wrapped["member"]
            ident = snap["player"]
            doc = latest_docs[ident]
            assert snap["synchroLevel"] == 460 + int(ident) - 70000
            assert wrapped["spreadsheetId"] == "target-sheet-fixture"
            assert snap["document"] == {k:v for k,v in doc.items() if k != "nickname"}
        if case == "changed":
            assert len(pipeline.bodies) == 1 and pipeline.grids != grids_before and pipeline.notifications
        else:
            assert pipeline.bodies == [] and pipeline.grids == grids_before and not pipeline.notifications
