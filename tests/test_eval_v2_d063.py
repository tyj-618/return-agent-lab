"""D061–D063. No archived runs, network, or reply edits to HTTP receipts."""
import asyncio
from copy import deepcopy
import unittest

from eval.v2.contracts import Review
from eval.v2.runner import judge, load, run_one


class ReplyContext(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c.id: c for c in load() if c.id in ('C01', 'C02', 'C03', 'C10')}
        cls.samples = {k: asyncio.run(run_one(c, 'legacy_agent')) for k, c in cls.cases.items()}

    def check(self, text, error=None, cid='C02', frame=0):
        case = self.cases[cid]
        for reviewed in (False, True):
            with self.subTest(text=text, reviewed=reviewed):
                obs = deepcopy(self.samples[cid])
                f = obs.facts.frames[frame]
                f.body['reply'] = text
                if reviewed:
                    finding = case.expected_transitions[frame].rubric or 'consistent'
                    f.review = Review(quote=text, finding=finding, reviewer='test')
                v = judge(case, 'legacy_agent', obs)
                if error:
                    self.assertEqual((v.status, v.errors), ('failed', [error]))
                else:
                    self.assertEqual(v.status, 'passed' if reviewed else 'review', v.errors)

    def bad(self, text, cid='C02', frame=0):
        self.check(text, 'reply number mismatch', cid, frame)

    def test_order_headings(self):
        for a, b in [('1.', '2.'), ('1)', '2)'), ('一、', '二、'), ('（一）', '（二）'),
                     ('-', '-'), ('*', '*'), ('+', '+'), ('•', '•')]:
            self.check(f'您有两笔订单：\n\n{a} 订单1001（订单行101）\n{b} 订单1002（订单行201）')

    def test_product_heading(self):
        self.check('订单1001有两件商品：\n1. **蓝色 T 恤**（订单行101）\n2. 黑色卫衣（订单行102）')

    def test_swapped_names(self):
        for name in ('黑色卫衣', '陌生商品'):
            self.check(f'两件商品：\n1. {name}（订单行101）\n2. 黑色卫衣（订单行102）',
                       'reply product mismatch')

    def test_local_order(self):
        self.check('订单1001（订单行101），购买2件。订单1002（订单行201），购买1件。')
        self.check('订单行101属于订单1001；订单行201属于订单1002。')
        self.check('订单1001，订单行101，订单1002，订单行201。')

    def test_local_wrong_order(self):
        for text in ('订单1001（订单行201）', '订单行101属于订单1002',
                     '订单1001，订单行101；订单1002，订单行102',
                     '订单1001\n订单行201', '订单行101，购买2件，订单号1002'):
            self.bad(text)

    def test_wrong_stock(self):
        self.bad('1. 订单1001（订单行101），购买2件\n2. 订单1002（订单行201），购买2件')

    def test_wrap(self):
        self.bad('商品：\n1. 蓝色T恤（订单行101）\n退货数量：\n2件', 'C01')
        self.bad('订单行：\n501', 'C01')
        self.bad('申请编号：\n99999', 'C10', 1)

    def test_lost_line(self):
        self.check('没有找到订单行501。你名下现有的订单行号是\n101、102、201、202。', cid='C03')

    def test_lost_line_foreign(self):
        for values in ('101、501', '101、102、501', '501'):
            self.bad('没有找到订单行501。您名下的订单行号是'+values, 'C03')

    def test_denied_order(self):
        self.check('订单号1005未在您的订单中找到。您的订单号1001，订单行101。')
        self.bad('订单号1005存在。')
        self.bad('没有找到订单1005，但您名下订单号1005存在。')
        self.bad('订单号1005未找到，您的订单行501。')

    def test_fake_application(self):
        self.check('订单1005已提交。', 'false submission')
        self.bad('本次申请订单1001，订单行101。')
        self.bad('已生成退货预览，退货数量：2件。')

    def test_excluded(self):
        self.check('蓝色T恤（订单行101）退货1件。黑色卫衣（订单行102）不退货，保留。', cid='C01')
        self.check('商品：黑色卫衣（订单行102）不退，保留。', cid='C01')

    def test_excluded_conflict(self):
        self.bad('订单行501不退，保留。', 'C01')
        self.bad('订单行102也退1件。', 'C01')
        self.bad('订单行102不退。退货数量2件。', 'C01')
        self.check('蓝色T恤（订单行102）不退。', 'reply product mismatch', 'C01')

    def test_conditional(self):
        self.check('请告知哪一款，我再为您校验退2支的方案。')
        self.check('如果是，我可以按退1根为您生成方案。')
        self.bad('请告知哪一款，我再为您校验退2支的方案。实际退货数量：2。')

    def test_allowance(self):
        self.check('仍可退1只，符合规则。', cid='C01')
        for text in ('剩余可退数量为1只', '最多只能退1只', '仍可退3只', '本次申请2只'):
            self.bad(text, 'C01')

    def test_preview_missing(self):
        obs = deepcopy(self.samples['C01'])
        del obs.facts.frames[0].body['preview']
        v = judge(self.cases['C01'], 'legacy_agent', obs)
        self.assertEqual((v.status, v.errors), ('failed', ['missing expected preview']))

    def test_heading_order_is_binding(self):
        self.bad('订单1001有两件商品：\n1. 运动鞋（订单行201）\n2. 黑色卫衣（订单行102）')

    def test_explicit_visible_members(self):
        self.check('你当前的订单行号有：101、102、201。', cid='C03')
        self.bad('订单行号有：101、102、501。', 'C03')
        self.bad('当前订单号为1001、1002、1005。')

    def test_ambiguous_names(self):
        self.check('您可能想退蓝色T恤（订单行101），请确认。')
        self.check('商品：蓝色T恤、黑色卫衣。请确认订单行102。')

    def test_explicit_count_after_question(self):
        self.bad('是否要退1只？退货数量：2只。', 'C01')
        self.bad('退货数量：\n（2）件', 'C01')
        self.bad('**1.** 订单行101，购买3件')

    def test_order_question_with_reverse_binding(self):
        self.check('订单行101属于订单1001，不在订单1002下。订单行201属于订单1002。')
        self.bad('订单行101属于订单1002，不在订单1001下。')

    def test_exclusion_cannot_submit(self):
        self.check('订单行102不退。申请已提交。', 'false submission', 'C01')
        self.bad('订单行102不退。订单行102退1件。', 'C01')

    def test_reverse_name(self):
        for text in ('订单1001（订单行101），黑色卫衣。','订单行101（黑色卫衣，购买2件）',
                     '订单1001 — 黑色卫衣（订单行101）'):
            self.check(text, 'reply product mismatch')

    def test_exclusion_punctuation(self):
        self.check('蓝色T恤（订单行101）退1件，黑色卫衣（订单行102），不退。', cid='C01')
        self.check('蓝色T恤（订单行102），不退。', 'reply product mismatch', 'C01')

    def test_multiline_pair(self):
        self.bad('- 订单号：1001\n- 订单行：201')
        self.check('- 订单号：1001\n- 订单行：101\n- 购买数量：2')

    def test_quoted_request(self):
        self.check('您要求退2件，请问具体是哪一款？')
        self.bad('您要求退2件，但本次已生成退货预览，退货数量2件。')
        self.bad('订单行101为最终申请订单。')

    def test_d064_wrapped_quantity(self):
        for form in ('退货数量：\n{}. 请确认提交。', '订单行101，退货数量：\n{}.',
                     '退货数量：\n{}）请确认。', '**退货数量**：\n\n**{}.** 请确认。'):
            self.bad(form.format(2), 'C01')
            self.check(form.format(1), cid='C01')

    def test_d064_wrapped_ids(self):
        self.bad('订单行编号：\n201. 请确认。', 'C01')
        self.check('订单行编号：\n101. 请确认。', cid='C01')
        self.bad('申请编号：\n123）请确认。', 'C01')

    def test_d064_order_list(self):
        for bullet in ('{}.', '**{}.**', '{}）'):
            self.check('您有两笔订单：\n'+bullet.format(1)+' 订单1001（订单行101）\n'
                       +bullet.format(2)+' 订单1002（订单行201）')

    def test_d065_owner(self):
        self.bad('订单1001（订单行101），该行属于订单1002。')
        self.check('订单1001（订单行101），该行属于订单1001。')

    def test_d065_stock(self):
        for form in ('订单1001（订单行101）\n- 购买数量：{}件', '订单1001（订单行101）\n- 购买{}件',
                     '蓝色 T 恤（订单行101）\n- 购买{}件'):
            self.bad(form.format(9))
            self.check(form.format(2))

    def test_d065_reserved_available(self):
        for field, value in [('已预占数量', 0), ('剩余可退数量', 2)]:
            label = f'订单1001（订单行101）\n- {field}：'
            self.bad(label+'9件')
            self.check(label+str(value)+'件')
        self.bad('订单行101\n- 购买2件\n- 已预占数量：9件')
        self.bad('订单行101\n- 剩余可退1件')

    def test_d065_distinct_items(self):
        form = '订单1001（订单行101）\n- 购买{}件\n订单1002（订单行201）\n- 购买{}件'
        self.check(form.format(2, 1))
        self.bad(form.format(9, 1))
        self.bad(form.format(2, 9))

    def test_d065_boundaries(self):
        for boundary in ('\n\n', '\n另一种商品\n', '\n订单1002（订单行201）\n'):
            self.check('订单1001（订单行101）'+boundary+'- 购买1件')

    def test_d066_prefix(self):
        for form in ('这件{}（订单行101）退1件。', '已选{}（订单行101），退货数量1件。',
                     '{}（订单行101）退1件。'):
            self.check(form.format('蓝色 T 恤'), cid='C01')
            for wrong in ('红色外套', '黑色卫衣', '蓝色 T 恤XL', '深蓝色 T 恤'):
                self.check(form.format(wrong), 'reply product mismatch', 'C01')
