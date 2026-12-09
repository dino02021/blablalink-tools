
from google.auth.credentials import AnonymousCredentials
from gspread import Client, Spreadsheet
from gspread.exceptions import WorksheetNotFound
import pytest

from lib.google_sheets.workbook_metadata import (
    _InitialMetadataSpreadsheet, initial_training_worksheets, initial_worksheet, open_training_workbook,
)


def test_only_first_worksheets_read_reuses_the_initial_open(monkeypatch):
    requests = []
    def metadata(_sh, params=None):
        requests.append(params)
        return {
            "properties": {"title": "Fixture"},
            "sheets": [{"properties": {
                "sheetId": len(requests),
                "title": "Member",
                "index": 0,
                "sheetType": "GRID",
                "gridProperties": {"rowCount": 32, "columnCount": 24},
            }}],
        }

    monkeypatch.setattr(Spreadsheet, "fetch_sheet_metadata", metadata)
    client = Client(AnonymousCredentials())
    sh = _InitialMetadataSpreadsheet(getattr(client, "http_client", client), "id")
    assert len(requests) == 1
    assert sh.title == "Fixture"
    first, = initial_training_worksheets(sh)
    assert (first.id, first.title, first.row_count, first.col_count) == (1, "Member", 32, 24)
    assert len(requests) == 1
    fresh, = sh.worksheets()
    assert fresh.id == 2 and len(requests) == 2


def test_substitute_client_keeps_public_legacy_interfaces():
    calls = []
    class Sheet:
        def worksheets(self):
            calls.append("worksheets")
            return ["tab"]
    class Client:
        def open_by_key(self, key):
            calls.append(key)
            return Sheet()

    sh = open_training_workbook(Client(), "sheet")
    assert calls == ["sheet"]
    assert initial_training_worksheets(sh) == ["tab"]
    assert calls == ["sheet", "worksheets"]


@pytest.mark.parametrize("title", ["Raid", "Missing"])
def test_named_selection_reuses_only_initial_metadata(monkeypatch, title):
    requests = []
    def metadata(_sh, params=None):
        requests.append(params)
        return {
            "properties": {"title": "Fixture"},
            "sheets": [{"properties": {
                "sheetId": 4, "title": "Raid", "index": 0, "sheetType": "GRID",
                "gridProperties": {"rowCount": 80, "columnCount": 14},
            }, "merges": [{"startRowIndex": len(requests)}]}],
        }

    monkeypatch.setattr(Spreadsheet, "fetch_sheet_metadata", metadata)
    sh = open_training_workbook(Client(AnonymousCredentials()), "id")
    if title == "Missing":
        with pytest.raises(WorksheetNotFound):
            initial_worksheet(sh, title)
    else:
        ws = initial_worksheet(sh, title)
        assert (ws.id, ws.title, ws.row_count, ws.col_count) == (4, "Raid", 80, 14)
    assert len(requests) == 1
    assert sh.fetch_sheet_metadata()["sheets"][0]["merges"] == [{"startRowIndex": 2}]

