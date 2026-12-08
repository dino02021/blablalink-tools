
from google.auth.credentials import AnonymousCredentials
from gspread import Client, Spreadsheet

from lib.google_sheets.workbook_metadata import (
    _InitialMetadataSpreadsheet, initial_training_worksheets, open_training_workbook,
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

