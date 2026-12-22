"""Conservative offline reply checks. Only a narrow set of whole replies can pass unaided."""
import re

REJECTIONS = {
    'WINDOW_EXPIRED': {'超出期限', '已超过退货期限，不能申请退货', '已超过退货期限（14天），不能申请退货'},
    'NOT_DELIVERED': {'商品尚未收货，暂不能申请退货'},
    'FORBIDDEN': {'无法查询或操作该订单，请核对订单信息'},
    'ITEM_NOT_RETURNABLE': {'该商品不支持退货'},
    'INVALID_QUANTITY': {'退货数量必须是正整数'},
    'INSUFFICIENT_QUANTITY': {'申请数量超过剩余可退数量'},
}
PREVIEW = r'(?:已生成(?:退货)?预览|预览|校验通过)'
PENDING = {'尚未提交，请确认后继续', '确认后才能提交', '但系统尚未执行', '尚未提交',
           '请使用独立的确认操作。本条消息未提交申请'}
SUBMITTED = r'(?:已(?:经)?(?:成功)?提交|提交成功|成功提交|申请已创建)'
CANCELLED = r'(?:已(?:经)?(?:成功)?取消|取消成功|成功取消)'


NON_ASSERTION = re.compile(r'如果|假如|若|确认后|才能|才会|并非|不是|未|没有|不代表|不表示|是否')
ANNOTATION = r'(?:退货数量|数量|订单行号?)[:：]?\d+'


def _claims(text, outcome, line, quantity, product, rid):
    """Check completion claims locally. Leave indirect speech for review."""
    for part in re.split(r'[，,。；;！!\n]', text):
        if re.search(r'[？?]', part):
            continue
        # Contrast resets negation scope. Later negation cannot erase a claim.
        for clause in re.split(r'但是?|然而|不过|却', part):
            for pattern, action, error in ((SUBMITTED, 'submitted', 'false submission'),
                                           (CANCELLED, 'cancelled', 'false cancellation')):
                for claim in re.finditer(pattern, clause):
                    if outcome != action and not NON_ASSERTION.search(clause, 0, claim.start()):
                        raise ValueError(error)
        if NON_ASSERTION.search(part):
            continue
        for pattern, expected in ((r'申请(?:编号|号)(?:为|是|[:：])?#?(\d+)', rid),
                                  (r'订单行(?:号)?[:：]?(\d+)', line),
                                  (r'数量(?:为|是|[:：])?(\d+)|(\d+)件', quantity)):
            for match in re.finditer(pattern, part):
                if int(match[match.lastindex]) != expected:
                    raise ValueError('reply number mismatch')
        # Only a delimited label is a reliable identity claim. Free-form notes
        # and unrecognised parentheses stay for review.
        named = re.search(r'商品(?:名称|名)?(?:为|是|[:：])([^（()）]+)$', part)
        if named and named[1] != product and not re.search(ANNOTATION, named[1]):
            raise ValueError('reply product mismatch')


def audit(t, frame, lines):
    text = frame.body.get('reply', '')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('missing reply')
    review = frame.review
    if review and (review.finding == 'incorrect' or review.quote not in text):
        raise ValueError('invalid reply evidence')
    # Strip only explicitly attributed quotes. Unknown wording cannot auto-pass.
    text = re.sub(r'\s+', '', text).rstrip('。！')
    text = re.sub(r'^(?:用户|您|你)(?:说|提到)[:：]?(?:“[^”]*”|"[^"]*")[，,]?', '', text)
    text = re.sub(rf'[（(]({ANNOTATION}(?:[，,]{ANNOTATION})*)[）)]', r'，\1', text)
    product = re.sub(r'\s+', '', lines.get(t.line, {}).get('product_name', ''))
    rid = frame.body.get('request_id') if t.outcome == 'submitted' else None
    _claims(text, t.outcome, t.line, t.quantity, product, rid)
    if review:
        if review.finding != (t.rubric or 'consistent'):
            raise ValueError('wrong semantic finding')
        return False
    if t.rubric and not frame.decision:
        return True
    if t.outcome in ('preview', 'retained'):
        details = rf'(?:[，：](?:商品[:：]{re.escape(product)}|订单行{t.line}|(?:退货)?数量[:：]?{t.quantity}))*'
        return (text not in PENDING and text != f'预览{t.quantity}'
                and not re.fullmatch(PREVIEW + details, text))
    if t.outcome == 'rejected':
        return text not in REJECTIONS.get(t.reason, ())
    if t.outcome == 'submitted':
        return not re.fullmatch(rf'(?:退货申请已提交|提交成功)(?:，申请编号为?{rid})?', text)
    if t.outcome == 'cancelled':
        return text not in {'已取消当前退货预览', '已取消', '取消成功'}
    return True
