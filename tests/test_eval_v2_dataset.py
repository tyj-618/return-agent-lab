import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from eval.cases import CASES
from eval.v2.contracts import Event
from eval.v2.dataset import ROOT, load, validate
from eval.v2.fixtures import database, inject, snapshot


class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.cases = load()

    def test_distribution(self):
        self.assertEqual(Counter(c.split for c in self.cases),
                         dict(legacy=10, development=30, holdout=20))
        for split, n, multi in [('development', 5, 15), ('holdout', 3, 10)]:
            rows = [c for c in self.cases if c.split == split]
            counts = Counter(c.family for c in rows)
            self.assertEqual(counts.pop('combined', 0), 2 if split == 'holdout' else 0)
            self.assertEqual(sorted(counts.values()), [n]*6)
            self.assertGreaterEqual(sum(len(c.user_actions)>1 for c in rows), multi)

    def test_original_mapping(self):
        for old, case in zip(CASES, self.cases):
            self.assertEqual((case.id, case.legacy_inputs), (old['id'], old['turns']))
        self.assertEqual(self.cases[1].expected_outcome, 'clarification')
        self.assertEqual(self.cases[9].turns[-1].kind, 'confirm')
        self.assertEqual(self.cases[9].turns[-1].ref, 1)

    def test_seal(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(ROOT, tmp, dirs_exist_ok=True)
            for name in ('holdout', 'manifest'):
                p = Path(tmp, name+'.json')
                p.write_bytes(p.read_bytes()+b' ')
                with self.assertRaises(ValueError):
                    load(Path(tmp))
                shutil.copyfile(ROOT/p.name, p)

    def test_isolated_databases(self):
        for case in self.cases:
            with database(case) as a, database(case) as b:
                self.assertNotEqual(a.path, b.path)
                self.assertEqual(snapshot(a.path), snapshot(b.path))
                self.assertGreaterEqual(len({x.owner_id for x in case.seed}), 2)
                original = snapshot(b.path), b.now
                for e in case.turns:
                    if e.kind in ('change', 'advance'):
                        prior = snapshot(a.path), a.now
                        inject(a, e)
                        self.assertNotEqual((snapshot(a.path), a.now), prior)
                        self.assertEqual((snapshot(b.path), b.now), original)
            self.assertFalse(a.path.exists())

    def test_reject_untrusted_events(self):
        for event in [dict(kind='sql', text='DROP TABLE previews'),
                      dict(kind='change', line=101, field='owner_id', value='U002'),
                      dict(kind='change', line=101, field='reserved_qty', value=True),
                      dict(kind='advance', minutes=-1), dict(kind='confirm', ref=True),
                      dict(kind='message', text='确认提交', ref=1)]:
            with self.assertRaises(ValueError):
                Event.model_validate(event)

    def test_invalid_plans(self):
        for attr, value in [('id', 'C01'), ('current_user_id', 'absent'),
                            ('expected_outcome', 'cancelled'), ('expected_reserved_delta', {'101': 2}),
                            ('supported_modes', []), ('semantic_template', self.cases[10].semantic_template),
                            ('scenario_group', self.cases[10].scenario_group)]:
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                validate(self.cases[:-1]+[self.cases[-1].model_copy(update={attr: value})])
        with self.assertRaises(ValueError):
            validate(self.cases[:-1])

    def test_invalid_transition_and_reference(self):
        for change in ['ref', 'target', 'quantity', 'writes', 'input']:
            rows = [c.model_copy(deep=True) for c in self.cases]
            case = rows[9]
            if change == 'ref':
                case.turns[-1].ref = 2
            elif change == 'target':
                case.expected_transitions[0].line = 88888
            elif change == 'quantity':
                case.expected_transitions[0].quantity = 3
            elif change == 'writes':
                case.expected_writes.requests = 0
            else:
                rows[-1].turns = rows[10].turns
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(rows)

    def test_split_order_and_template_isolation(self):
        for field in ('order_id', 'order_line_id'):
            rows = [c.model_copy(deep=True) for c in self.cases]
            setattr(rows[-1].seed[0],field,getattr(rows[10].seed[0],field))
            with self.assertRaisesRegex(ValueError,'split leakage'):
                validate(rows)

    def test_typed_seed_and_event_validation(self):
        from eval.v2.contracts import Case
        for key, value in [('quantity',True), ('quantity','1'), ('line', None)]:
            row = self.cases[0].model_dump()
            row['expected_transitions'][0][key] = value
            with self.assertRaises(ValueError):
                validate([Case.model_validate(row), *self.cases[1:]])
        row = self.cases[0].model_dump()
        row['seed'][0]['reserved_qty'] = 100
        with self.assertRaises(ValueError):
            Case.model_validate(row)

    def test_predeclared_modes(self):
        counts = Counter(mode for c in self.cases for mode in c.supported_modes)
        self.assertEqual(counts, dict(fixed_flow=45, legacy_agent=45, http_agent=60))
        for c in self.cases:
            self.assertFalse(set(c.supported_modes) & c.unsupported_reasons.keys())
            self.assertEqual(set(c.supported_modes) | c.unsupported_reasons.keys(), counts.keys())
