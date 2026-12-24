"""A dated tariff may refresh provenance, never the frozen commercial terms."""
import re
from datetime import timedelta
from pathlib import Path

from paired.core import HISTORY, digest, require
from paired_provider.authorization import PROJECT, SNAPSHOT, candidate, instant
from .timing import PilotProject

BASE = '60442914a6139db847448e13e4df0cbca3e059bd'
TREE = '39d0c96b735ab704965644b18c46c295ede5bb84'
ROOT = Path(__file__).resolve().parents[1]
DOCS = ('https://api-docs.deepseek.com/zh-cn/quick_start/pricing/',
        'https://api-docs.deepseek.com/zh-cn/api/create-chat-completion/')


def snapshot(fetched, chat_fetched, hashes):
    day = instant(fetched).date()
    require(instant(chat_fetched).date() == day and set(hashes) == set(DOCS)
            and all(re.fullmatch('[0-9a-f]{64}', h) for h in hashes.values()), 'documentation')
    return dict(SNAPSHOT, fetched=fetched, chat_fetched=chat_fetched, sources=hashes,
                effective=day.isoformat(), expires=(day + timedelta(days=1)).isoformat())


def source():
    files = {}
    for folder in ('paired_deployment', 'paired_provider', 'paired_live', 'paired'):
        for path in (ROOT / folder).iterdir():
            if path.suffix in ('.py', '.json'):
                require(not path.is_symlink(), 'source link')
                files[path.relative_to(ROOT).as_posix()] = digest(path.read_bytes())
    return digest(files)


def plan(price):
    expected = snapshot(price['fetched'], price['chat_fetched'], price['sources'])
    require(digest(price) == digest(expected), 'unsupported tariff')
    p = candidate('pilot')
    require(p.pop('plan_hash') == '438c6244f3c344c4395fa63bc9f8cf999174a95e126a1b241ada79a2d303d5c5',
            'B1 pilot drift')
    p.update(schema='admission.1', campaign='B2-pilot', base=BASE, tree=TREE,
             output_directory='B2-pilot', source_digest=source(),
             price=expected, price_hash=digest(expected),
             effective=expected['effective'], expires=expected['expires'])
    return dict(p, plan_hash=digest(p))


def binding(p, commit, tree, ledger, public, history_seal, test_only):
    """The signed execution field binds this enrollment as well as the build."""
    require(type(test_only) is bool and all(re.fullmatch('[0-9a-f]{40}', h)
                                           for h in (commit, tree)), 'execution')
    require(re.fullmatch('[0-9a-f]{32}', ledger) and
            re.fullmatch('[0-9a-f]{64}', history_seal), 'registration')
    execution = dict(commit=commit, tree=tree, source=p['source_digest'],
                     history_seal=history_seal, test_only=test_only)
    identity = dict(project=PROJECT, ledger=ledger, public=public, mode='production',
                    execution=execution, history=dict(HISTORY), test_only=test_only)
    return dict(identity=identity, start=digest(identity), plan=p['plan_hash'],
                price=p['price_hash'], legacy_disabled=True)


def check(pin, p, test_only):
    require(isinstance(pin, dict) and isinstance(pin.get('identity'), dict)
            and pin['identity'].get('public') and pin.get('start'), 'missing independent pin')
    identity = pin['identity']
    e = identity['execution']
    expected = binding(p, e['commit'], e['tree'], identity['ledger'], identity['public'],
                       e['history_seal'], test_only)
    require(digest(pin) == digest(expected), 'controller binding')
    return e


def resolver(p, execution):
    def resolve(scope):
        require(scope == 'pilot', 'pilot only')
        return p, execution
    return resolve


def replay(raw, trust, trusted_digest, *, drill=False):
    """Independent controller export; supply its digest out of band, never from raw."""
    require(digest(trust) == trusted_digest and set(trust) == {'pin','price','checkpoint'},
            'untrusted export')
    pin = trust['pin']
    p = plan(trust['price'])
    execution = check(pin, p, drill)
    require(set(raw) == {'identity','events'} and digest(raw['identity']) == pin['start']
            and raw['events'] and raw['events'][0][0] == 'open', 'origin')
    state = PilotProject(raw['identity'], archive=resolver(p, execution))
    for event in raw['events']:
        state.advance(event)
    require(state.head == trust['checkpoint'] and not state.pending, 'checkpoint or unsettled')
    return dict(state.summary(), read_only=True, test_only=drill)
