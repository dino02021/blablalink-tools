import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = ["npx","--yes","wrangler@4.82.2"]
SAFE_URL = r"https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev"
WORKER = Path(__file__).with_name("edge_probe.mjs").read_bytes()
import tomllib
SCHEDULER_CONFIG = Path(__file__).resolve().parents[1] / "cloudflare-scheduler" / "wrangler.toml"
AUTHORIZED_ACCOUNT = tomllib.loads(SCHEDULER_CONFIG.read_text(encoding="utf-8-sig"))["account_id"]
assert re.fullmatch(r"[a-f0-9]{32}", AUTHORIZED_ACCOUNT)
token = secrets.token_hex(32)
runid = os.environ["GITHUB_RUN_ID"]
attempt = os.environ["GITHUB_RUN_ATTEMPT"]
assert runid.isdigit() and attempt.isdigit()
variants = [("west","aws:us-west-2"),("hk","aws:ap-east-1")]
def run(args, directory):
    return subprocess.run(BASE+args,cwd=directory,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=110)

def request_once(public_url, headers=None):
    try:
        return urllib.request.urlopen(urllib.request.Request(public_url,headers=headers or {}),timeout=40)
    except urllib.error.HTTPError as e:
        return e

def direct():
    samples=[]
    for _ in range(5):
        start=time.perf_counter()
        with request_once("https://api.blablalink.com/") as r:
            samples.append({"status":r.status,"ms":round((time.perf_counter()-start)*1000,1)})
        if samples[-1]["status"]==429 or samples[-1]["status"]>=500: break
        time.sleep(.3)
    return samples

with tempfile.TemporaryDirectory(prefix="blabla-anonymous-geo-") as storage:
    result={"github_direct":direct()}
    created=[]
    try:
      for label,region in variants:
        name=f"blab-latency-{label}-{runid}-{attempt}"
        folder=Path(storage)/label
        folder.mkdir()
        (folder/"edge_probe.mjs").write_bytes(WORKER)
        (folder/"wrangler.json").write_text(json.dumps({
          "name":name,"account_id":AUTHORIZED_ACCOUNT,"main":"edge_probe.mjs","compatibility_date":"2026-12-01",
          "workers_dev":True,"preview_urls":False,"placement":{"region":region},
          "observability":{"enabled":False},
          "vars":{"PROBE_DIGEST":hashlib.sha256(token.encode()).hexdigest(),"EXPIRES_MS":str(int((time.time()+8*60)*1000))},
        }))
        created.append((label,name,folder))
        deployed=run(["deploy"],folder)
        url=next((u for u in re.findall(SAFE_URL,deployed.stdout) if u.split(".")[0]=="https://"+name),None)
        if deployed.returncode or not url:
            safe=[]
            for line in deployed.stdout.splitlines():
                if "ERROR" in line or "code:" in line:
                    safe.append(re.sub(r"[\w.-]{28,}","[redacted]",line))
            result[label]={"deploy_failed":True,"diagnostic":safe[:5]}
            continue
        with request_once(url+"/check",{"x-probe-token":token,"Cache-Control":"no-cache"}) as response:
            placement=response.headers.get("cf-placement")
            if response.status != 200:
                result[label]={"probe_http":response.status,"placement":placement}
            else:
                result[label]={"region_hint":region,"placement":placement,**json.loads(response.read())}
    finally:
      result["cleanup"]={}
      for label,name,folder in reversed(created):
        try:
            deleted=run(["delete","--name",name,"--force"],folder)
            result["cleanup"][label]=deleted.returncode==0
        except (OSError,subprocess.TimeoutExpired):
            result["cleanup"][label]=False
      print("edge_probe_results="+json.dumps(result,separators=(",",":")),flush=True)

