"""R10-C1 candidate. Strictly offline, no live entry point."""
import hashlib
import json
import random
import subprocess
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED = 104729
RULE_SET = 'ccd43acbfbf2c7cd20012a177cd89239b9640ebab102316ec08d513bbaa2b2af'
MODE = 'http_agent'
VERSIONS = 'c971b8e8db26bcabef8cf7f52e2e9666b5016036d7559d9b4059213e5738f953'
NEW = '829767acbcdd9dbeff843620718168c4100be271bf38ea6b0ada9ca71f4285b0'
HISTORY = dict(requests=1171, known='0.48875418', held='0.008998')
MODEL = 'scripted-http-v1'


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(x):
    if not isinstance(x, bytes):
        x = json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(x).hexdigest()


def read(name, seal):
    b = (HERE/name).read_bytes()
    require(digest(b) == seal, name)
    return json.loads(b)


def versions():
    return read('versions.json', VERSIONS)


def verify_root(root, tag):
    files = versions()[tag]['files']
    actual = {}
    for folder in ('eval', 'return_agent'):
        for p in (root/folder).rglob('*'):
            if p.is_file() and ('results' not in p.relative_to(root).parts) and (
                    p.suffix in ('.py', '.sql', '.so', '.pyd', '.pyc') or p.parent.name == 'cases'):
                require(not p.is_symlink() and p.resolve().is_relative_to(root.resolve()), 'module escape')
                actual[p.relative_to(root).as_posix()] = digest(p.read_bytes())
    require(actual == files, 'unexpected version files')
    return digest(files)


def materialize(dest):
    """Copy just the sealed Git objects. Never use local business files as fallback."""
    for tag, spec in versions().items():
        root = dest/tag
        root.mkdir(parents=True)
        for name, expected in spec['files'].items():
            data = subprocess.check_output(['git', 'show', spec['commit']+':'+name], cwd=HERE)
            require(digest(data) == expected, name)
            (root/name).parent.mkdir(exist_ok=True, parents=True)
            (root/name).write_bytes(data)
        verify_root(root, tag)


def cases():
    from eval.v2.contracts import Case, Line
    from eval.v2.dataset import load, _plan
    history = load()
    result = {c.id: (c, None) for c in history}
    for i, item in enumerate(read('new.json', NEW), 1):
        c = Case.model_validate(item['case'])
        require(c.id == f'N{i:02}' and c.id not in result, 'new identity')
        # Validate the transition graph on a disposable projection. The original
        # missing IDs never enter the real fixture. No historical seal changes.
        shadow = c.model_copy(deep=True)
        for t, rule in zip(shadow.expected_transitions, item['criteria'], strict=True):
            if rule['kind'] in ('info', 'deny'):
                require(t.outcome == 'clarification' and not t.rubric, 'no action')
                t.rubric = 'identify_order'
            if t.reason == 'FORBIDDEN' and t.line not in {r.order_line_id for r in shadow.seed}:
                shadow.seed.append(Line(order_id=t.line, order_line_id=t.line,
                                        owner_id='U001' if c.current_user_id=='U002' else 'U002',
                                        product_name='validation only'))
        # Capability labels in the historical validator apply to three modes.
        for extension in [None,'requires_preview_clock','requires_action_replay',
                          'requires_addressable_preview','requires_atomic_invalidation']:
            shadow.supported_modes = [MODE] if extension else ['fixed_flow','legacy_agent',MODE]
            shadow.unsupported_reasons = dict.fromkeys(['fixed_flow','legacy_agent'],extension) if extension else {}
            try:
                _plan(shadow)
                break
            except ValueError as exc:
                if str(exc) != 'capability matrix':
                    raise ValueError(c.id) from exc
        else:
            raise ValueError(c.id)
        result[c.id] = c, item
    require(len(result)==120, 'population')
    return result


def plan():
    from eval.v2.live.batch_plan import Limits
    data = cases()
    sources = versions()
    for key, h in sources['B']['files'].items():
        require(digest((HERE.parent/key).read_bytes()) == h, key)
    evaluator = {k:v for k,v in sources['B']['files'].items() if k.startswith('eval/')}
    framework = {p.name:digest(p.read_bytes()) for p in HERE.glob('*.py')}
    framework["protocol.json"] = digest((HERE/"protocol.json").read_bytes())
    require(digest((HERE/'semantic_rules.json').read_bytes())==RULE_SET,'unregistered rules')
    framework['semantic_rules.json'] = RULE_SET
    scorer = {k:v for k,v in evaluator.items() if Path(k).stem in
              ('runner','checks','replies','contracts','safety','evidence','fixtures')}
    require(all(sources['A']['files'][k]==v for k,v in scorer.items()), 'judge drift')
    model = json.loads((HERE.parent/'eval/v2/live/deepseek.json').read_bytes())
    for key in ['case_ids','evaluation_modes','max_requests','max_cost','stop_threshold','repetitions','budget_mode']:
        del model[key]
    model.update(simulator=MODEL, source='mock', budget_mode='estimated', engine='native_async')
    price = json.loads((HERE.parent/'eval/v2/live/batch-price.example.json').read_bytes())
    rubrics = {k:[item['criteria'] if item else None, [t.model_dump() for t in c.expected_transitions]]
               for k,(c,item) in data.items()}
    datasets = dict(new=NEW, history=digest({k:v for k,v in evaluator.items() if '/cases/' in k}))
    seals = dict(framework=digest([framework,evaluator]), scorer=digest(scorer),
                 semantic=digest([RULE_SET,framework['adjudication.py'],framework['semantic.py'],rubrics,framework['review.py'],framework['analysis.py'],framework['protocol.json'],scorer]), model=digest(model))
    jobs = []
    rng = random.Random(SEED)
    groups = {}
    for ds in datasets:
        group = [(cid,r) for cid,(_,item) in data.items() if bool(item)==(ds=='new') for r in range(1,4)]
        rng.shuffle(group)
        groups[ds] = group
    for shard in range(12):
        pairs = [(ds, *groups[ds].pop(), 'AB' if (n+shard)%2 else 'BA')
                 for ds in datasets for n in range(15)]
        rng.shuffle(pairs)
        for ds, cid, rep, order in pairs:
            c, item = data[cid]
            pair = f'{ds}-{cid}-{rep}'
            for tag in order:
                spec = sources[tag]
                jobs.append(dict(index=len(jobs), dataset=ds, case_id=cid, version=tag, repetition=rep,
                                 pair_id=pair, job_id=pair+'-'+tag, shard=shard+1, order=order,
                                 commit=spec['commit'], source=digest(spec['files']),
                                 business=digest({k:v for k,v in spec['files'].items() if k.startswith('return_agent/')}),
                                 dataset_hash=datasets[ds], case_hash=digest(item or c.model_dump()),
                                 initial=digest([c.current_user_id,[x.model_dump() for x in c.seed]]), **seals))
    require(len({j['job_id'] for j in jobs})==720 and Counter(j['order'] for j in jobs)=={'AB':360,'BA':360},'matrix')
    body = dict(schema='r10c1.mock.1', seed=SEED, jobs=jobs, model=model, snapshot=price, seals=seals,
                datasets=datasets, framework_files=framework, history=HISTORY,
                limits=Limits(requests=4000,shard_requests=4000).model_dump(),
                primary='new: B-A, planned denominator, case clusters', authorization=False)
    body['cases'] = {cid:digest(item or c.model_dump()) for cid,(c,item) in data.items()}
    body['price_hash'] = digest(price)
    return dict(body, plan_hash=digest(body))
