"""Write packing tests use synthetic cells only; no network traffic."""
import json

import pytest
import requests

from lib.gui.dialogs.nikke_upload import _apply_updates, _filter_unchanged_updates


class Book:
    id = "training-test"

    def __init__(self, fail=None, apply=True):
        self.fail = fail
        self.apply = apply
        self.calls = []
        self.reads = 0
        self.cells = {}
        self.titles = {}

    def batch_update(self, payload):
        self.calls.append(payload)
        if self.apply:
            for req in payload["requests"]:
                update = req["updateCells"]
                assert update["fields"] == "userEnteredValue"
                start = update["start"]
                for r, row in enumerate(update["rows"], start["rowIndex"]):
                    for c, cell in enumerate(row["values"], start["columnIndex"]):
                        key = (start["sheetId"], r, c)
                        assert key not in self.cells
                        value = cell.get("userEnteredValue")
                        self.cells[key] = next(iter(value.values())) if value else ""
        if self.fail:
            raise self.fail

    def values_batch_get(self, ranges, *, params):
        assert params == {"valueRenderOption": "UNFORMATTED_VALUE"}
        self.reads += 1
        grids = []
        for target in ranges:
            sheet_id = self.titles[target.split("!", 1)[0][1:-1]]
            grids.append({"values": [
                [self.cells.get((sheet_id, row, col), "") for col in range(8)]
                for row in range(10)
            ]})
        return {"valueRanges": grids}


class Sheet:
    row_count = 10
    col_count = 8

    def __init__(self, book, sheet_id, title):
        self.spreadsheet = book
        self.id = sheet_id
        self.title = title
        book.titles[title] = sheet_id


def test_packing_never_writes_holes_and_preserves_notification_order_and_types():
    book = Book()
    training = Sheet(book, 42, "角色練度_電擊")
    changes = Sheet(book, 9, "角色練度_變化")
    plan = {
        training: [(7, 3, ["=literal", None]), (3, 3, [0, False]), (4, 3, [3.2, True]),
                   (3, 7, ["T9"]), (4, 8, ["SR15"]), (4, 7, ["same"]), (5, 7, ["ok", "+2"])],
        changes: [(4, 2, ["+1"]), (5, 2, ["+2"])],
    }
    ok, notify = _apply_updates(plan)
    assert ok
    assert book.reads == 0 and len(book.calls) == 1
    assert len(book.calls[0]["requests"]) == 5
    assert book.cells == {
        (42, 2, 2): 0, (42, 2, 3): False, (42, 3, 2): 3.2, (42, 3, 3): True,
        (42, 2, 6): "T9", (42, 3, 6): "same", (42, 3, 7): "SR15", (42, 4, 6): "ok", (42, 4, 7): "+2",
        (42, 6, 2): "=literal", (42, 6, 3): "", (9, 3, 1): "+1", (9, 4, 1): "+2",
    }
    assert notify == [
        {"sheet_name": training.title, "ranges": ["C3:D3", "G3:G3", "C4:D4", "G4:H4", "G5:H5", "C7:D7"]},
        {"sheet_name": changes.title, "ranges": ["B4:B4", "B5:B5"]},
    ]


@pytest.mark.parametrize("issue", [
    [(3, 3, [False]), (3, 3, [0])],
    [(3, 8, [4, 5])],
    [(3, 3, [float("inf")])],
])
def test_preflight_abort_does_not_submit_partial_data(issue):
    book = Book()
    earlier = Sheet(book, 42, "training")
    later = Sheet(book, 9, "changes")
    with pytest.raises(ValueError):
        _apply_updates({earlier: [(3, 3, [1])], later: issue})
    assert book.calls == []
    assert book.reads == 0


def test_unchanged_returns_no_request_or_notification():
    book = Book()
    training = Sheet(book, 42, "training")
    values = {training: [[], [], ["member", "", 17]]}
    assert _apply_updates(_filter_unchanged_updates({training: [(3, 2, [None, "17"])]}, values)) == (True, [])
    assert book.calls == []


@pytest.mark.parametrize("committed", [False, True])
def test_timeout_checks_values_and_never_replays_the_write(committed):
    book = Book(fail=requests.Timeout(), apply=committed)
    training = Sheet(book, 42, "training")
    changes = Sheet(book, 9, "changes")
    plan = {training: [(3, 2, [1]), (4, 2, [2])], changes: [(4, 5, ["+2"])]}
    if committed:
        ok, notify = _apply_updates(plan)
        assert ok and notify[-1]["ranges"] == ["E4:E4"]
    else:
        with pytest.raises(ValueError, match="寫入結果未確認"):
            _apply_updates(plan)
    assert len(book.calls) == 1
    assert book.reads == 1


def test_rejected_batch_propagates_without_notify_read_or_retry():
    error = RuntimeError("batch rejected")
    book = Book(fail=error, apply=False)
    training = Sheet(book, 42, "training")
    with pytest.raises(RuntimeError) as raised:
        _apply_updates({training: [(3, 4, [1]), (4, 4, [2])]})
    assert raised.value is error and book.reads == 0 and len(book.calls) == 1

def test_packing_exactly_preserves_both_float_signs_and_literal_strings():
    book = Book()
    training = Sheet(book, 42, "training")
    _apply_updates({training: [(3, 4, [0.0, -0.0, "=A1"]), (4, 4, [-0.0, 0.0, "2"])]})
    block = book.calls[0]["requests"][0]["updateCells"]["rows"]
    assert json.dumps(block) == (
        '[{"values": [{"userEnteredValue": {"numberValue": 0.0}}, '
        '{"userEnteredValue": {"numberValue": -0.0}}, {"userEnteredValue": {"stringValue": "=A1"}}]}, '
        '{"values": [{"userEnteredValue": {"numberValue": -0.0}}, '
        '{"userEnteredValue": {"numberValue": 0.0}}, {"userEnteredValue": {"stringValue": "2"}}]}]'
    )


def test_mixed_spreadsheets_abort_before_earlier_sheet_is_written():
    book = Book()
    other = Book()
    other.id = "unrelated"
    a = Sheet(book, 42, "training")
    b = Sheet(other, 19, "changes")
    with pytest.raises(ValueError, match="不同試算表"):
        _apply_updates({a: [(3, 4, [1])], b: [(3, 4, [2])]})
    assert not book.calls and not other.calls
