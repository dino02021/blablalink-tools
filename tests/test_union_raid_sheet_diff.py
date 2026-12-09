"""Test raid diff writes against the old authoritative clear/write behavior."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from lib.gui.dialogs import union_raid_upload as dialog
from lib.jobs.union_raid_sheet_diff import build_raid_sheet_patch


SHEET = 7
LAST = 5
RICH = dialog._build_damage_text_runs("9,123\n8", [1])
IMAGE = '=IFERROR(IMAGE("https://example.invalid/team"),IMAGE("https://example.invalid/fallback"))'
BLACK = {"foregroundColorStyle": {"rgbColor": {}}}

NAMES = [
    {"range": "A2:A2", "values": [["Member 1"]]},
    {"range": "B2:B2", "values": [[751]]},
    {"range": "D2:D2", "values": [["II"]]},
]
FORMULAS = [{"range": "C3:C3", "values": [[IMAGE]]}]
DAMAGE = [((2, 3), "9,123\n8", RICH)]
HEIGHTS = {2: 44, 3: 55}


def fixture(current, sizes, *, trailing_rows=0):
    return {
        "properties": {"defaultFormat": {"textFormat": BLACK}},
        "sheets": [{
            "properties": {"sheetId": SHEET, "gridProperties": {"rowCount": 20, "columnCount": 30}},
            "merges": [
                {"sheetId": SHEET, "startRowIndex": 1, "endRowIndex": 3, "endColumnIndex": 1},
                {"sheetId": SHEET, "startRowIndex": 5, "endRowIndex": 7, "endColumnIndex": 2},
            ],
            "data": [{
                "startRow": 1,
                "rowMetadata": [{"pixelSize": sizes[r]} for r in range(2, LAST + 1)],
                "rowData": [{"values": [deepcopy(current.get((r,c), {})) for c in range(1, 13)]}
                            for r in range(2, LAST + 1 - trailing_rows)],
            }],
        }],
    }


def build(data, formula_updates=FORMULAS, damages=DAMAGE):
    return build_raid_sheet_patch(data, SHEET, LAST, NAMES, formula_updates, damages, HEIGHTS)


def apply(current, sizes, requests):
    """Model both supported Sheets requests, with field masks enforced."""
    for req in requests:
        if "updateCells" in req:
            delta = req["updateCells"]
            assert delta["fields"] == "userEnteredValue,textFormatRuns"
            assert delta["start"]["sheetId"] == SHEET
            for i, out in enumerate(delta["rows"][0]["values"]):
                pos = (delta["start"]["rowIndex"] + 1, delta["start"]["columnIndex"] + 1 + i)
                cell = current.setdefault(pos, {})
                for k in ("userEnteredValue", "textFormatRuns"):
                    cell.pop(k, None)
                    if k in out:
                        cell[k] = deepcopy(out[k])
        else:
            delta = req["updateDimensionProperties"]
            assert delta["fields"] == "pixelSize"
            assert delta["range"]["sheetId"] == SHEET
            sizes[delta["range"]["startIndex"] + 1] = delta["properties"]["pixelSize"]


def entered(name, value, **extra):
    return {"userEnteredValue": {name: value}, **extra}


def test_existing_sheet_is_noop_with_google_canonical_runs_and_omitted_trailing_data():
    actual_runs = [
        {"format": {"foregroundColor": {}, "foregroundColorStyle": {"rgbColor": {}}}},
        {"startIndex": 6, "format": {"foregroundColorStyle": {"rgbColor": {
            "red": 0.8, "green": 0.25490198, "blue": 0.14509805}}}},
    ]
    data = fixture({
        (2, 1): entered("stringValue", "Member 1"),
        (2, 2): entered("numberValue", 751),
        (2, 3): entered("stringValue", "9,123\n8", textFormatRuns=actual_runs),
        (2, 4): entered("stringValue", "II"),
        (3, 3): entered("formulaValue", IMAGE, dataSourceFormula={"dataExecutionStatus": {"state": "SUCCEEDED"}}),
    }, {2: 44, 3: 55, 4: 21, 5: 21}, trailing_rows=2)
    assert build(data) == []


def test_changes_stale_content_reset_font_runs_and_unchanged_styles():
    current = {
        (2, 1): entered("stringValue", "Member 1", note="keep name note"),
        (2, 2): entered("stringValue", "751", note="keep typed distinction note"),
        (2, 3): entered("numberValue", 9123, userEnteredFormat={"backgroundColor": "same"}),
        (2, 4): entered("stringValue", "II"),
        (3, 3): entered("formulaValue", IMAGE.replace("team", "old")),
        (4, 12): entered("formulaValue", "=SUM(Q4:R4)", note="keep stale note"),
        (5, 5): entered("stringValue", "manual", textFormatRuns=[{"format":{"bold":True}}]),
        (5, 13): entered("stringValue", "do not own this limit"),
    }
    outside = current.pop((5, 13))
    size = {2: 44, 3: 35, 4: 21, 5: 22}
    legacy = deepcopy(current)
    # Legacy first erases A:L values/runs, then writes fixed payloads.
    for cell in legacy.values():
        cell.pop("userEnteredValue", None)
        cell.pop("textFormatRuns", None)
    legacy_entries = {
        (2, 1): entered("stringValue", "Member 1"),
        (2, 2): entered("numberValue", 751),
        (2, 3): entered("stringValue", "9,123\n8", textFormatRuns=RICH),
        (2, 4): entered("stringValue", "II"),
        (3, 3): entered("formulaValue", IMAGE),
    }
    for pos, data in legacy_entries.items():
        legacy.setdefault(pos, {}).update(data)
    legacy[(5, 13)] = deepcopy(outside)
    legacy_size = {**size, **HEIGHTS}
    requests = build(fixture(current, size))
    coords = [(x["updateCells"]["start"]["rowIndex"] + 1,
               x["updateCells"]["start"]["columnIndex"] + 1,
               len(x["updateCells"]["rows"][0]["values"])) for x in requests if "updateCells" in x]
    assert coords == [(2, 2, 2), (3, 3, 1), (4, 12, 1), (5, 5, 1)]
    current[(5, 13)] = outside
    apply(current, size, requests)
    assert current[(2, 1)] == entered("stringValue", "Member 1", note="keep name note")
    assert current[(2, 2)] == entered("numberValue", 751, note="keep typed distinction note")
    assert current[(2, 3)] == entered("stringValue", "9,123\n8", textFormatRuns=RICH,
                                      userEnteredFormat={"backgroundColor": "same"})
    assert current[(2, 4)] == entered("stringValue", "II")
    assert current[(3, 3)] == entered("formulaValue", IMAGE)
    assert current[(4, 12)] == {"note": "keep stale note"}
    assert current[(5, 5)] == {}
    assert current[(5, 13)] == entered("stringValue", "do not own this limit")
    assert size == {2: 44, 3: 55, 4: 21, 5: 22}
    assert {k: v for k, v in current.items() if v} == {k: v for k, v in legacy.items() if v}
    assert size == legacy_size



@pytest.mark.parametrize("change", ["partial_heights", "no_value_grid", "wrong_origin", "crosses_merge", "spill", "non_anchor", "chip", "connected", "height"])
def test_uncertain_grids_use_legacy_fallback(change):
    data = fixture({}, {2: 44, 3: 55, 4: 21, 5: 21})
    sheet = data["sheets"][0]
    block = sheet["data"][0]
    values = block["rowData"][0]["values"]
    if change == "partial_heights":
        block["rowMetadata"].pop()
    elif change == "no_value_grid":
        block.pop("rowData")
    elif change == "wrong_origin":
        block["startRow"] += 1
    elif change == "crosses_merge":
        sheet["merges"].append({"sheetId": SHEET, "startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 10, "endColumnIndex": 14})
    elif change == "spill":
        values[5]["effectiveValue"] = {"numberValue": 42}
    elif change == "non_anchor":
        block["rowData"][1]["values"][0] = entered("stringValue", "unexpected covered cell")
    elif change == "chip":
        values[4]["chipRuns"] = [{"startIndex": 0}]
    elif change == "connected":
        values[4] = entered("formulaValue", "=CONNECTED()", dataSourceFormula={"dataSourceId": "other"})
    elif change == "height":
        block["rowMetadata"][1].pop("pixelSize")
    assert build(data) is None


def test_default_black_run_only_skipped_when_a_color_is_known():
    cells = {(2, 3): entered("stringValue", "9123")}
    data = fixture(cells, {2: 44, 3: 55, 4: 21, 5: 21})
    black_only = [((2, 3), "9123", dialog._build_damage_text_runs("9123", []))]
    changes = build(data, damages=black_only)
    assert not any(
        x["updateCells"]["start"]["rowIndex"] == 1
        and x["updateCells"]["start"]["columnIndex"] <= 2
        < x["updateCells"]["start"]["columnIndex"] + len(x["updateCells"]["rows"][0]["values"])
        for x in changes if "updateCells" in x
    )
    data.pop("properties")
    changes = build(data, damages=black_only)
    damaged = [cell for x in changes if "updateCells" in x for cell in x["updateCells"]["rows"][0]["values"]
               if cell.get("userEnteredValue", {}).get("stringValue") == "9123"]
    assert damaged and damaged[0]["textFormatRuns"]


def test_atomic_validation_rejection_enables_the_legacy_compatibility_path(monkeypatch):
    monkeypatch.setenv("BLABLALINK_RAID_DIFF_WRITES", "1")
    monkeypatch.setattr(dialog, "read_raid_grid", lambda *args: {})
    monkeypatch.setattr(dialog, "build_raid_sheet_patch", lambda *args: [{"updateCells": {}}])
    monkeypatch.setattr(dialog, "log_exc", lambda _: None)

    class ValidationError(Exception):
        response = SimpleNamespace(status_code=400)

    monkeypatch.setattr(dialog.gspread.exceptions, "APIError", ValidationError)

    def write(batch):
        raise ValidationError("atomic patch rejected")

    assert dialog._apply_changed_raid_grid(
        SimpleNamespace(batch_update=write), SimpleNamespace(id=SHEET, row_count=10),
        LAST, [], [], [], {}
    ) is False


def test_ambiguous_write_error_is_not_retried_in_the_legacy_path(monkeypatch):
    monkeypatch.setenv("BLABLALINK_RAID_DIFF_WRITES", "1")
    monkeypatch.setattr(dialog, "read_raid_grid", lambda *args: {})
    monkeypatch.setattr(dialog, "build_raid_sheet_patch", lambda *args: [{"updateCells": {}}])
    calls = []
    def write(batch):
        calls.append(batch)
        raise TimeoutError("possibly delivered")
    with pytest.raises(TimeoutError):
        dialog._apply_changed_raid_grid(SimpleNamespace(batch_update=write), SimpleNamespace(id=SHEET,row_count=10),
                                        LAST, [], [], [], {})
    assert len(calls) == 1


def test_upload_noop_still_posts_exact_web_payload(monkeypatch):
    calls = []
    sh = SimpleNamespace(worksheet=lambda _: ws, batch_update=lambda _: pytest.fail("format write"))
    ws = SimpleNamespace(title="2026/12 fixture", row_count=65, col_values=lambda _: ["name"],
                          batch_update=lambda *_a, **_k: pytest.fail("values write"))
    monkeypatch.setattr(dialog, "get_gspread_client", lambda: SimpleNamespace(open_by_key=lambda _: sh))
    monkeypatch.setattr(dialog, "_load_nikke_upload_maps", lambda: ({1234: "Rapi"}, {}))
    monkeypatch.setattr(dialog, "_extract_step_columns", lambda _: {1: {"damage_col": 3, "level_col": 4}})
    monkeypatch.setattr(dialog, "_extract_member_rows", lambda *_: [2])
    monkeypatch.setattr(dialog, "_resolve_raid_plan_sheet_for_union_upload", lambda _: ("plan", "u"))
    monkeypatch.setattr(dialog, "_apply_changed_raid_grid", lambda *_: True)
    def notify(month, sheet, members, **kwargs):
        calls.append((month, sheet, members, kwargs))
        return True, "still planned"
    monkeypatch.setattr(dialog, "_notify_union_web_app", notify)
    item = {"username": "Member", "lv": 751, "data": [{"step": 1, "damage": 9123, "squad_id": [1234]}]}
    assert dialog._upload_to_sheets("damage", "2026/12", [item]) == (True, True, "still planned")
    assert len(calls) == 1
    assert calls[0][:2] == ("2026/12", "plan")
    assert calls[0][2][0]["attacks"][0]["team_names"][0] == "Rapi"
    assert calls[0][3]["damage_sheet_id"] == "damage"


def test_raid_layout_batch_returns_formatted_values_and_keeps_inner_blanks():
    calls = []

    def batch(ranges, **params):
        calls.append((ranges, params))
        return [[["Name", "", "Boss A"]], [["Name"], [], ["Member"]]]

    headers, column = dialog._read_raid_header_and_column(SimpleNamespace(batch_get=batch))
    assert calls == [(["A1:1", "A1:A"], {"value_render_option": "FORMATTED_VALUE"})]
    assert headers == ["Name", "", "Boss A"]
    assert column == ["Name", "", "Member"]


def test_raid_layout_batch_distinguishes_empty_from_unsupported_shape():
    assert dialog._read_raid_header_and_column(SimpleNamespace(batch_get=lambda *_a, **_k: [[], []])) == ([], [])
    assert dialog._read_raid_header_and_column(SimpleNamespace(batch_get=lambda *_a, **_k: [[], [["a", "b"]]])) == (None, None)
    assert dialog._read_raid_header_and_column(SimpleNamespace()) == (None, None)


def test_raid_layout_batch_does_not_retry_quota_error(monkeypatch):
    class QuotaError(Exception):
        response = SimpleNamespace(status_code=429)

    def batch(*_a, **_k):
        raise QuotaError()

    monkeypatch.setattr(dialog.gspread.exceptions, "APIError", QuotaError)
    with pytest.raises(QuotaError):
        dialog._read_raid_header_and_column(SimpleNamespace(batch_get=batch))


def test_raid_layout_and_catalog_reads_overlap_without_sharing_sheets(monkeypatch):
    from threading import Event, get_ident

    caller = get_ident()
    catalog_running = Event()
    layout_running = Event()

    def catalog():
        assert get_ident() != caller
        catalog_running.set()
        assert layout_running.wait(2)
        return {1: "one"}, {1: "icon"}

    def read_layout(_):
        assert get_ident() == caller
        assert catalog_running.wait(2)
        layout_running.set()
        return ["Header"], ["Header", "Member"]

    monkeypatch.setattr(dialog, "_load_nikke_upload_maps", catalog)
    monkeypatch.setattr(dialog, "_read_raid_header_and_column", read_layout)
    monkeypatch.setattr(dialog, "_extract_step_columns", lambda _ws, **_k: {1: {"damage_col": 3}})
    monkeypatch.setattr(dialog, "_extract_member_rows", lambda _sh, _ws, rows: [len(rows)])
    assert dialog._load_raid_upload_inputs(None, None) == ({1: "one"}, {1: "icon"}, {1: {"damage_col": 3}}, [2])
def test_raid_scope_reads_only_named_sheet_column_merges_and_checks_id():
    from types import SimpleNamespace
    from lib.gui.dialogs import union_raid_upload as dialog

    tab = SimpleNamespace(title="O'Brien Raid", id=9)
    merges = [{"startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}]

    for matched in (True, False):
        calls = []

        def fetch_metadata(params=None):
            calls.append(params)
            response_id = 9 if params is None or matched else 10
            return {"sheets": [{"properties": {"sheetId": response_id}, "merges": merges}]}

        book = SimpleNamespace(fetch_sheet_metadata=fetch_metadata)
        snapshot = dialog._read_raid_column_a_merge_metadata(book, tab)
        assert snapshot["sheets"][0]["properties"]["sheetId"] == 9
        assert snapshot["sheets"][0]["merges"] == merges
        assert calls[0] == {
            "ranges": ["'O''Brien Raid'!A:A"],
            "fields": "sheets(properties(sheetId),merges)",
        }
        assert calls[1:] == ([] if matched else [None])
