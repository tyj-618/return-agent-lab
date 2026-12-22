import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.v2.dataset import load
from eval.v2.runner import run
from eval.v2.fixtures import database
from eval.v2.replay import replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cases = [c for c in load() if c.id in ('C01','D20')]
        self.path = asyncio.run(run(self.root, self.cases))

    def test_no_execution(self):
        with patch('eval.v2.runner.execute',side_effect=AssertionError), patch('sqlite3.connect',side_effect=AssertionError):
            summary = replay(self.path,self.cases)
        self.assertEqual(summary['all']['planned'],6)
        self.assertEqual(summary['all']['executed'],4)
        self.assertEqual(summary['all']['unsupported'],2)

    def reject(self,filename,change):
        p = self.path/filename
        original = p.read_bytes()
        try:
            if filename.endswith('jsonl'):
                items = [json.loads(s) for s in original.splitlines()]
                change(items)
                p.write_text(''.join(json.dumps(x)+'\n' for x in items))
            else:
                data = json.loads(original)
                change(data)
                p.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                replay(self.path,self.cases)
        finally:
            p.write_bytes(original)

    def test_missing(self):
        self.reject('observations.jsonl',lambda x:x.pop())

    def test_duplicate(self):
        self.reject('verdicts.jsonl',lambda x:x.append(x[0]))

    def test_summary(self):
        self.reject('summary.json',lambda x:x['all'].update(passed=999))

    def test_db(self):
        self.reject('observations.jsonl',lambda x:x[0]['facts']['frames'][0]['db']['order_lines'].pop())

    def test_reply(self):
        self.reject('observations.jsonl',lambda x:x[0]['facts']['frames'][0]['body'].update(reply='已提交'))

    def test_dataset(self):
        self.reject('metadata.json',lambda x:x.update(dataset={}))

    def test_source(self):
        self.reject('metadata.json',lambda x:x.update(sources={}))

    def test_isolated_failure(self):
        attempts = iter([RuntimeError(), database(self.cases[0]), database(self.cases[0])])
        with patch('eval.v2.runner.database',side_effect=attempts):
            path = asyncio.run(run(self.root,self.cases[:1]))
        summary = replay(path,self.cases[:1])
        self.assertEqual(summary['all']['system_error'],1)
        self.assertEqual(summary['all']['passed'],2)
