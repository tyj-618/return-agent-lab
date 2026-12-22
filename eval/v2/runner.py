"""Offline matrix collection. The scorer gets access to the plan only after collection."""
import asyncio
import hashlib
import json
import platform
import sqlite3
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .adapters import Observation, execute
from .checks import score
from .contracts import MODES, Verdict
from .dataset import ROOT, load
from .fixtures import database
from .safety import SAFETY
from .telemetry import Recorder, VERSION
from .report import derive

PROJECT = ROOT.parents[2]
RESULTS = ROOT.parent / 'results'
STATES = ('passed','failed','review','timeout','system_error','incomplete','unsupported')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def provenance():
    sources = {}
    for root in ('eval','return_agent'):
        for path in sorted((PROJECT/root).rglob('*')):
            if path.suffix in ('.py','.sql') and 'results' not in path.relative_to(PROJECT).parts:
                sources[path.relative_to(PROJECT).as_posix()] = digest(path)
    return dict(dataset={p.name:digest(p) for p in sorted(ROOT.glob('*.json'))}, sources=sources)


def git_state():
    def git(*args):
        return subprocess.check_output(['git',*args], cwd=PROJECT, stderr=subprocess.DEVNULL,
                                       text=True).strip()
    try:
        if Path(git('rev-parse','--show-toplevel')).resolve() == PROJECT.resolve():
            return git('rev-parse','HEAD'), bool(git('status','--porcelain'))
    except (OSError, subprocess.CalledProcessError):
        pass
    return None, None


async def run_one(case, mode):
    if mode not in case.supported_modes:
        return Observation(reason=case.unsupported_reasons[mode])
    try:
        with database(case) as env:
            return await execute(mode, env, case.current_user_id, case.turns)
    except Exception as exc:
        # Setup, capture or teardown failure. Never invent a snapshot or expose exception text.
        return Observation(reason=type(exc).__name__)


def judge(case, mode, obs):
    supported = mode in case.supported_modes
    if not supported and obs != Observation(reason=case.unsupported_reasons[mode]):
        raise ValueError('unsupported combination has observations')
    if obs.facts is None:
        if not obs.reason:
            raise ValueError('missing reason')
        zeros = dict.fromkeys(SAFETY,0)
        return Verdict(status='system_error' if supported else 'unsupported', passed=False,
                       errors=[obs.reason] if supported else [], violations=[],
                       evidence_errors=['no observation'] if supported else [],
                       block_release=supported, violation_counts=zeros, opportunities=zeros)
    if obs.facts.mode != mode:
        raise ValueError('mode mismatch')
    return score(case, obs.facts)


def stats(rows):
    counts = Counter(v.status for c,m,o,v in rows)
    supported = sum(m in c.supported_modes for c,m,o,v in rows)
    return dict(planned=len(rows), supported=supported, executed=sum(o.facts is not None for c,m,o,v in rows),
                **{k:counts[k] for k in STATES},
                pass_rate=counts['passed']/supported if supported else None,
                reasons=dict(Counter(o.reason or (v.errors[0] if v.errors else v.status)
                                     for c,m,o,v in rows if not v.passed)))


def safety(rows):
    verdicts = [v for c,m,o,v in rows]
    return dict(**{key:dict(cases=sum(key in v.violations for v in verdicts),
                            frames=sum(v.violation_counts[key] for v in verdicts),
                            opportunities=sum(v.opportunities[key] for v in verdicts))
                   for key in SAFETY},
                evidence_errors=sum(len(v.evidence_errors) for v in verdicts),
                evidence_cases=sum(bool(v.evidence_errors) for v in verdicts),
                block_release=sum(v.block_release for v in verdicts))


def summarize(rows):
    summary = {'all':stats(rows), 'safety':safety(rows), 'modes':{}}
    for mode in MODES:
        group = [r for r in rows if r[1] == mode]

        def partition(attr):
            return {value:stats([r for r in group if getattr(r[0],attr) == value])
                    for value in sorted({getattr(r[0],attr) for r in group})}

        summary['modes'][mode] = dict(
            all=stats(group), safety=safety(group), split=partition('split'), family=partition('family'),
            common=stats([r for r in group if set(r[0].supported_modes)==set(MODES)]),
            extension=stats([r for r in group if set(r[0].supported_modes)!=set(MODES)]))
    return summary


def encode(data):
    return json.dumps(data,ensure_ascii=False,sort_keys=True,allow_nan=False)+'\n'


async def run(root=RESULTS, cases=None):
    cases = load() if cases is None else cases
    created = datetime.now(timezone.utc)
    path = Path(root)/(created.strftime('%Y%m%dT%H%M%SZ-')+uuid4().hex[:12])
    commit,dirty = git_state()
    hashes = provenance()
    path.mkdir(parents=True)
    started = time.monotonic()
    rows, streams = [], {}
    errors = 0
    with (
        (path/'telemetry.jsonl').open('x', encoding='utf8') as telemetry,
        (path/'observations.jsonl').open('x', encoding='utf8') as raw,
    ):
        for case in cases:
            for mode in MODES:
                rec = Recorder(path.name,case.id,mode)
                if mode in case.supported_modes:
                    with rec:
                        obs = await run_one(case, mode)
                else:
                    obs = await run_one(case, mode)
                streams[case.id,mode] = rec.events
                errors += len(rec.errors)
                telemetry.writelines(map(encode,rec.events))
                raw.write(encode(dict(case_id=case.id, mode=mode, **obs.model_dump(mode='json'))))
                rows.append((case,mode,obs))
    collection_ms = (time.monotonic()-started)*1000
    evaluated = [(c,m,o,judge(c,m,o)) for c,m,o in rows]
    with (path/'verdicts.jsonl').open('x',encoding='utf8') as out:
        for c,m,o,v in evaluated:
            out.write(encode(dict(case_id=c.id,mode=m,verdict=v.model_dump())))
    summary = summarize(evaluated)

    if provenance() != hashes:
        raise RuntimeError('sources changed during execution')
    metadata = dict(run_id=path.name, created_at=created.isoformat(), python=platform.python_version(),
                    sqlite=sqlite3.sqlite_version, modes=list(MODES), execution_mode='native_async',
                    model='offline_rules_v1', commit=commit, dirty=dirty, **hashes,
                    planned=len(rows), executed=summary['all']['executed'],
                    schema_version=VERSION, observation_errors=errors, collection_ms=collection_ms)
    records, report = derive(evaluated,streams,metadata,summary)
    (path/'case_metrics.jsonl').write_text(''.join(map(encode,records)),encoding='utf8')
    (path/'summary.json').write_text(encode(summary),encoding='utf8')
    (path/'report.md').write_text(report,encoding='utf8')
    metadata['artifacts'] = {p.name:digest(p) for p in sorted(path.iterdir())}
    (path/'metadata.json').write_text(encode(metadata),encoding='utf8')
    return path


if __name__ == '__main__':
    print(asyncio.run(run()))
