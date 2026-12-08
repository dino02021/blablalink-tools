from pathlib import Path
import os, subprocess, sys, tempfile, time, statistics
def exec_(args,env=None):
 p=subprocess.run(args,env=env,capture_output=True)
 if p.returncode: raise RuntimeError(p.stderr.decode(errors='replace')[-2500:])
with tempfile.TemporaryDirectory(prefix='sync-startup-') as folder:
 d=Path(folder); wh=d/'wh'; wh.mkdir()
 pins=[l.strip() for l in Path('requirements.txt').read_text('utf-8').splitlines() if l.strip() and not l.startswith('#')]
 lean=[l for l in pins if l.partition('==')[0] in {'playwright','gspread','google-auth'}]
 exec_([sys.executable,'-m','pip','download','--only-binary=:all:','-d',str(wh),*pins])
 times={'full':[],'lean':[]}
 for i,mode in enumerate(('full','lean','lean','full','full','lean')):
  dest=d/str(i)
  t=time.perf_counter()
  exec_([sys.executable,'-m','pip','install','--no-index','--find-links',str(wh),'--target',str(dest),*(pins if mode=='full' else lean)])
  elapsed=time.perf_counter()-t
  times[mode].append(elapsed)
  env=os.environ.copy(); env['PYTHONPATH']=str(dest); env['PYTHONNOUSERSITE']='1'
  exec_([sys.executable,'-S','-m','lib.cli.run_job','sync-upload','--help'],env=env)
  exec_([sys.executable,'-S','-c','import asyncio,gspread,google.auth; from playwright.async_api import async_playwright\nasync def check():\n async with async_playwright() as p:\n  req=await p.request.new_context(storage_state={"cookies":[],"origins":[]}); await req.dispose()\nasyncio.run(check())'],env=env)
  print(mode,round(elapsed,3),flush=True)
 for k,v in times.items(): print(k,'median',round(statistics.median(v),3))

