"""Small stateless rule model. Its only inputs are the public chat arguments."""
import json
import re

NUMBERS = dict(zip('零一二三四五六七八九两', [*range(10), 2]))


def decide(messages, tools, timeout):
    allowed = {t['function']['name'] for t in tools}

    def call(name, **args):
        if name not in allowed:
            return {'text':'当前无法执行此操作。'}
        return {'tool_calls':[dict(id=f'call-{len(messages)}', name=name, arguments=args,
                                   arguments_raw=json.dumps(args))]}

    last = messages[-1]
    if last['role'] == 'user':
        if last['content'].strip() == '确认提交':
            return call('submit_return_request')
        return call('query_orders')

    result = json.loads(last['content'])
    if not result['ok']:
        return {'text':result['error']['message']}
    data = result['data']
    if not isinstance(data, list):
        if 'request_id' in data:
            return {'text':f"提交成功，申请编号 {data['request_id']}。"}
        if 'plan' in data:
            plan = data['plan']
            return {'text':f"已生成退货预览，订单行 {plan['order_line_id']}，数量：{plan['quantity']}。"}
        return {'text':'请补充退货信息。'}

    # Reconstruct only from visible user utterances. No future events or fixture state.
    lid = order = qty = None
    for msg in messages:
        if msg['role'] != 'user':
            continue
        text = re.sub(r'\s+', '', msg['content'])
        if text in ('确认提交','取消'):
            lid = order = qty = None
            continue
        match = re.search(r'订单(行)?号?[:：]?(\d+)', text)
        if match:
            lid, order = (int(match[2]), None) if match[1] else (None, int(match[2]))
        amounts = re.findall(r'(\d+|[零一二三四五六七八九两])[件个条张把顶双]', text)
        if amounts:
            n = amounts[-1]
            qty = int(n) if n.isdecimal() else NUMBERS[n]
        named = [r for r in data if re.sub(r'\s+', '', r['product_name']) in text
                 and (order is None or r['order_id'] == order)]
        if not (match and match[1]) and len(named) == 1:
            lid = named[0]['order_line_id']
    if lid is None and order is not None:
        rows = [r for r in data if r['order_id'] == order]
        if not rows:
            return {'text':'没有找到该订单。'}
        if len(rows) == 1:
            lid = rows[0]['order_line_id']
    if lid is None:
        return {'text':'请提供具体订单行号。'}
    if qty is None:
        return {'text':'请提供退货数量。'}
    return call('preview_return_request', order_line_id=lid, quantity=qty)


class OfflineModel:
    def chat(self, messages, tools, timeout):
        return decide(messages, tools, timeout)


class AsyncOfflineModel:
    async def chat(self, messages, tools, timeout):
        return decide(messages, tools, timeout)
