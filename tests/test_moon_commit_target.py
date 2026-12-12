from types import SimpleNamespace
import json

from lib.jobs.moon_commit_target import MoonCommitTarget, MOON_BOOK, first_commit_observer, private_create_once

def source():
    rows=[{"player":str(i),"observedAt":90+i,"document":{"member_id":str(i)}} for i in range(1,33)]
    download=SimpleNamespace(ok=True,stats={"ok_count":32,"total_count":32},
        outputs={"expected_members":[{"member_id":m["player"]} for m in rows]})
    return rows,download

def test_provider_ack_persists_the_original_native_cohort_once(tmp_path):
    rows,job=source()
    calls=[]
    def before(book,ids):
        calls.append(("before",book,len(ids)))
        return {"spreadsheetId":book},"f"*64
    def after(book,pre,body,revision,ids):
        calls.append(("after",book,len(ids)))
        assert pre.get("spreadsheetId")==book and body=={"requests":[{"updateCells":{}}]} and revision=="f"*64
        return {"preimage_sha256":"a"*64,"postimage_sha256":"b"*64,"request_sha256":"c"*64}
    target=MoonCommitTarget("moon-guild","same-job",before,after,private_create_once(tmp_path))
    observe=first_commit_observer(target,"moon-guild",MOON_BOOK,job,rows)
    assert observe(MOON_BOOK,{"requests":[{"updateCells":{}}]},150,151)
    assert not observe(MOON_BOOK,{"requests":[{"updateCells":{}}]},150,151)
    doc=json.loads(next(tmp_path.glob("moon-commit-*.json")).read_bytes())
    assert len(doc["source"])==32 and doc["source"][0]["observedAt"]==91 and doc["acknowledged_ms"]==151
    assert [x[0] for x in calls]==["before","after"]
    assert not private_create_once(tmp_path)("same-job",doc)

def test_partial_and_missing_postimage_never_certify(tmp_path):
    rows,job=source()
    target=MoonCommitTarget("moon-guild","same-job",lambda *_:({"spreadsheetId":MOON_BOOK},"f"*64),
                            lambda *_:False,private_create_once(tmp_path))
    assert first_commit_observer(target,"moon-guild",MOON_BOOK,job,rows[:-1]) is None
    assert first_commit_observer(target,"moon-guild","another-book",job,rows) is None
    observe=first_commit_observer(target,"moon-guild",MOON_BOOK,job,rows)
    assert not observe(MOON_BOOK,{"requests":[{"updateCells":{}}]},150,151)
    assert not list(tmp_path.iterdir())
