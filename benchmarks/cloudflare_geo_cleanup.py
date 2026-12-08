import json,os,re,tomllib,urllib.request,urllib.error
from pathlib import Path
cfg=tomllib.loads((Path(__file__).resolve().parents[1]/"cloudflare-scheduler"/"wrangler.toml").read_text(encoding="utf-8-sig"))
aid=cfg["account_id"]
assert re.fullmatch("[a-f0-9]{32}",aid)
token=os.environ["CLOUDFLARE_API_TOKEN"]
assert token
ids=("48081955719","48082314203")
good=True
for run in ids:
 for region in ("hk","west"):
  name=f"blab-latency-{region}-{run}-1"
  u=f"https://api.cloudflare.com/client/v4/accounts/{aid}/workers/scripts/{name}"
  req=urllib.request.Request(u,method="DELETE",headers={"Authorization":"Bearer "+token})
  try:
   with urllib.request.urlopen(req,timeout=15) as resp:
    print("cleanup",name,resp.status,"removed")
  except urllib.error.HTTPError as e:
   try: codes=[x.get("code") for x in json.loads(e.read()).get("errors",[])]
   except (ValueError,TypeError): codes=[]
   print("cleanup",name,e.status,codes)
   good=good and e.status==404
if not good: raise SystemExit(1)

