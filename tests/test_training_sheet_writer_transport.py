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
            return dict(status="granted", operation=payload["operation"], epoch=2,
                        ticket="a0b1c2d3-0000-4000-8000-000000000111")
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
