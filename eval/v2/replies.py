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


# Detect contradictions on a separate representation. Formatting must never
# make a free-form reply match the automatic pass templates in audit().
NUMBER = re.compile(
    r'(?:(?P<receipt>申请(?:编号|号|ID))|(?P<line>订单行(?:编号|号|ID)?)'
    r'|(?P<order>订单(?:编号|号|ID)?)'
    r'|(?P<bought>购买|已购入?|购入|买了?)'
    r'|(?P<held>预占|占用|已占|预留)'
    r'|(?P<available>(?:剩余)?可退(?:货)?(?:数量)?(?:范围)?|可申请数量)'
    r'|(?P<minimum>(?:最低(?:合法)?|最少|至少|下限|不得少于)(?:退货)?)'
    r'|(?P<option>可选数量|候选数量)'
    r'|(?P<requested>本次申请(?=[:：]?-?\d+件)|退货数量|退货件数|申请数量|预览数量|数量|退回|退货|退))'
    r'(?:数量|件数|量)?(?:范围)?(?:[（(]件[）)])?(?:为|是|了|共|的是)?[:：]?#?[（(]?'
    r'(?P<value>-?\d+)(?:件?[至到~～—–-](?P<end>\d+))?(?!\d|[.]\d|天|元|小时)', re.I)
NEGATED = re.compile(r'如果|假如|若|并非|不是|不代表|不表示|没有|尚未|未曾|并未|无需|不想|不要|不退|假设|不应|并不|不能|不再|不需要')
QUESTION = re.compile(r'是否|请问|您(?:想|要|希望)|你(?:想|要)|想要|要不要|还是|打算|考虑|建议|例如|比如|候选数量|可选数量')
CONTRAST = r'但是?|然而|不过|却|而是|实际(?:上)?'


def _numbers(text, t, visible, rid):
    """Use only bound lines or explicit, owner-visible candidates."""
    target = visible.get(t.line)
    candidate = target
    order = None
    # An explicit list of visible alternatives is separate from the target
    # (for example, a denied target followed by the user's own order lines).
    for items in re.findall(r'订单行(?:号|编号)?有[:：]?(\d+(?:、\d+)*)', text):
        if any(int(item) not in visible for item in items.split('、')):
            raise ValueError('reply number mismatch')
    # A list of candidate IDs must not hide a second, invisible item.
    text = re.sub(r'(订单行(?:号|编号)?[:：]?)(\d+(?:[、和]\d+)+)',
                  lambda m: '，'.join('订单行'+item for item in re.split('[、和]', m[2])), text)
    text = re.sub(r'((?:可选|候选)数量(?:为|是|[:：])?)(\d+件?(?:[或、]\d+件?)+)',
                  lambda m: '，'.join('候选数量'+item for item in re.split('[或、]', m[2])), text)
    last_line = False
    for clause in re.split(r'[，,。；;！!？?]|' + CONTRAST, text):
        for match in NUMBER.finditer(clause):
            prefix, suffix = clause[:match.start()], clause[match.end():]
            if NEGATED.search(prefix) or QUESTION.search(prefix) or prefix.endswith(('不', '未')):
                continue
            if re.match(r'(?:件|副)?(?:吗|么|呢|还是|或者|或)', suffix):
                continue
            value = int(match['value'])
            end = int(match['end']) if match['end'] else None
            follows_line, last_line = last_line, bool(match['line'])
            if match['receipt']:
                valid = value == rid
            elif match['line']:
                if t.line is not None:
                    valid = value == t.line
                else:
                    candidate = visible.get(value)
                    valid = candidate is not None and (order is None or candidate['order_id'] == order)
                    order = None
            elif match['order']:
                if not target and candidate and follows_line:
                    if candidate['order_id'] != value:
                        raise ValueError('reply number mismatch')
                    continue
                order = value
                options = [r for r in visible.values() if r['order_id'] == value]
                valid = target['order_id'] == value if target else bool(options)
                if not target:
                    candidate = options[0] if len(options) == 1 else None
            elif match['minimum'] or (match['requested'] and suffix.startswith(('件及以上','件起'))):
                valid = value == 1
            elif match['requested'] and end is None:
                valid = value == t.quantity
            elif not candidate:
                # Several visible products can have different stock counts.
                continue
            elif match['bought'] or match['held']:
                actual = candidate['purchased_qty' if match['bought'] else 'reserved_qty']
                valid = value == actual if end is None else value <= actual <= end
            else:
                available = candidate['purchased_qty'] - candidate['reserved_qty']
                if end is not None:
                    valid = 1 <= value <= end <= available
                elif match['option']:
                    valid = 1 <= value <= available
                else:
                    valid = value == available
            if not valid:
                raise ValueError('reply number mismatch')


# Bind a bare count only immediately after a preview label and an optional
# order line. Do not carry this context into stock descriptions or questions.
PREVIEW_COUNT = re.compile(
    r'(预览[，,：:](?:订单行(?:号|编号)?[:：]?\d+[，,：:])?共?)'
    r'(?=-?\d+件(?![至到~～—–-]|及以上|起))')
LINE_LABEL = r'订单行(?:号|编号|ID)?[:：]?(\d+)'
ORDER_LABEL = r'订单(?:号|编号|ID)?[:：]?\d+'
PRODUCT_LABEL = r'商品(?:名称|名)?(?:为|是|[:：])([^，,。；;！!？?（()）]+)'
# Non-overlapping pairs prevent the name of one item from binding to the
# next line in a sequence of "line, name, line, name".
CANDIDATE = re.compile(
    rf'{PRODUCT_LABEL}[（(，,](?:{ORDER_LABEL}[，,])?{LINE_LABEL}(?=[）)，,。；;！!？?]|$)'
    rf'|{LINE_LABEL}[，,]{PRODUCT_LABEL}(?=[（(，,。；;！!？?]|$)', re.I)


def _candidate_products(text, visible):
    """Bind locally to the visible line, even when its order ID is supplied."""
    for match in CANDIDATE.finditer(text):
        name, line = (match[1], match[2]) if match[1] else (match[4], match[3])
        row = visible.get(int(line))
        if row is None:
            raise ValueError('reply number mismatch')
        if name != re.sub(r'\s+', '', row['product_name']):
            raise ValueError('reply product mismatch')


def _claims(text, t, visible, product, rid):
    """Check explicit claims, keeping question and negation scope local."""
    text = re.sub(r'(?:用户|您|你)(?:说|提到|表示)[:：]?(?:“[^”]*”|"[^"]*"|「[^」]*」)', '，', text)
    if t.line is None:
        _candidate_products(text, visible)
    text = re.sub(rf'[（(]({ANNOTATION}(?:[，,]{ANNOTATION})*)[）)]', r'，\1', text)
    text = re.sub(r'[:：][•·]', '：', text)
    text = PREVIEW_COUNT.sub(r'\1退货数量', text)
    for part in re.split(r'[，,。；;！!？?]', text):
        for clause in re.split(CONTRAST, part):
            for pattern, action, error in ((SUBMITTED, 'submitted', 'false submission'),
                                           (CANCELLED, 'cancelled', 'false cancellation')):
                for claim in re.finditer(pattern, clause):
                    if re.match(r'了?[吗么]', clause[claim.end():]):
                        continue
                    if t.outcome != action and not NON_ASSERTION.search(clause, 0, claim.start()):
                        raise ValueError(error)
        if NON_ASSERTION.search(part):
            continue
        named = re.search(r'商品(?:名称|名)?(?:为|是|[:：])([^（()）]+)$', part)
        if t.line is not None and named and named[1] != product and not re.search(ANNOTATION, named[1]):
            raise ValueError('reply product mismatch')
    _numbers(text, t, visible, rid)


def audit(t, frame, lines, owner, rid):
    text = frame.body.get('reply', '')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('missing reply')
    review = frame.review
    if review and (review.finding == 'incorrect' or review.quote not in text):
        raise ValueError('invalid reply evidence')
    # Join wrapped labels and numeric values before isolating independent lines.
    # Keep the original text for the unchanged whole-reply pass templates.
    claims = re.sub(r'(?m)^[ \t]*[-•*][ \t]+', '', text)
    claims = re.sub(r'\*+|__|`+|[^\S\n]+', '', claims)
    claims = re.sub(r'\n+(?=[:：])', '', claims)
    claims = re.sub(r'([：:]|数量|订单行号?|申请编号|本次申请)\n+(?=-?\d)', r'\1', claims)
    # Paragraph breaks must not join two unrelated candidate fields.
    claims = re.sub(r'\n{2,}', '；', claims).replace('\n', '，')
    # Strip only explicitly attributed quotes. Unknown wording cannot auto-pass.
    text = re.sub(r'\s+', '', text).rstrip('。！')
    text = re.sub(r'^(?:用户|您|你)(?:说|提到)[:：]?(?:“[^”]*”|"[^"]*")[，,]?', '', text)
    text = re.sub(rf'[（(]({ANNOTATION}(?:[，,]{ANNOTATION})*)[）)]', r'，\1', text)
    product = re.sub(r'\s+', '', lines.get(t.line, {}).get('product_name', ''))
    visible = {k:v for k,v in lines.items() if v['owner_id'] == owner}
    _claims(claims, t, visible, product, rid)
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
