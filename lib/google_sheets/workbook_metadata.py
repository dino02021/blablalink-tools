"""One native metadata fetch for an upload's initial workbook/tab discovery."""

from gspread import Client, Spreadsheet
from gspread.exceptions import APIError


class _InitialMetadataSpreadsheet(Spreadsheet):
    def __init__(self, transport, sheet_id, *, tab_properties_only=False):
        self._initial_spreadsheet_metadata = None
        self._opening_with_metadata = True
        self._reading_initial_tabs = False
        self._tab_properties_only = tab_properties_only
        super().__init__(transport, {"id": sheet_id})
        self._opening_with_metadata = False

    def fetch_sheet_metadata(self, params=None):
        if self._reading_initial_tabs and params is None and self._initial_spreadsheet_metadata is not None:
            snapshot = self._initial_spreadsheet_metadata
            self._initial_spreadsheet_metadata = None
            return snapshot
        if self._opening_with_metadata and params is None and self._tab_properties_only:
            try:
                snapshot = super().fetch_sheet_metadata({"fields": "properties,sheets(properties)"})
            except APIError as exc:
                if getattr(getattr(exc, "response", None), "status_code", None) != 400:
                    raise
            else:
                if (isinstance(snapshot, dict) and isinstance(snapshot.get("properties"), dict)
                        and isinstance(snapshot.get("sheets"), list) and snapshot["sheets"]
                        and all(isinstance(s, dict) and isinstance(s.get("properties"), dict)
                                for s in snapshot["sheets"])):
                    self._initial_spreadsheet_metadata = snapshot
                    return snapshot
        snapshot = super().fetch_sheet_metadata(params)
        if self._opening_with_metadata and params is None:
            self._initial_spreadsheet_metadata = snapshot
        return snapshot

    def take_initial_tabs(self, select, *args):
        self._reading_initial_tabs = True
        try:
            return select(*args)
        finally:
            self._reading_initial_tabs = False
            self._initial_spreadsheet_metadata = None


def open_workbook_for_tab_selection(client, key, *, tab_properties_only=False):
    """Open a fresh workbook while retaining only its first metadata response."""
    if isinstance(client, Client):
        # gspread 5 hands Spreadsheet a Client; 6 has a dedicated HTTPClient.
        transport = getattr(client, "http_client", client)
        try:
            return _InitialMetadataSpreadsheet(transport, key, tab_properties_only=tab_properties_only)
        except APIError as exc:
            # Keep open_by_key's original missing/permission behavior.
            if exc.response.status_code not in (403, 404):
                raise
    return client.open_by_key(key)


open_training_workbook = open_workbook_for_tab_selection


def initial_worksheet(book, title):
    if isinstance(book, _InitialMetadataSpreadsheet):
        return book.take_initial_tabs(book.worksheet, title)
    return book.worksheet(title)


def initial_training_worksheets(book, *, fallback=True):
    if isinstance(book, _InitialMetadataSpreadsheet):
        return book.take_initial_tabs(book.worksheets)
    return book.worksheets() if fallback else None
