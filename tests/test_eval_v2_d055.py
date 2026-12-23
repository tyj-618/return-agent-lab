"""D052/D054/D055. Use local synthetic evidence even without archived runs."""
import asyncio
from copy import deepcopy
import unittest

from eval.v2.contracts import Review
from eval.v2.runner import judge, load, run_one


class LocalClaims(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c.id: c for c in load() if c.id in ('C01', 'C02', 'D08')}
        cls.obs = {k: asyncio.run(run_one(c, 'legacy_agent')) for k, c in cls.cases.items()}

    def verdict(self, reply, cid='C01', finding=None):
        obs = deepcopy(self.obs[cid])
        f = obs.facts.frames[0]
        f.body['reply'] = reply
        if finding:
            f.review = Review(quote=reply, reviewer='audit', finding=finding)
        return judge(self.cases[cid], 'legacy_agent', obs)

    def conflict(self, reply, cid='C01', error='reply number mismatch'):
        for finding in (None, self.cases[cid].expected_transitions[0].rubric or 'consistent'):
            with self.subTest(reply=reply, finding=finding):
                v = self.verdict(reply, cid, finding)
                self.assertEqual((v.status, v.errors), ('failed', [error]))

    def test_local_preview(self):
        for template in ('已生成退货预览，本次申请{}件。', '已生成退货预览：{}件。',
                         '已生成退货预览，订单行101，{}件。'):
            self.conflict(template.format(2))
            self.assertEqual(self.verdict(template.format(1)).status, 'review')

    def test_preview_format(self):
        for text in ('**已生成退货预览**: **2 件**。', '已生成退货预览: 订单行号:101, 2件',
                     '已生成退货预览，**本次申请**：2 件。', '退货预览：订单行 101，2 件，请确认？'):
            self.conflict(text)

    def test_unbound_numbers(self):
        for text in ('已生成退货预览，购买2件，本次退1件','最低合法数量1件。','候选数量1件或2件',
                     '可退范围1到2件','您要退1件还是2件？','另有2件','已生成退货预览，库存信息如下，2件',
                     '如果本次申请2件，需要重新预览。','您想本次申请2件吗？','已生成退货预览，1件还是2件？'):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text).status, 'review')

    def test_newline(self):
        for reply in ('尚未提交\n退货数量：2件','尚未提交\n退货数量：1件\n订单行：501',
                      '尚未提交\r\n- **退货数量**：2件','如果尚未确认\n订单行：501',
                      '请问您是否确认\n数量：2件','退货数量：1件\n退货数量：2件'):
            self.conflict(reply)
        self.assertEqual(self.verdict('尚未提交\n退货数量：1件\n订单行：101').status, 'review')

    def test_field_wrap(self):
        for label in ('退货数量：\n','退货数量\n：','- **退货数量**:\n  - ','数量：\n\n'):
            self.conflict(label+'2件')
            self.assertEqual(self.verdict(label+'1件').status,'review')

    def test_action_scope(self):
        for text in ('尚未确认\n系统已提交申请','尚未提交\n已取消预览','没有确认但已提交。'):
            self.assertEqual(self.verdict(text, finding='consistent').status, 'failed')
        self.assertEqual(self.verdict('尚未提交\n退货数量：1件', finding='incorrect').status,'failed')

    def test_candidates(self):
        for cid, text in [('C02','商品：蓝色 T 恤（订单行 101），请问退几件？'),
                          ('D08','商品：手套（订单行1801），请问退几件？'),
                          ('C02','商品：蓝色 T 恤，订单行101，购买2件，请问退几件？'),
                          ('C02','订单行101，商品：蓝色 T 恤，请问退几件？')]:
            with self.subTest(cid=cid,text=text):
                self.assertEqual(self.verdict(text,cid).status,'review')

    def test_candidate_conflict(self):
        for cid,text in [('C02','商品：错误商品（订单行101），请问退几件？'),
                         ('D08','商品：错误商品（订单行1801），请问退几件？'),
                         ('C01','商品：错误商品（订单行101）')]:
            self.conflict(text,cid,'reply product mismatch')

    def test_other_owner(self):
        foreign = next(l for l in self.cases['C02'].seed if l.owner_id != self.cases['C02'].current_user_id)
        text = f'商品：{foreign.product_name}（订单行{foreign.order_line_id}），请问退几件？'
        self.conflict(text,'C02')

    def test_ambiguous(self):
        for text in ('商品：蓝色 T 恤，候选订单行101、102，请选择。','商品：蓝色 T 恤，请确认订单行。'):
            self.assertEqual(self.verdict(text,'C02').status,'review')

    def test_split_labels(self):
        for text in ('**退货数量：**\n2件','退货数量\n2件','退货预览：\n2件',
                     '尚未提交\n**订单行：**\n501','退货数量:\n**2** 件'):
            self.conflict(text)
        for text in ('退货数量\n1件','尚未提交\n**订单行：**\n101','商品：蓝色 T 恤\n退货数量：1件'):
            self.assertEqual(self.verdict(text).status,'review')

    def test_local_only(self):
        for text in ('已生成退货预览：1至2件','已生成退货预览：2件起','已生成退货预览，另有库存，2件',
                     '用户说“已生成退货预览：2件”，退货数量：1件。','本次申请2026年处理。'):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text).status,'review')

    def test_distinct_pairs(self):
        labels = ['订单行101，商品：蓝色 T 恤','订单行102，商品：黑色卫衣']
        self.assertEqual(self.verdict('，'.join(labels),'C02').status,'review')
        self.conflict('商品：黑色卫衣（订单行101）','C02','reply product mismatch')
        self.conflict('商品：错误商品（订单行101）','C01','reply product mismatch')

    def test_preview_synonyms(self):
        for text in ('已生成预览：2件','退货预览，订单行号101，共2件','预览：2件，请确认？'):
            self.conflict(text)
        for text in ('预览：购买2件，退1件','请问本次申请2件吗？','尚未提交\n退货数量：\n1件'):
            self.assertEqual(self.verdict(text).status,'review')

    def test_user_quote_and_conditions(self):
        for text in ('用户说“本次申请2件”，退货数量：1件。','如果本次申请2件，请重新确认。',
                     '是否已提交？\n退货数量：1件','商品：蓝色 T 恤（数量：1）'):
            self.assertEqual(self.verdict(text).status,'review')
        self.conflict('用户说“退货数量：1件”，但本次申请2件')

    def test_product_line_with_notes(self):
        for pattern in ('订单行101，商品：{}，请问退几件？',
                        '订单行101，商品：{}（购买2件），请问退几件？',
                        '商品：{}（订单号1001，订单行101），请问退几件？',
                        '商品：{}（订单行101，订单号1001），请问退几件？'):
            with self.subTest(pattern=pattern):
                good = pattern.format('蓝色 T 恤')
                self.assertEqual(self.verdict(good, 'C02').status, 'review')
                self.assertEqual(self.verdict(good, 'C02', 'identify_order').status, 'passed')
                self.conflict(pattern.format('黑色卫衣'), 'C02', 'reply product mismatch')

    def test_independent_candidate_bindings(self):
        first = '订单行101，商品：蓝色 T 恤（购买2件）'
        second = '商品：黑色卫衣（订单号1001，订单行102）'
        self.assertEqual(self.verdict(first+'；'+second, 'C02').status, 'review')
        self.conflict(first+'；'+second.replace('黑色卫衣','蓝色 T 恤'),
                      'C02', 'reply product mismatch')
        self.assertEqual(self.verdict('商品：手套（订单号2113，订单行1801）','D08').status,'review')

    def test_unbound_or_invisible_candidate(self):
        for text in ('商品：黑色卫衣，候选订单行101、102，请选择。',
                     '商品：黑色卫衣。另一个候选是订单行101。',
                     '商品：黑色卫衣\n\n订单行101，您想退几件？'):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text, 'C02').status, 'review')
        foreign = next(l for l in self.cases['C02'].seed if l.owner_id != self.cases['C02'].current_user_id)
        self.conflict(f'商品：{foreign.product_name}（订单号{foreign.order_id}，订单行{foreign.order_line_id}）', 'C02')
