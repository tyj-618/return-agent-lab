"""Claims are data. Only the separately pinned signer's SSHSIG is authority."""
import json
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from paired.core import digest, require, HISTORY
from paired_live.plan import make, PRICE

PROJECT = 'return-agent-lab'
BASE = '988817ad2e7c788996a26140b2f522df89982906'
TREE = '1bad61b7b921e5c06810b3225bfa082bac90f4d7'
ZONE = ZoneInfo('Asia/Shanghai')
SNAPSHOT = dict(PRICE, fetched='2026-12-24T15:46:44Z', sources={
    'https://api-docs.deepseek.com/zh-cn/quick_start/pricing/':
        'c6d16c2e547d00dd07afa29ec566e606829c0b89e0667f587529324d36bb9b7b',
    'https://api-docs.deepseek.com/api/create-chat-completion/':
        '95a350259f6e6375c63d2214304f2ebe0643abefc4ef9ee4c8a2575bc14b7070'},
    chat_fetched='2026-12-24T15:46:47Z')
del SNAPSHOT['snapshot_hash']


def instant(text):
    t = datetime.fromisoformat(text)
    require(t.tzinfo, 'timezone')
    return t.astimezone(ZONE)


def candidate(scope='pilot'):
    require(scope in ('pilot', 'formal'), 'scope')
    p = make(scope)
    require(p['model']['sdk']=='1.109.1' and p['model']['httpx']=='0.28.1', 'SDK identity')
    source = {f.name:digest(f.read_bytes()) for f in Path(__file__).parent.glob('*.py')}
    p.update(schema='provider.1', project=PROJECT, campaign='B1-'+scope, base=BASE, tree=TREE,
             provider_source=source, price=SNAPSHOT, price_hash=digest(SNAPSHOT),
             overhead_bytes=128, output_directory='B1-'+scope)
    del p['plan_hash']
    return dict(p, plan_hash=digest(p))


def claims(plan, ledger, start, nonce, begin, end, *, mode='simulation', deployment=None):
    require(re.fullmatch('[0-9a-f]{32}', nonce) and instant(begin)<instant(end), 'grant fields')
    execution = dict(commit=BASE,tree=TREE)
    if deployment is not None:
        require(mode=="production", "deployment domain")
        execution = deployment
    elif mode=='production':
        from .provider import _DEPLOYMENTS
        deployment, = _DEPLOYMENTS
        execution = dict(commit=deployment.commit,tree=deployment.tree)
    return dict(project=PROJECT, campaign=plan['campaign'], scope=plan['scope'], mode=mode,
                execution=execution,
                base=BASE, tree=TREE, plan=plan['plan_hash'], source=digest(plan['provider_source']),
                business=digest(plan['versions']), cases=digest(plan['datasets']),
                model=plan['config_hash'], price=plan['price_hash'], budget=plan['budget'],
                jobs=digest(plan['jobs']), ledger=ledger, start=start, history=HISTORY,
                nonce=nonce, begin=begin, end=end)


def payload(claim):
    return json.dumps(claim, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def verify(grant, public, plan, ledger, start, mode, *, deployment=None):
    require(set(grant)=={'claims','signature'} and
            re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/=]+', public), 'trust')
    c = grant['claims']
    expected = claims(plan, ledger, start, c['nonce'], c['begin'], c['end'], mode=mode, deployment=deployment)
    require(payload(c)==payload(expected), 'approval binding')
    with tempfile.TemporaryDirectory() as tmp:
        trusted, sig = Path(tmp)/'allowed', Path(tmp)/'message.sig'
        trusted.write_text('controller '+public+'\n')
        sig.write_text(grant['signature'])
        r = subprocess.run(['/usr/bin/ssh-keygen','-Y','verify','-f',str(trusted),
                            '-I','controller','-n','paired-provider-v1','-s',str(sig)],
                           input=payload(c), capture_output=True, env={}, timeout=5)
        require(r.returncode==0, 'approval signature')
    return c
