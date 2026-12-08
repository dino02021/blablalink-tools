"""One native metadata fetch for an upload's initial workbook/tab discovery."""

from gspread import Client, Spreadsheet
from gspread.exceptions import APIError


class _InitialMetadataSpreadsheet(Spreadsheet):
    def __init__(self, transport, sheet_id):
        self._initial_spreadsheet_metadata = None
        self._opening_with_metadata = True
        self._reading_initial_worksheets = False
        super().__init__(transport, {"id": sheet_id})
        self._opening_with_metadata = False

    def fetch_sheet_metadata(self, params=None):
        if self._reading_initial_worksheets and params is None and self._initial_spreadsheet_metadata is not None:
            snapshot = self._initial_spreadsheet_metadata
            self._initial_spreadsheet_metadata = None
            return snapshot
        snapshot = super().fetch_sheet_metadata(params)
        if self._opening_with_metadata and params is None:
            self._initial_spreadsheet_metadata = snapshot
        return snapshot

    def take_initial_worksheets(self):
        self._reading_initial_worksheets = True
        try:
            return self.worksheets()
        finally:
            self._reading_initial_worksheets = False
            self._initial_spreadsheet_metadata = None


def open_training_workbook(client, key):
    """Open a fresh workbook while retaining only its first metadata response."""
    if isinstance(client, Client):
        # gspread 5 hands Spreadsheet a Client; 6 has a dedicated HTTPClient.
        transport = getattr(client, "http_client", client)
        try:
            return _InitialMetadataSpreadsheet(transport, key)
        except APIError as exc:
            # Keep open_by_key's original missing/permission behavior.
            if exc.response.status_code not in (403, 404):
                raise
    return client.open_by_key(key)


def initial_training_worksheets(book, *, fallback=True):
    if isinstance(book, _InitialMetadataSpreadsheet):
        return book.take_initial_worksheets()
    return book.worksheets() if fallback else None
