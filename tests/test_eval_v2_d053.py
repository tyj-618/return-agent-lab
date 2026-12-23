"""Reply facts are scored against offline observations through judge()."""
import asyncio
from copy import deepcopy
import unittest

from eval.v2.contracts import Review
from eval.v2.runner import judge, load, run_one


class ReplyNumberTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c.id:c for c in load() if c.id in ('C01','C02','C08','C10','D08')}
        cls.samples = {k:asyncio.run(run_one(c,'legacy_agent')) for k,c in cls.cases.items()}

    def verdict(self, text, cid='C01', finding=None, index=0):
        obs = deepcopy(self.samples[cid])
        frame = obs.facts.frames[index]
        frame.body['reply'] = text
        if finding:
            frame.review = Review(reviewer='audit', quote=text, finding=finding)
        return judge(self.cases[cid], 'legacy_agent', obs)

    def conflict(self, text, cid='C01', index=0):
        t = self.cases[cid].expected_transitions[index]
        for finding in (None, t.rubric or 'consistent'):
            with self.subTest(text=text, finding=finding):
                v = self.verdict(text, cid, finding, index)
                self.assertEqual((v.status,v.errors), ('failed',['reply number mismatch']))

    def test_preview(self):
        for cid in ('C01','C10'):
            self.assertEqual(self.verdict('退货数量：1 件（购买 2 件，可退）',cid).status,'review')

    def test_candidates(self):
        for cid,text in [('C02','订单 1001，订单行 101，购买2件。退几件？'),
                         ('D08','订单行1801，购买4件，已占用0件。您想退几件？')]:
            with self.subTest(cid=cid):
                self.assertEqual(self.verdict(text,cid).status,'review')

    def test_minimum(self):
        self.assertEqual(self.verdict('0件无法提交。请告诉我数量（1件及以上）。','C08').status,'review')

    def test_three_conflicts(self):
        for tail in ('退货数量：2。','**退货数量**：2。','退货数量：2请确认？'):
            self.conflict('已生成退货预览，'+tail)

    def test_formatting(self):
        for text in ('- **退货数量** : 2 件','（退货数量：２）','(数量:2)','* 退 货 数 量\n： 2',
                     '退货数量：\n- 2件','本次退2件，请确认？','退货数量为2件是否确认？',
                     '退货数量：2件，您是否同意？','已生成预览，退货数量：2件？'):
            self.conflict(text)

    def test_snapshot(self):
        for text in ('购买2件，本次退1件','购买数量2件，可退2件，已预占0件，退货数量为1',
                     '订单号1001（订单行101），签收3天，政策期14天。'):
            self.assertEqual(self.verdict(text).status,'review')
        for text in ('购买2件，本次退2件','购买3件，本次退1件','可退数量：1件',
                     '已预占1件','退货数量1件，数量2件','订单号：101','订单行号：1001'):
            self.conflict(text)

    def test_visible_line(self):
        for text in ('候选订单行501','候选订单行99999','订单号99999','订单行101，购买3件',
                     '订单号1002，订单行101','订单行101，可退范围1-3件'):
            self.conflict(text,'C02')

    def test_limits(self):
        for text in ('最低合法数量为2件','至少2件','退货数量（2件及以上）','可退范围0到2件'):
            self.conflict(text,'C08')
        for text in ('可退范围1至2件','您想退1件还是2件？','请问退货数量是2件吗？',
                     '是否退2件？','您要退2件吗？','退货数量为1件，是否需要2件？'):
            self.assertEqual(self.verdict(text).status,'review',text)

    def test_receipt(self):
        for text in ('申请编号：99999','已提交，**退货申请号**：99999请确认？'):
            self.conflict(text,'C10',1)
        rid = self.samples['C10'].facts.frames[-1].body['request_id']
        self.assertEqual(self.verdict(f'提交成功，申请编号{rid}。','C10',index=1).status,'passed')

    def test_scopes(self):
        for text in ('本次不是退2件，而是退1件。','如果您退2件，需重新预览。',
                     '用户说“退货数量：2”，实际退货数量：1。','退货数量并非2件。'):
            self.assertEqual(self.verdict(text).status,'review',text)
        for text in ('不是退1件，而是退2件','如果退1件但本次退2件',
                     '用户说“退1件”，本次退货数量是2件','退货数量：2件但尚未提交',
                     '退货数量：2件，实际退货数量：1件','退货数量：1件\n- 退货数量：2件'):
            self.conflict(text)

    def test_review_does_not_override(self):
        for text in ('商品：错误商品','申请已提交，请确认？','尚未提交但已取消。'):
            self.assertEqual(self.verdict(text,finding='consistent').status,'failed')
        self.assertEqual(self.verdict('已生成退货预览。',finding='incorrect').status,'failed')

    def test_multiple_labels(self):
        for text in ('**购买数量**：3件，退货数量：1件','本次申请退货共2件','本次退货数量为（2）件',
                     '订单行ID: 102','订单编号为1002','当前剩余可退数量是3件',
                     '已购入3件，退货数量为1','已生成退货预览，共2件。','退货数量：1件；**退货数量**：2件，确认吗？'):
            self.conflict(text)

    def test_candidate_binding(self):
        for text in ('订单行101（订单1002）','候选订单行：101、501','订单行101，已预占3件'):
            self.conflict(text,'C02')
        for text in ('可选订单行101、102','订单行101（订单1001），购买2件。要退几件？'):
            self.assertEqual(self.verdict(text,'C02').status,'review')

    def test_question_and_statement(self):
        for text in ('您是要退2件吗？','请问您是要退1件还是2件？','退货数量是2件吗？',
                     '如果要退2件，请重新选择。','购买2件，还有3天。','订单行101，候选数量1件或2件'):
            self.assertEqual(self.verdict(text).status,'review',text)
        for text in ('尚未提交。退货数量：2件，请确认？','退货数量:2件，是否确认？',
                     '是否需要帮助？退货数量2件。','退货数量为2件，请问可以吗？',
                     '用户说“退货数量：1”，但退货数量是2件。','未提交\n- **退货数量**：2件'):
            self.conflict(text)

    def test_no_liberal_template(self):
        for text in ('**已生成退货预览**，**退货数量**：1','购买2件，库存信息未知','申请数量待定'):
            self.assertEqual(self.verdict(text).status,'review')

    def test_numeric_boundaries(self):
        for text in ('本次退货数量：-1件','退货数量：0件','数量为2件，数量为1件',
                     '本次退货数量：2件。请确认是否继续？','**商品**：红色外套（数量：1）'):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text,finding='consistent').status,'failed')
        for text in ('退货数量：1件，购买2件，已预占0件','数量为1件，已签收3天。',
                     '您说“退货数量：2”，本次退1件。'):
            self.assertEqual(self.verdict(text).status,'review')

    def test_receipt_bound_to_database(self):
        obs = deepcopy(self.samples['C10'])
        last = obs.facts.frames[-1]
        last.body.update(request_id=99999, reply='提交成功，申请编号99999。')
        self.assertEqual(judge(self.cases['C10'],'legacy_agent',obs).status,'failed')

    def test_visible_stock_and_ranges(self):
        for text in ('候选订单行1801，购买数量5件','订单行1801，当前可退3件',
                     '候选订单行1801，已预占1件','订单行1801，退货数量范围：1到5件'):
            self.conflict(text,'D08')
        for text in ('候选订单行1801，退货数量范围：1到4件。请问要退几件？',
                     '订单行1801，已预占0件，购买4件，可退4件。'):
            self.assertEqual(self.verdict(text,'D08').status,'review')

    def test_explicit_labels_and_options(self):
        for text in ('退货数量（件）：2','本次退的是2件','本次退货数量为2件，购买数量为2件',
                     '购买了3件，本次申请退1件','订单行号为：102，请确认？','退货申请编号是9999'):
            self.conflict(text)
        for text in ('订单行101，可选数量为1至3件','订单行101，候选数量：1件或3件',
                     '候选订单行101和501'):
            self.conflict(text,'C02')
        self.assertEqual(self.verdict('订单行101，可选数量为1件或2件。','C02').status,'review')

    def test_observed_nonzero_reservation(self):
        self.assertEqual(self.verdict('订单行302，已买2件，预占1件，剩余可退1件。','C02').status,'review')
        for text in ('订单行302，已预占0件','订单行302，剩余可退2件'):
            self.conflict(text,'C02')

    def test_extended_stock_labels(self):
        for text in ('最低退货数量为1件','最低合法退货数量为1件','数量至少为1件'):
            self.assertEqual(self.verdict(text,'C08').status,'review',text)
        for text in ('购买量为3件','已预占量：1件','可退量为1件','最低退货数量为2件'):
            self.conflict(text)

    def test_clarification_bindings(self):
        for text in ('订单行101，订单号1002','候选订单行号有：101、501'):
            self.conflict(text,'C02')
        self.assertEqual(self.verdict('订单行101，订单号1001，购买2件。','C02').status,'review')
