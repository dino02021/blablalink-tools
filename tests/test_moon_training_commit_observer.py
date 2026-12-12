from copy import deepcopy
from unittest.mock import patch
import requests
from lib.gui.dialogs import nikke_upload as upload


class Workbook:
    id = "fixture"

    def __init__(self, fail=False):
        self.fail = fail
        self.requests = []

    def batch_update(self, body):
        self.requests.append(deepcopy(body))
        if self.fail:
            raise requests.Timeout("ambiguous")
        return {"spreadsheetId":self.id,"replies":[{} for _ in body["requests"]]}


class Tab:
    id, title, row_count, col_count = 2,"Fixture",35,12

    def __init__(self, workbook):
        self.spreadsheet=workbook


def test_exact_ack_emits_original_only_and_does_not_resubmit_after_sink_failure():
    book=Workbook()
    calls=[]
    def observe(*args):
        calls.append(args)
        raise OSError("private sink unavailable")
    with patch.object(upload,"log_msg"):
        ack,_=upload._apply_updates({Tab(book):[(4,2,[9,10])]},observe_commit=observe)
    assert ack and len(calls)==len(book.requests)==1
    assert calls[0][0]==book.id and calls[0][1]==book.requests[0] and calls[0][2]<=calls[0][3]


def test_uncertain_or_no_change_never_mints_a_receipt():
    book=Workbook(fail=True)
    calls=[]
    with patch.object(upload,"_read_training_values",return_value={}):
        with patch.object(upload,"_source_row",return_value=[None,9]):
            ack,_=upload._apply_updates({Tab(book):[(4,2,[9])]},observe_commit=lambda *a:calls.append(a))
    assert ack and len(book.requests)==1
    assert upload._apply_updates({},observe_commit=lambda *a:calls.append(a))==(True,[])
    assert not calls
