"""Re-score sealed observations without starting an app, model or database."""
import argparse
import json
from pathlib import Path

from .adapters import Observation, http
from .adapters.evidence import terminal, verify
from .contracts import MODES
from .dataset import load
from .runner import digest, encode, judge, provenance, summarize


def require(condition, label):
    if not condition:
        raise ValueError(label)


def records(path, plan):
    indexed = {}
    for line in path.read_text(encoding='utf8').splitlines():
        row = json.loads(line)
        key = (row.pop('case_id',None), row.pop('mode',None))
        require(key in plan and key not in indexed, 'unknown or duplicate combination')
        indexed[key] = row
    require(indexed.keys() == plan.keys(), 'missing combination')
    return indexed


def check_http(obs):
    facts = obs.facts
    require(obs.engine == 'native_async' and obs.session['session_id'] == facts.session_id
            and len(obs.requests) == len(facts.frames), 'HTTP identity')
    version = obs.session['version']
    for frame, req in zip(facts.frames,obs.requests):
        e = frame.event
        if e.external:
            require(req is None,'external request')
            continue
        if e.retry_of:
            require(req == obs.requests[e.retry_of-1], 'retry changed')
        else:
            message = e.kind == 'message'
            fields = dict(text=e.text) if message else dict(preview_id=frame.preview_id)
            require(req == dict(route='messages' if message else e.kind, key=frame.key,
                                payload=dict(expected_version=version, **fields)), 'request mismatch')
            version = frame.body.get('version',version)


def check_evidence(key, facts):
    previous, offset = facts.initial, 0
    for index, frame in enumerate(facts.frames, 1):
        try:
            decision = None
            if facts.mode == 'http_agent':
                if frame.event.kind == 'message':
                    decision = http.decision(frame, previous)
                else:
                    prior = previous['chat_turns']
                    require(frame.db['chat_turns'][:len(prior)] == prior, 'rewritten chat history')
            elif not frame.event.external and (frame.body or facts.status == 'completed'):
                events = frame.body['events']
                end = offset + len(events)
                require(frame.body['event_range'] == [offset, end], 'CLI event range mismatch')
                offset = end
                decision = terminal(events)
            verify(frame, decision)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f'tool evidence {key} frame {index}: {exc}') from exc
        previous = frame.db


def replay(path, cases=None):
    path = Path(path)
    meta = json.loads((path/'metadata.json').read_bytes())
    plan = {(c.id,m):c for c in (load() if cases is None else cases) for m in MODES}
    for field,value in provenance().items():
        require(meta.get(field)==value,field+' mismatch')
    require(meta['planned']==len(plan) and meta['modes']==list(MODES)
            and meta['execution_mode']=='native_async' and meta['model']=='offline_rules_v1',
            'plan mismatch')
    observations = records(path/'observations.jsonl',plan)
    results = records(path/'verdicts.jsonl',plan)
    rows = []
    for key,c in plan.items():
        obs = Observation.model_validate(observations[key])
        if obs.facts and key[1]=='http_agent':
            check_http(obs)
        if obs.facts:
            check_evidence(key,obs.facts)
        verdict = judge(c,key[1],obs)
        require(encode(results[key])==encode({'verdict':verdict.model_dump()}),f'verdict mismatch {key}')
        rows.append((c,key[1],obs,verdict))
    summary = summarize(rows)
    require(meta['executed']==summary['all']['executed'], 'execution count')
    require(encode(summary)==encode(json.loads((path/'summary.json').read_bytes())), 'summary mismatch')
    for name in ('observations.jsonl','verdicts.jsonl','summary.json'):
        require(digest(path/name)==meta['artifacts'][name],name+' checksum mismatch')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory',type=Path)
    print(replay(parser.parse_args().directory)['all'])
