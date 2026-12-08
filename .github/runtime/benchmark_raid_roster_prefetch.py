import contextlib, io, os, time, tempfile, importlib, statistics, hashlib, json
from pathlib import Path
from copy import deepcopy
from lib import api
from lib.jobs import union_raid_pipeline as pipeline
from lib.jobs import union_raid_upload as uploader
from lib.gui.dialogs import union_raid_upload as dialog
expected={"3097":93,"5010":96}
def digest(x):
 return hashlib.sha256(json.dumps(x,sort_keys=True,ensure_ascii=True).encode()).hexdigest()
def guarded_target(data_path=None,sheet_id=None):
 gid,_=uploader._load_union_payload(Path(data_path))
 assert gid in expected and not sheet_id
 return gid, "isolated-"+gid, "fixture"
uploader.resolve_union_sheet_target=guarded_target
pipeline.resolve_character_sheet_target=lambda gid: ("isolated-"+gid, "fixture")
def forbidden(*args,**kwargs):
 raise RuntimeError("no Sheets or Web App calls allowed")
pipeline.run_raid_plan_web_app=forbidden
pipeline.reuse_gspread_client_for_operation=contextlib.nullcontext
os.environ["BLABLALINK_RAID_PARALLEL_DOWNLOADS"]="1"
runs={False:[],True:[]}
reference=None
with tempfile.TemporaryDirectory(prefix="raid-roster-compare-") as tmp:
 for index, enabled in enumerate((False,True,True,False,False,True)):
  if enabled: os.environ["BLABLALINK_RAID_PREFETCH_ROSTER"]="1"
  else: os.environ.pop("BLABLALINK_RAID_PREFETCH_ROSTER",None)
  job_dir=Path(tmp)/str(index)
  job_dir.mkdir()
  api.UNION_RAID_TEMP_FILE=job_dir/"blablalink_union_raid.json"
  records={}
  reused = []
  def actual_upload(*args, **kwargs):
   if kwargs.get("prefetched_roster") is not None:
    reused.append(1)
   return uploader.run_union_raid_upload(*args, **kwargs)
  pipeline.run_union_raid_upload=actual_upload
  def only_mock_commit(sheet_id, month, items, guild_members, raid_plan_receipt=None):
   gid=sheet_id.split("-")[-1]
   assert gid in expected and len(guild_members)==32 and month=="2026/12" and gid not in records
   seq=sum(1 for member in items for entry in member["data"] if entry["damage"])
   assert seq==expected[gid]
   records[gid]=(digest(items),digest(guild_members))
   time.sleep(2.5)
   raid_plan_receipt.update(sheet_id=sheet_id,month=month,result="ok: wrote 32 raid plan rows")
   return True,True,"mock ok"
  dialog._upload_to_sheets=only_mock_commit
  start=time.perf_counter()
  with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
   result=pipeline.run_union_raid_pipeline(mode="full",scope="all",month="2026/12")
  elapsed=time.perf_counter()-start
  if not result.ok or set(records)!=set(expected):
   print(f"scope failure; accepted={result.stats.get('ok_count')}, mocked={len(records)}",flush=True)
   raise RuntimeError("synthetic replay failed")
  assert len(reused)==int(enabled), "prefetch did not run as expected"
  if reference is None: reference=records.copy()
  assert reference==records
  runs[enabled].append(elapsed)
  print(f"prefetch={enabled} secs={elapsed:.3f} exact=2/2; simulated writes only",flush=True)
  time.sleep(.5)
print(f"median baseline={statistics.median(runs[False]):.3f}s prefetch={statistics.median(runs[True]):.3f}s")
