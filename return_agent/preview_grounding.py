"""HTTP preview evidence, derived only from user turns and owner-scoped rows."""
import json
import re
import unicodedata

from . import store

IDENTIFIER = re.compile(r"(订单行|行号|订单|单号|行)(?:编号|号码|号|ID)?[是为:#]*([a-z0-9_.-]+)", re.I)
NUMBER = r"[0-9]+|[零一二两三四五六七八九十]+"
UNIT = r"[件个条张把顶双盏根幅份本只套盒袋支台对包枚块瓶箱副]"
AMOUNT = re.compile(rf"({NUMBER})({UNIT})")
PART = re.compile(r"部分|一些|若干|没送|未送|不用的|不需要的|一半|一批|少量|一点|剩下的|多少|几")
ALL = re.compile(r"全部|全退|全都|都退|都要退|全要退|整单")
EXCLUDE = re.compile(r"不动|不要退|不退|不要|排除|除去|除了|保留|留下|留着|别退")
SWITCH = re.compile(r"换|另外|改退|改为|改成")
ITEM = "请核对完整订单号并明确要退的商品规格或订单行号。"
QUANTITY = "请明确本次要退的具体数量。"


def user_turns(messages):
    turns = []
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] != "user":
            continue
        if message.get("name") == "cancel" and len(turns) == 1 and re.search(
                "重开|重新申请|重新预览", turns[0]):
            # The service alone records cancel. Reuse only an explicit line
            # from the immediately preceding request, never its credential.
            for prior in reversed(messages[:index]):
                if prior["role"] == "user":
                    if not prior.get("name") and any(
                            "行" in label for label, _ in IDENTIFIER.findall(_compact(prior["content"]))):
                        turns.append(prior["content"])
                    break
            break
        if message.get("name") or message["content"] in ("取消", "确认提交"):
            break
        turns.append(message["content"])
        if len(turns) == 4:
            break
    return tuple(reversed(turns))


def _number(s):
    if s.isdecimal():
        return int(s)
    if len(s) == 1:
        return "零一二三四五六七八九十".index(s.replace("两", "二"))
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", s):
        tens, units = s.split("十")
        return 10 * _number(tens or "一") + _number(units or "零")
    return None


def _compact(text):
    return "".join(unicodedata.normalize("NFKC", text).lower().split())


def _attributes(text, names, unmatched=None):
    """Intersect literal product fragments, never rank candidates by order."""
    selected = set(names)
    found = False
    for part in re.split(r"[,。;、!?]|(?=不要|不退|不动|除了|排除|别退)", text):
        negative = EXCLUDE.search(part)
        part = EXCLUDE.sub("", part)
        matches = set(names)
        hit = False
        pos = 0
        while pos < len(part):
            # Extend only while a literal prefix still occurs in the catalog.
            keys = set(names)
            length = 0
            for n in range(2, len(part) - pos + 1):
                word = part[pos:pos+n]
                narrowed = {k for k in keys if word in names[k]}
                if not narrowed:
                    break
                keys, length = narrowed, n
            if not length:
                # Short attribute answers may reverse adjective and noun.
                pair = part[pos:pos+2]
                if len(pair) == 2 and pair[1] in "长短大小宽窄厚薄":
                    keys = {k for k in names if pair[::-1] in names[k]}
                    if keys:
                        length = 2
            if length:
                matches &= keys
                hit = True
            elif unmatched is not None:
                unmatched.append(part[pos])
            pos += length or 1
        if hit:
            found = True
            if negative:
                selected -= matches
            else:
                selected &= matches
    return selected if found else None


def _quantity(text, prior):
    if re.search(r"[-−.]\d|不想退|(?:别退|不退|不要退)(?:[0-9一二三四五六七八九十两]|[,。]|$)", text):
        return "unknown"
    if "减半" in text:
        if isinstance(prior, int) and prior % 2 == 0 and not re.search("购买|可退|剩余|预占", text):
            return prior // 2
        return "unknown"
    delta = re.fullmatch(rf"(?:再)?(多|少)退({NUMBER}){UNIT}[。!]?", text)
    if delta:
        change = _number(delta[2])
        if isinstance(prior, int) and change is not None:
            return prior + (change if delta[1] == "多" else -change)
        return "unknown"
    if re.search("照旧|不变", text) and not AMOUNT.search(text):
        return prior if prior is not None else "unknown"
    amounts = []
    for match in AMOUNT.finditer(text):
        prefix = text[:match.start()]
        if re.search(r"(购买|买|预占|占用|剩余|可退|送出|送出去|留)(了|数量|有|为|是|:)*$", prefix):
            continue
        amounts.append(_number(match[1]))
    if len(amounts) == 2 and re.search("共|合计", text):
        pair = re.search(rf"({NUMBER})对", text)
        if pair and amounts[0] and _number(pair[1]) == amounts[0] and amounts[1] == 2 * amounts[0]:
            return amounts[1]
    if PART.search(text) or len(amounts) > 1:
        return "unknown"
    if amounts:
        return amounts[0] if amounts[0] is not None else "unknown"
    bare = re.fullmatch(rf"(?:退|改成|(?:退货)?数量[:为]?)?({NUMBER})[。!]?", text.strip(" ,"))
    if bare:
        return _number(bare[1])
    if ALL.search(text):
        return "all"
    return None


def _subset(previous, text, row):
    """A stated total and distributed count can resolve an earlier remainder."""
    amounts = list(AMOUNT.finditer(text))
    if (not re.search("没送|未送", previous) or len(amounts) != 2
            or amounts[0][2] != amounts[1][2]):
        return None
    between = text[amounts[0].end():amounts[1].start()]
    if not re.fullmatch(r"[中里,]*(?:已|已经)?送出(?:去)?了?", between):
        return None
    total, used = (_number(m[1]) for m in amounts)
    if total == row["purchased_qty"] and used is not None and 0 <= used <= total:
        return total - used
    return None


def _selection(text, lines, names):
    ids = IDENTIFIER.findall(text)
    rest = IDENTIFIER.sub(" ", text)
    trailing = re.search(r"([0-9]+)(?:这单|号订单)", rest)
    if trailing:
        ids.append(("订单", trailing[1]))
        rest = rest.replace(trailing[0], " ")
    attributes = _attributes(AMOUNT.sub(" ", rest), names)
    candidates = set(lines)
    for label, value in ids:
        field = "order_line_id" if "行" in label else "order_id"
        candidates &= {key for key, row in lines.items() if str(row[field]) == value}
    if attributes is not None:
        candidates &= attributes
    return candidates, bool(ids), attributes is not None, rest.strip()


# A target or a stock count alone says nothing about intent to act.
NO_INTENT = "请先明确是否需要办理退货预览。"
STOP = "已停止本次处理。需要重新申请时请明确告知。"
RESTRICT = re.compile(
    r"没(?:有)?(?:要求|让|说要|申请)|(?:不|勿)(?:做|进行|执行)(?:任何)?操作|撤销|"
    r"撤回|取消|放弃|作罢|算了|暂缓|暂停|稍后|暂时?不|先不|不再|等我|先等|别急|再办|"
    r"考虑|没(?:有)?(?:决定|确定)|还没想好|不办|不退(?:货|了)|不按行号|"
    r"(?:别|不要|不用|不需要|不想|不打算|无需|禁止|停止|不能|不可以)"
    r"(?:再|继续|帮我|给我|办理)?(?:退|生成|创建|做预览|出预览|预览|处理|操作|申请|办)|"
    r"(?:不退|别退|不要)(?:[。!,]|$)")
INQUIRY = re.compile(
    r"[?]|吗|能不能|行不行|要不要|多久|多长时间|几天|什么|如何|请问|政策|规则|流程|"
    rf"条件|详情|价格|运费|咨询|是否|怎么|多少钱|[能可]否|(?:可以|能|可)退(?:{NUMBER})|"
    r"查看|查询|(?:只|仅)看|退货(?:状态|记录|进度)|支持退|物流|快递")
RESTORE = re.compile(r"(?:请)?(?:恢复|还原|回到)(?:到)?(?:最初|最早|最?开始|原来|第一次)的?(?:数量|件数|份数)[。!]?")
ORDER_RELATION = re.compile(r"(?:跟|和|与)(.+?)(?:同单|同一(?:个|笔)?订单)")
RETAIN = re.compile(rf"(?:保留|留下|留)({NUMBER}){UNIT}")


def _first_quantity(db, owner, sid, line_id, now):
    """Walk actual published receipts, ending at the current active preview."""
    if not sid:
        return None
    active = db.execute(
        "SELECT preview_id FROM previews WHERE owner_id=? AND session_id=? "
        "AND order_line_id=? AND status='active' AND expires_at>?",
        (owner, sid, line_id, now.isoformat())).fetchone()
    if not active:
        return None
    # Expired, cancelled, invalid or consumed plans end the revision chain.
    revisions = dict(db.execute(
        "SELECT preview_id, quantity FROM previews WHERE owner_id=? AND session_id=? "
        "AND order_line_id=? AND status IN ('active','superseded')", (owner, sid, line_id)))
    # Receipt versions reflect publication order even when a failed key is retried.
    receipts = db.execute(
        "SELECT response_json FROM operations WHERE session_id=? AND status='succeeded'", (sid,))
    published = sorted((json.loads(r[0]) for r in receipts), key=lambda r: r["version"], reverse=True)
    first = None
    for receipt in published:
        plan = receipt.get("preview")
        if not plan or plan["order_line_id"] != line_id:
            break
        if first is None and plan["preview_id"] != active[0]:
            return None
        if revisions.get(plan["preview_id"]) != plan["quantity"]:
            break
        first = plan["quantity"]
    return first


def check(db, owner, sid, turns, line_id, quantity, clock):
    """Run both on the tool read and inside the publication transaction."""
    if turns and RESTORE.fullmatch(_compact(turns[-1])):
        first = _first_quantity(db, owner, sid, line_id, clock())
        return None if first == quantity else QUANTITY
    return clarification(turns, store.preview_candidates(db, owner), line_id, quantity)


def _delivery_choice(text, scope, lines):
    if not any(word in text for word in ("收货", "签收", "收到")):
        return None
    early, late = "早" in text, "晚" in text
    if not early and not late:
        return None
    days = {k: lines[k].get("days_since_delivery") for k in scope}
    if (early == late or not days or any(lines[k].get("status") != 1 or
            type(d) is not int or d < 0 for k, d in days.items())):
        return set()
    limit = (max if early else min)(days.values())
    return {k for k, d in days.items() if d == limit}


def _related(text, scope, lines, names):
    anchor = ORDER_RELATION.search(text)
    if not anchor:
        return None
    references = {k for k, name in names.items() if name == anchor[1]}
    orders = {lines[k]["order_id"] for k in references}
    if len(orders) != 1:
        return set()
    return {k for k in scope - references if lines[k]["order_id"] in orders}


# An action needs an imperative, a stated wish, or a return verb with an
# object/count. A mention of a preview or return in isolation is insufficient.
REQUEST = re.compile(
    rf"(?:想|要|帮我|给我|申请|办理|重新|只|都|全部?|改|先|就)退|不想要了|"
    rf"(?:生成|创建|重新)(?:退货)?预览|退货数量[:为]?({NUMBER})|"
    rf"退(?:掉|订单|行号|{NUMBER})|(?:^|[,。;!]|[0-9])退(?!货|款).")
CHOICE = re.compile(
    r"(?:(订单行号|行号|订单号)(?:可靠|正确|没错),)?(?:请)?(?:就)?"
    r"(?:按(订单行号|行号|订单号)(?:退货?|办理)|以(订单行号|行号|订单号)为准)[。!]?")
REFERENCE = re.compile(r"(?:按|以)(?:订单行号|行号|订单号)")


def _operation(text, names):
    # Move only catalog-backed exclusions to prefix form. A bare veto
    # cannot be converted into a filter by a subsequent tool argument.
    parts = re.split("[,;。]", text)
    for i, part in enumerate(parts):
        if part.endswith("不退") and _attributes(part[:-2], names):
            parts[i] = "不退" + part[:-2]
    text = ",".join(parts).rstrip(",")
    if RESTRICT.search(text):
        return text, "stop"
    if INQUIRY.search(text):
        return text, "inquiry"
    if re.search(r"""[“”‘’"']|假如|如果|之前|举例|没说|并非|不是要""", text):
        return text, "conflict"
    if REFERENCE.search(text):
        if CHOICE.fullmatch(text):
            return text, "choice"
        # A replacement must be a self-contained request. Never carry an
        # old exception or quantity into a newly supplied identifier.
        prefix, _, replacement = text.partition(",")
        choice = CHOICE.fullmatch(prefix)
        identifier = IDENTIFIER.match(replacement)
        if (choice and identifier and ("行" in prefix) == ("行" in identifier[1])
                and not REFERENCE.search(replacement) and REQUEST.search(replacement)):
            return replacement, "request"
        return text, "conflict"
    return text, "request" if REQUEST.search(EXCLUDE.sub("", text)) else "unknown"


def _correct_identifier(text, previous, lines, names):
    # Only the immediately preceding pair may lose one constraint. Keep
    # its product evidence and intersect with the current owner's rows.
    preamble, by, preferred = CHOICE.fullmatch(text).groups()
    use_line = "行" in (by or preferred)
    ids = IDENTIFIER.findall(previous)
    if (preamble and ("行" in preamble) != use_line) or len(ids) != 2 or (
            sum("行" in label for label, _ in ids) != 1):
        return set()

    def retain(match):
        return match[0] if ("行" in match[1]) == use_line else " "

    return _selection(IDENTIFIER.sub(retain, previous), lines, names)[0]


def _answer(rest, names, target, quantity, pending):
    """A mention is not an answer. Account for the entire remaining utterance."""
    if not target and quantity is None:
        return False
    if not pending and not re.search("改为|改成|换|重新申请|重开|减半|照旧", rest):
        return False
    if not target and re.fullmatch(rf"(?:数量[:为]?)?(?:{NUMBER})[。!]?", rest):
        return True
    # Strip only evidence already understood by the existing selector.
    remaining = []
    _attributes(AMOUNT.sub(" ", rest), names, remaining)
    words = "".join(remaining).replace(" ", "")
    if target and re.fullmatch(r"(?:查到了|是|就?选|也|换成?|改为|改成)?(?:手|用)?(?:的|那种|款|的那件)?", words):
        return True
    return quantity is not None and bool(re.fullmatch(
        r"(?:再加)?(?:改成|改为|数量:?|就行)?|(?:还是)?(?:重新申请|重开申请)?数量减半|"
        r"(?:(?:重新核对|按(?:现在|最新)的?)库存(?:再查一次)?)?数量照旧", words))


def clarification(turns, rows, line_id, quantity):
    lines = {row["order_line_id"]: row for row in rows}
    names = {key: _compact(row["product_name"]) for key, row in lines.items()}
    scope = set(lines)
    amount = None
    previous = ""
    bound = intent = False
    for user in turns:
        missing_target = not bound or len(scope) != 1
        text, operation = _operation(_compact(user), names)
        if operation in ("stop", "inquiry", "conflict"):
            scope, amount, previous = set(lines), None, ""
            bound = intent = False
            continue
        requested = operation == "request"
        if RESTORE.search(text):
            # Restoring a count requires the current receipt chain in check().
            scope, amount, previous = set(), None, ""
            bound = intent = False
            continue
        candidates, identified, described, rest = _selection(text, lines, names)
        relation = None
        if intent and (missing_target or operation == "choice"):
            if operation == "choice":
                relation = _correct_identifier(text, previous, lines, names)
            if relation is None and bound:
                relation = _related(text, scope, lines, names)
            if relation is None and (bound or len(set(names.values())) == 1):
                relation = _delivery_choice(text, scope, lines)
        if relation is not None:
            # Relations select among existing candidates. Never trust a model's
            # choice, or relax a simultaneous explicit identifier.
            scope = relation if not identified else relation & candidates
            if AMOUNT.search(rest) or ALL.search(rest) or PART.search(rest):
                amount = _quantity(rest, None)
            bound = True
            previous = text
            continue

        target = identified or described
        new_amount = _quantity(rest, amount if not target else None)
        remainder = None
        if previous and len(scope) == 1 and not target:
            remainder = _subset(previous, text, lines[next(iter(scope))])
            if remainder is not None:
                new_amount = remainder
        if intent and not requested and remainder is None:
            pending = (missing_target or amount == "unknown" or
                       (amount is None and lines[next(iter(scope))]["purchased_qty"] != 1))
            changed = target and bound and scope and scope.isdisjoint(candidates)
            if ((changed and not SWITCH.search(text)) or
                    not _answer(rest, names, target, new_amount, pending)):
                # Keep the clarification specific, but never carry authorization
                # across an unrelated or unrecognized answer.
                if missing_target and (target or new_amount is not None):
                    operation = "unresolved"
                scope, amount, previous = set(lines), None, ""
                bound = intent = False
                continue
        keep = RETAIN.search(rest)
        if keep and re.search("其余|余下|剩下", rest) and "退" in rest:
            explicit_balance = re.search("可退|能退", rest) and len(AMOUNT.findall(rest)) == 1
            new_amount = ("balance", _number(keep[1])) if explicit_balance else "unknown"
        fresh = target and (SWITCH.search(text) or (requested and not EXCLUDE.search(text)))
        if fresh or not previous:
            scope, amount, bound = candidates, None, target
        elif target:
            bound = True
            if identified and not scope.intersection(candidates):
                scope, amount = candidates, None
            else:
                scope &= candidates
        if new_amount is not None:
            amount = new_amount
        if requested:
            intent = True
        if not target and not requested and (new_amount is None or "换" in text):
            scope, amount, previous = set(lines), None, ""
            bound = intent = False
        else:
            previous = text

    if not intent:
        if turns and operation == "unresolved":
            return ITEM
        return STOP if turns and operation == "stop" else NO_INTENT
    if not previous or not bound or scope != {line_id}:
        return ITEM
    row = lines[line_id]
    available = row["purchased_qty"] - row["reserved_qty"]
    if amount == "all":
        amount = available
    if isinstance(amount, tuple):
        amount = available - amount[1] if amount[1] is not None else "unknown"
    if amount is None and row["purchased_qty"] == 1:
        amount = 1
    return None if amount == quantity else QUANTITY


# A denial has no owner-visible catalog row to disambiguate the user's
# words. Require a literal line and count, never infer them from the model.
OTHER_ACCOUNT = re.compile(r"(?:另一个|其他|其它|别人|他人|另一)(?:的)?(?:账号|账户|用户)")
_LINE = re.compile(r"(?:订单行号?|行号|行)[:为是]?([1-9][0-9]{0,18})|([1-9][0-9]{0,18})(?:这|那)?一?行")
_ACTION = r"(?:请)?(?:帮我|给我|我要|我想|想|要|申请|办理|改)?退(?:货)?"


def mentions_other_account(text):
    return bool(OTHER_ACCOUNT.search(_compact(text)))


def explicit_return(turns):
    """Only self-contained requests or adjacent, complementary short answers."""
    if not turns:
        return None
    text = _compact(turns[-1]).strip("。,!")
    if len(turns) > 1:
        prior = _compact(turns[-2]).strip("。,!")
        if ((_LINE.fullmatch(text) and re.fullmatch(rf"{_ACTION}(?:{NUMBER}){UNIT}", prior))
                or (AMOUNT.fullmatch(text) and
                    (re.fullmatch(rf"{_ACTION}(?:{_LINE.pattern})", prior)
                     or re.fullmatch(rf"(?:{_LINE.pattern}){_ACTION}", prior)))):
            text = prior + "," + text
    text = OTHER_ACCOUNT.sub("O", text)
    line = _LINE.search(text)
    amount = AMOUNT.search(text)
    if not line or not amount or len(amount[1]) > 19 or RESTRICT.search(text) or INQUIRY.search(text):
        return None
    # Match the entire request, leaving no space for extra references,
    # exclusions, quotations, conditions, or an unrelated purchased count.
    shape = _LINE.sub("L", AMOUNT.sub("Q", text))
    target = r"(?:换成|改成)?(?:O的?)?L"
    if not re.fullmatch(rf"(?:{target},?{_ACTION},?Q|{_ACTION}{target}的?,?Q|{_ACTION}Q,?{target})", shape):
        return None
    key = int(line[1] or line[2])
    qty = _number(amount[1])
    if key <= 2**63 - 1 and qty and qty <= 2**63 - 1:
        return key, qty
