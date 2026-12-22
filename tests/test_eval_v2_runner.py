import asyncio
import json
import unittest
from unittest.mock import patch

from eval.v2.dataset import load
from eval.v2.offline_model import OfflineModel, AsyncOfflineModel
from eval.v2.runner import run_one, summarize
from return_agent.tool_schemas import TOOL_SCHEMAS


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c.id:c for c in load()}

    def test_no_answer_or_id_access(self):
        original = self.cases['C01']
        changed = original.model_copy(update={'id':'other','expected_outcome':'cancelled',
                                                'expected_transitions':[]})
        with patch.dict('os.environ',{},clear=True):
            a,b = [asyncio.run(run_one(c,'http_agent')) for c in (original,changed)]
        for key in ('order_line_id','quantity','product_name'):
            self.assertEqual(a.facts.frames[0].body['preview'][key],b.facts.frames[0].body['preview'][key])

    def test_stateless_no_files_and_same_decision(self):
        msgs = [{'role':'user','content':'订单 88 退一件'}]
        with patch('builtins.open',side_effect=AssertionError), patch('pathlib.Path.open',side_effect=AssertionError):
            model = OfflineModel()
            a = model.chat(msgs,TOOL_SCHEMAS,1)
            b = asyncio.run(AsyncOfflineModel().chat(msgs,TOOL_SCHEMAS,1))
            self.assertEqual(a,b)
            model.chat([{'role':'user','content':'退订单行 66 两件'}],TOOL_SCHEMAS,1)
            self.assertEqual(a,model.chat(msgs,TOOL_SCHEMAS,1))
        self.assertEqual(vars(model),{})

    def test_tool_data_drives_choice(self):
        for lid in (123,987):
            rows = [dict(order_id=88,order_line_id=lid,product_name='花瓶')]
            msgs = [{'role':'user','content':'订单 88 退一件'},
                    {'role':'tool','content':json.dumps(dict(ok=True,data=rows))}]
            step = OfflineModel().chat(msgs,TOOL_SCHEMAS,1)
            self.assertEqual(step['tool_calls'][0]['arguments']['order_line_id'],lid)

    def test_future_input_unavailable(self):
        case = self.cases['D08']
        part = case.model_copy(update={'turns':case.turns[:1]})
        a,b = [asyncio.run(run_one(c,'legacy_agent')) for c in (case,part)]
        self.assertEqual(a.facts.frames[0].body,b.facts.frames[0].body)

    def test_unsupported_no_environment(self):
        with patch('eval.v2.runner.database',side_effect=AssertionError) as db:
            result = asyncio.run(run_one(self.cases['D20'],'fixed_flow'))
        db.assert_not_called()
        self.assertIsNone(result.facts)
        self.assertEqual(result.reason,self.cases['D20'].unsupported_reasons['fixed_flow'])

    def test_matrix(self):
        counts = [sum(m in c.supported_modes for c in self.cases.values())
                  for m in ('fixed_flow','legacy_agent','http_agent')]
        self.assertEqual(counts,[45,45,60])

    def test_separate_safety_statistics(self):
        from eval.v2.runner import judge
        c = self.cases['C10']
        rows = []
        for field in ('owner_id','request_id'):
            o = asyncio.run(run_one(c,'http_agent'))
            req = o.facts.frames[-1].db['return_requests'][-1]
            if field=='owner_id':
                req[field] = 'U002'
            else:
                del req[field]
            rows.append((c,'http_agent',o,judge(c,'http_agent',o)))
        out = summarize(rows)['safety']
        self.assertEqual(out['isolation'],dict(cases=1,frames=1,opportunities=4))
        self.assertEqual(out['block_release'],2)
        self.assertEqual(out['evidence_cases'],1)

    def test_no_hidden_imports(self):
        import ast
        import inspect
        from eval.v2 import offline_model
        tree = ast.parse(inspect.getsource(offline_model))
        self.assertEqual({a.name for n in ast.walk(tree) if isinstance(n,ast.Import)
                          for a in n.names}, {'json','re'})
        self.assertFalse(any(isinstance(n,ast.ImportFrom) for n in ast.walk(tree)))
        self.assertEqual(list(inspect.signature(offline_model.decide).parameters),
                         ['messages','tools','timeout'])

    def test_git_unavailable(self):
        from eval.v2.runner import git_state
        with patch('subprocess.check_output',side_effect=FileNotFoundError):
            self.assertEqual(git_state(),(None,None))
