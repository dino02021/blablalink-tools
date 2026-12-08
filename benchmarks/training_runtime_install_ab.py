from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import statistics

def run(args, **opts):
    subprocess.run(args, check=True, **opts)

full = Path("requirements.txt").read_bytes().replace(b"playwright==1.41.2", b"playwright==1.65.3")
lean = Path(".github/runtime/nikke_actions_requirements.txt").read_bytes()
pin_sets = {"full":full,"lean":lean}
base = Path(os.environ["RUNNER_TEMP"])
with tempfile.TemporaryDirectory(dir=base) as temp:
    d=Path(temp)
    wheelhouse=d/"wheels"; wheelhouse.mkdir()
    for mode, pins in pin_sets.items():
        (d/f"{mode}.txt").write_bytes(pins)
    pip=[sys.executable,"-m","pip","--disable-pip-version-check"]
    run(pip+["download","--quiet","--only-binary=:all:","-d",str(wheelhouse),"-r",str(d/"full.txt")])
    results={mode:[] for mode in pin_sets}
    for i,mode in enumerate(("full","lean","lean","full","full","lean")):
        target=d/str(i)
        start=time.perf_counter()
        run(pip+["install","--quiet","--no-index","--find-links",str(wheelhouse),"--target",str(target),"-r",str(d/f"{mode}.txt")])
        sec=time.perf_counter()-start
        results[mode].append(sec)
        mb=sum(f.stat().st_size for f in target.rglob("*") if f.is_file())/1e6
        env={**os.environ, "PYTHONPATH":str(target), "PYTHONNOUSERSITE":"1"}
        run([sys.executable,"-m","lib.cli.run_job","nikke-pipeline","--help"],env=env,stdout=subprocess.DEVNULL)
        run([sys.executable,"benchmarks/training_runtime_smoke.py"],env=env)
        print(f"{mode} cached_wheel_install_seconds={sec:.3f} python_data_mb={mb:.2f}",flush=True)
    for mode,samples in results.items():
        print(f"{mode} median_cached_wheel_install_seconds={statistics.median(samples):.3f}",flush=True)