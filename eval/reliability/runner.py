import argparse
import asyncio
import hashlib
import json
import os
import platform
import random
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import anyio
from return_agent import store
from .report import finish
from .scenarios import race

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = Path(__file__).parent / "results"


def environment():
    cpu = platform.processor() or platform.machine()
    if platform.system() == "Darwin":
        probe = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], text=True,
                               capture_output=True, timeout=5)
        cpu = probe.stdout.strip() or os.getenv("RELIABILITY_CPU", cpu)
    elif Path("/proc/cpuinfo").exists():
        cpu = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                    if l.startswith("model name")), cpu)
    with tempfile.TemporaryDirectory() as tmp, closing(store.connect(Path(tmp)/"probe.db")) as db:
        return dict(cpu=cpu, os=platform.platform(), python=platform.python_version(),
                    sqlite=sqlite3.sqlite_version, journal=db.execute("PRAGMA journal_mode").fetchone()[0],
                    busy_timeout_ms=db.execute("PRAGMA busy_timeout").fetchone()[0],
                    workers=anyio.to_thread.current_default_thread_limiter().total_tokens,
                    packages={p: version(p) for p in ("fastapi", "httpx", "anyio", "starlette", "pydantic")},
                    transport="httpx ASGITransport", real_llm=False)


def provenance():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
    files = [p for d in ("eval/reliability", "return_agent") for p in (ROOT/d).iterdir()
             if p.suffix in (".py", ".sql")]
    # A source copy may sit inside an unrelated checkout. Never borrow its HEAD.
    commit = dirty = None
    if (ROOT / ".git").exists():
        commit = git("rev-parse", "HEAD")
        dirty = bool(git("status", "--porcelain"))
    return dict(commit=commit, dirty=dirty,
                sha256={p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in sorted(files)})


async def execute(folder, meta):
    meta["environment"] = environment()
    process_mode = meta["mode"] == "process"
    meta["environment"].update(apps=3 if process_mode else 2,
                               processes="spawn" if process_mode else "single")
    (folder/"metadata.json").write_text(json.dumps(meta, indent=2))
    rng = random.Random(meta["seed"])
    with (folder/"rounds.jsonl").open("x") as rounds, (folder/"requests.jsonl").open("x") as requests:
        for plan in meta["plan"]:
            row = plan.copy()
            calls = []
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp)/"case.db"
                    if meta["mode"] in ("fault", "process"):
                        from .recovery import experiment
                        calls = await asyncio.wait_for(experiment(path, row), 120)
                    else:
                        calls = await asyncio.wait_for(race(path, row["case"], row["n"], rng, row), 120)
            except Exception as exc:
                row["error"] = type(exc).__name__
            if "after" in row:
                old, db = row["before"], row["after"]
                delta = {t: len(db[t])-len(old[t]) for t in
                         ("requests", "confirmations", "turns", "operations")}
                delta["reserved"] = {k: v[0]-old["lines"][k][0] for k, v in db["lines"].items()
                                     if k in old["lines"] and v != old["lines"][k]}
                delta["versions"] = {s["session_id"]: s["version"]-1 for s in db["sessions"]}
                row["delta"] = delta
            for c in calls:
                requests.write(json.dumps(dict(c, id=row["id"]))+"\n")
            requests.flush()
            rounds.write(json.dumps(row)+"\n")
            rounds.flush()
            if row["id"] % 50 == 0 or row.get("error"):
                print(row["id"], row["case"], row.get("error", ""), flush=True)


def run(mode, cases, sizes, repeat, seed, output=OUTPUT):
    folder = output / (mode+"-"+uuid4().hex[:12])
    folder.mkdir(parents=True)
    plan = []
    for case in cases:
        for n in sizes:
            for i in range(repeat):
                plan.append(dict(id=len(plan)+1, case=case, n=n, iteration=i+1))
    meta = dict(run_id=folder.name, mode=mode, seed=seed, sizes=sizes, repeat=repeat,
                plan=plan, **provenance())
    print(folder.name, flush=True)
    asyncio.run(execute(folder, meta))
    finish(folder)
    return folder


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["quick", "full", "fault", "process"])
    parser.add_argument("--case")
    parser.add_argument("--sizes", nargs="+", type=int)
    parser.add_argument("--repeat", type=int)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    sizes, repeat = ([2, 5, 10, 20, 50], 20) if args.mode == "full" else ([2, 5, 10], 3)
    cases = list("ABCDE")
    if args.mode in ("fault", "process"):
        from .recovery import FAULTS, PROCESSES
        cases = list(FAULTS if args.mode == "fault" else PROCESSES)
        sizes, repeat = [1], 1
        if args.sizes:
            parser.error("recovery runs one operation at a time")
    if args.case:
        if args.case not in cases:
            parser.error("unknown case")
        cases = [args.case]
    if args.repeat is not None:
        repeat = args.repeat
    if repeat < 1 or any(n < 2 for n in args.sizes or []):
        parser.error("invalid scale")
    folder = run(args.mode, cases, args.sizes or sizes, repeat, args.seed)
    return int(bool(json.loads((folder/"summary.json").read_text())["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
