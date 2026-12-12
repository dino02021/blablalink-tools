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

def test_normal_pipeline_mints_only_moon_receipt_from_original_download(monkeypatch,tmp_path):
    from lib.jobs import nikke_pipeline as pipeline
    from lib.jobs.common import JobResult
    rows,job=source()
    wanted=[]
    snapshot=object()
    monkeypatch.delenv(pipeline.PROFILE_ENV,raising=False)
    monkeypatch.setattr(pipeline,"_resolve_accounts",lambda *_:["moon-acct","other-acct"])
    monkeypatch.setattr(pipeline,"load_healthcheck_snapshot",lambda:snapshot)
    monkeypatch.setattr(pipeline,"resolve_character_sheet_target",
                        lambda g: (MOON_BOOK,"Moon") if g=="moon-guild" else ("other-book","Other"))
    def download(account,healthcheck_snapshot,moon_shadow_union):
        assert healthcheck_snapshot is snapshot and moon_shadow_union=="moon-guild"
        if account=="moon-acct":
            return JobResult(ok=True,message="fixture",stats=job.stats,outputs={
                **job.outputs,"guild_id":"moon-guild","files":["native"],"_moon_shadow_rows":rows})
        return JobResult(ok=True,message="fixture",stats={"ok_count":30,"total_count":32},outputs={
            "guild_id":"other-guild","files":["other"],"expected_members":[]})
    def upload(**kwargs):
        wanted.append(kwargs["account"])
        if kwargs["account"]=="moon-acct":
            assert kwargs["expected_union_id"]=="moon-guild"
            assert kwargs["moon_commit_observer"](MOON_BOOK,{"requests":[{"updateCells":{}}]},150,151)
        else:
            assert "expected_union_id" not in kwargs and "moon_commit_observer" not in kwargs
        return JobResult(ok=True,message="fixture",stats={"ok_count":32,"total_count":32})
    monkeypatch.setattr(pipeline,"run_nikke_batch_download",download)
    monkeypatch.setattr(pipeline,"run_nikke_upload",upload)
    target=MoonCommitTarget("moon-guild","same-job",lambda *_:({"spreadsheetId":MOON_BOOK},"f"*64),
       lambda *_:{"preimage_sha256":"a"*64,"postimage_sha256":"b"*64,"request_sha256":"c"*64},
       private_create_once(tmp_path))
    result=pipeline.run_nikke_pipeline(scope="all",moon_commit_target=target)
    assert result.ok and wanted==["moon-acct","other-acct"]
    assert "_moon_shadow_rows" not in result.outputs and len(list(tmp_path.glob("moon-commit-*.json")))==1

def test_private_replacement_partial_download_never_writes(monkeypatch,tmp_path):
    from lib.jobs import nikke_pipeline as pipeline
    from lib.jobs.common import JobResult
    rows,job=source()
    monkeypatch.delenv(pipeline.PROFILE_ENV,raising=False)
    monkeypatch.setattr(pipeline,"_resolve_accounts",lambda *_:["moon-acct"])
    monkeypatch.setattr(pipeline,"load_healthcheck_snapshot",object)
    monkeypatch.setattr(pipeline,"resolve_character_sheet_target",lambda _: (MOON_BOOK,"Moon"))
    monkeypatch.setattr(pipeline,"run_nikke_batch_download",lambda **_:JobResult(
        ok=False,message="fixture",stats={"ok_count":31,"total_count":32},outputs={
            "guild_id":"moon-guild","files":["native"],"expected_members":job.outputs["expected_members"],
            "_moon_shadow_rows":rows[:-1],"is_upload_ready":True}))
    monkeypatch.setattr(pipeline,"run_nikke_upload",lambda **_:(_ for _ in ()).throw(
        AssertionError("partial private replacement must never write")))
    target=MoonCommitTarget("moon-guild","same-job",lambda *_:({"spreadsheetId":MOON_BOOK},"f"*64),
       lambda *_:None,private_create_once(tmp_path),require_before_write=True)
    result=pipeline.run_nikke_pipeline(scope="single",account="moon-acct",moon_commit_target=target)
    assert not result.ok and not list(tmp_path.iterdir())

def test_strict_combined_scope_keeps_other_alliance_when_moon_lacks_receipt(monkeypatch,tmp_path):
    from lib.jobs import nikke_pipeline as pipeline
    from lib.jobs.common import JobResult
    rows,job=source()
    monkeypatch.delenv(pipeline.PROFILE_ENV,raising=False)
    monkeypatch.setattr(pipeline,"_resolve_accounts",lambda *_:["moon-acct","star-acct"])
    monkeypatch.setattr(pipeline,"load_healthcheck_snapshot",object)
    monkeypatch.setattr(pipeline,"resolve_character_sheet_target",lambda g:(MOON_BOOK,"Moon") if
                        g=="moon-guild" else ("other-book","Other"))
    def download(account,**_):
        if account=="moon-acct":
            return JobResult(ok=False,message="partial",stats={"ok_count":31,"total_count":32},outputs={
                "guild_id":"moon-guild","files":["native"],"expected_members":job.outputs["expected_members"],
                "_moon_shadow_rows":rows[:-1],"is_upload_ready":True})
        return JobResult(ok=True,message="legacy",stats={"ok_count":30,"total_count":32},outputs={
            "guild_id":"star-guild","files":["normal"],"expected_members":[]})
    calls=[]
    def upload(**kwargs):
        assert kwargs["account"]=="star-acct" and "moon_commit_observer" not in kwargs
        calls.append(kwargs["account"])
        return JobResult(ok=True,message="legacy",stats={"ok_count":30,"total_count":32})
    monkeypatch.setattr(pipeline,"run_nikke_batch_download",download)
    monkeypatch.setattr(pipeline,"run_nikke_upload",upload)
    target=MoonCommitTarget("moon-guild","same-job",lambda *_:({"spreadsheetId":MOON_BOOK},"f"*64),
                            lambda *_:None,private_create_once(tmp_path),require_before_write=True)
    outcome=pipeline.run_nikke_pipeline(scope="all",moon_commit_target=target)
    assert not outcome.ok and calls==["star-acct"] and not list(tmp_path.iterdir())
