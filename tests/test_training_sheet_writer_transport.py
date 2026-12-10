import time
from lib.jobs.training_writer_fence import acquire_training_grant
from lib.jobs.training_sheet_writer_transport import configured_training_writer

BOOK = "fixture_training_workbook"
SECRET = "s" * 30


def test_training_writer_route_is_scoped_and_failure_never_authorizes_write():
    env = dict(BLABLALINK_TRAINING_SHEET_WRITER_ENABLED="1",
               BLABLALINK_MOON_SHADOW_SHEET_ID=BOOK, BLABLALINK_MOON_SHADOW_UNION_ID="321",
               BLABLALINK_MOON_SHADOW_ORIGIN="https://training.example.org",
               BLABLALINK_MOON_ACCESS_CLIENT_ID="fixture-client-123.access", BLABLALINK_MOON_ACCESS_CLIENT_SECRET=SECRET)
    sent = []

    def send(origin, path, payload, headers):
        assert origin == env["BLABLALINK_MOON_SHADOW_ORIGIN"]
        assert path == "/v1/training/sheet-writer"
        assert headers["CF-Access-Client-Secret"] == SECRET
        sent.append(payload)
        if payload["action"] == "begin":
            ticket = "a0b1c2d3-0000-4000-8000-000000000111"
            terminal = {"url": "https://script.google.com/macros/s/"+"a"*30+"/exec", "marker":[42,2,3],
                        "authorization":{"epoch":2,"operation":payload["operation"],"ticket":ticket,
                                         "expiresAt":time.time_ns()//1_000_000+5000,"mac":"a"*64}}
            return dict(status="granted", operation=payload["operation"], epoch=2,ticket=ticket,terminal=terminal)
        return None

    assert configured_training_writer(workbook=BOOK, alliance="321", environ={}) is None
    assert configured_training_writer(workbook="different-workbook", alliance="42", environ=env, post=send) is None
    assert not sent
    writer = configured_training_writer(workbook=BOOK, alliance="321", environ=env, post=send)
    ticket = acquire_training_grant(writer, spreadsheet_id=BOOK, alliance_id="321")
    assert ticket.revision == 2
    assert not writer.record_legacy_ready(ticket)
    assert sent[1]["ticket"] == ticket.ticket
    assert sent[1]["operation"] == sent[0]["operation"]

def test_managed_marker_is_in_the_same_batch_but_not_in_the_report_request():
    from types import SimpleNamespace
    from lib.gui.dialogs.nikke_upload import _apply_updates

    class Book:
        id = BOOK
        body = None

        def batch_update(self, value):
            assert self.body is None
            self.body = value

    class Worksheet:
        title, id, row_count, col_count = "training", 17, 32, 10
        spreadsheet = Book()

    ws = Worksheet()
    ok, receipt = _apply_updates({ws: [(2, 2, [10])]}, terminal=(BOOK, [42, 2, 3],
                                  {"epoch": 2, "operation": "op", "ticket": "ticket"}))
    assert ok and receipt == [{"sheet_name": "training", "ranges": ["B2:B2"]}]
    req = ws.spreadsheet.body["requests"]
    assert [x["updateCells"]["start"]["sheetId"] for x in req] == [17, 42]
    assert '"ticket"' in req[1]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]["stringValue"]

def test_prewrite_capture_is_complete_and_uses_original_documents_without_legacy_ack():
    from types import SimpleNamespace
    from lib.jobs.moon_shadow_capture import MoonShadowTarget, enqueue_moon_shadow

    incoming = [{"player": str(i), "document": {"fixture": i}} for i in range(1, 33)]
    sent = []
    dest = MoonShadowTarget("321", BOOK, "gha_1_1", lambda x: sent.append(x) is None, "a" * 64)
    download = SimpleNamespace(ok=True, stats={"ok_count": 32, "total_count": 32},
                               outputs={"expected_members": [{"member_id": x["player"]} for x in incoming]})
    assert enqueue_moon_shadow(dest, "321", BOOK, download, None, incoming[:-1], prewrite=True) == "held"
    assert not sent
    assert enqueue_moon_shadow(dest, "321", BOOK, download, None, incoming, prewrite=True) == "queued"
    assert len(sent) == 1
    assert {x["player"]: x["document"] for x in sent[0]["members"]} == {
        x["player"]: x["document"] for x in incoming}
