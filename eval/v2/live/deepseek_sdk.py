"""DeepSeek transport boundary. Shared attempts, ledger and execution paths."""
import json
import logging
import re
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime

import httpx

from ..metrics import distribution
from ..replay import require
from ..runner import encode
from .config import digest
from .budget import measurement
from .deepseek import DeepSeek, Simulation, authorize, credential
from .deepseek_price import normalize, period
from .ledger import now
from .models import Client

URL = 'https://api.deepseek.com/chat/completions'
FAKE = 'OFFLINE-' + 'B2-FICTIONAL'
FAILURES = {'insufficient_system_resource','error','content_filter','server_error'}
IDENT = re.compile(r'[A-Za-z0-9_.:/-]{1,160}')


def band(sent,received):
    return period(datetime.fromisoformat(sent),datetime.fromisoformat(received))


def shape(choice):
    # Preserve structural facts, never the untrusted content or tool arguments.
    msg = choice.get('message')
    msg = msg if isinstance(msg,dict) else {}
    calls = msg.get('tool_calls')
    if calls is None:
        calls = []
    valid = isinstance(calls,list) and msg.get('role')=='assistant'
    ids = []
    for call in calls if valid else []:
        fn = call.get('function') if isinstance(call,dict) else None
        if (not isinstance(fn,dict) or call.get('type')!='function'
                or not isinstance(call.get('id'),str) or not IDENT.fullmatch(call['id'])
                or not isinstance(fn.get('name'),str) or not IDENT.fullmatch(fn['name'])
                or not isinstance(fn.get('arguments'),str) or call['id'] in ids):
            valid = False
            break
        ids.append(call['id'])
    text = msg.get('content')
    return dict(present='finish_reason' in choice,valid=valid and (text is None or isinstance(text,str)),
                text=isinstance(text,str) and bool(text.strip()),proposed_ids=ids if valid else [],
                refused=bool(msg.get('refusal')))


def disposition(c,model,reason,facts):
    if model not in (c.model,c.expected_version) or facts['refused'] or reason in FAILURES:
        return 'provider_error'
    if reason=='aborted':
        return 'aborted'
    if reason=='length':
        return 'truncated'
    if facts['present'] and facts['valid']:
        if reason=='stop' and facts['text'] and not facts['proposed_ids']:
            return 'success'
        if reason=='tool_calls' and facts['proposed_ids']:
            return 'success'
    return 'protocol_error'


def check_result(c,x):
    r = x['result']
    require(datetime.fromisoformat(r['received_at']).tzinfo
            and r['provider']==c.provider and r['requested_model']==c.model
            and r['price_version']==c.pricing_version and r['timezone']==c.timezone
            and r['band']==band(x['sent_at'],r['received_at'])
            and distribution([r['latency_ms']])['samples']==1,'supplier identity')
    require(all(v is None or IDENT.fullmatch(v) for v in
                (r['request_id'],r['response_model'],r['version'],r['finish_reason'])),
            'supplier metadata')
    if r['category'] in ('error','limited','timeout','disconnect','cancelled'):
        require(r['tool_ids']==[] and all(r[k] is None for k in
                ('usage','response_model','version','finish_reason','shape')),'failed supplier response')
        return
    facts = r['shape']
    ids = facts['proposed_ids']
    require(all(type(facts[k]) is bool for k in ('present','valid','text','refused'))
            and (facts['present'] or r['finish_reason'] is None)
            and isinstance(ids,list) and all(IDENT.fullmatch(i) for i in ids)
            and len(set(ids))==len(ids),'supplier structure')
    expected = disposition(c,r['response_model'],r['finish_reason'],facts)
    require(r['category']==expected and r['tool_ids']==(ids if expected=='success' else []),
            'supplier termination')
    u = r['usage']
    require(r['response_model'] and (u is None or encode(normalize(u['reported']))==encode(u)),
            'supplier usage')


class Adapter(Client):
    provider = 'deepseek'

    def extras(self):
        return dict(thinking={'type':'disabled'},stream=False)

    def guard(self,request):
        self.request_id = None
        x = self.current
        if (str(request.url)!=URL or request.method!='POST' or request.headers['host']!='api.deepseek.com'
                or digest(json.loads(request.content))!=x['params']['body_hash']):
            raise ValueError('invalid transport envelope')
        actual = measurement(self.c,json.loads(request.content))
        if any(x['params'][k]!=v for k,v in actual.items()):
            raise ValueError('changed estimate')
        if type(self.c) is DeepSeek:
            if self.book.plan!=authorize(self.c,*self.approval):
                raise ValueError('stale authorization')
        self.book.send(x)

    async def async_guard(self,request):
        self.guard(request)

    def capture_id(self,response):
        rid = response.headers.get('x-request-id')
        if rid and IDENT.fullmatch(rid) and self.key not in rid and 'authorization' not in rid.lower():
            self.request_id = rid

    async def async_capture_id(self,response):
        self.capture_id(response)

    def finalize(self,result):
        stamp = self.book.stamp() if hasattr(self.book,'stamp') else now()
        result.setdefault('shape',None)
        result['request_id'] = self.request_id
        result.update(provider=self.c.provider,requested_model=self.model,received_at=stamp,
                      price_version=self.c.pricing_version,timezone=self.c.timezone,
                      band=band(self.current['sent_at'],stamp))

    def options(self,body,seconds):
        return dict(messages=body['messages'],tools=body['tools'],model=self.model,
                    temperature=self.c.temperature,max_tokens=self.c.max_output_tokens,
                    stream=False,extra_body={'thinking':body['thinking']},timeout=seconds)

    def decode(self,raw,result):
        data = raw.http_response.json()
        if ('error' in data or len(data['choices'])!=1 or not data.get('model')
                or self.key in encode(data) or 'authorization' in encode(data).lower()):
            raise ValueError('unsafe response')
        usage = normalize(data.get('usage'))
        choice = data['choices'][0]
        facts = shape(choice)
        reason = choice.get('finish_reason')
        if not isinstance(reason,str) or not IDENT.fullmatch(reason):
            reason = None
        model,version = data['model'],data.get('system_fingerprint')
        if not IDENT.fullmatch(model) or (version is not None and not IDENT.fullmatch(version)):
            raise ValueError('invalid metadata')
        category = disposition(self.c,model,reason,facts)
        if category!='success':
            result.update(category=category,response_model=model,version=version,
                          finish_reason=reason,usage=usage,shape=facts)
            raise ValueError('provider did not complete')
        value = self.normalize(raw.parse(),result)
        result.update(usage=usage,shape=facts)
        value['usage'] = usage or {}
        return value

    def chat(self,messages,tools,timeout):
        with self.attempt(messages,tools,timeout) as (body,seconds,result):
            raw = self.sdk.chat.completions.with_raw_response.create(**self.options(body,seconds))
            return self.decode(raw,result)


class Native(Adapter):
    async def chat(self,messages,tools,timeout):
        with self.attempt(messages,tools,timeout) as (body,seconds,result):
            raw = await self.sdk.chat.completions.with_raw_response.create(**self.options(body,seconds))
            return self.decode(raw,result)


@contextmanager
def quiet_sdk():
    # SDK debug logs may include request JSON or status exception bodies.
    loggers = [logging.getLogger(name) for name in ('openai._base_client','openai._response',
               'openai._legacy_response','httpx','httpcore.http11','httpcore.connection',
               'httpcore.http2','httpcore.proxy')]
    previous = {logger:logger.disabled for logger in loggers}
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger,disabled in previous.items():
            logger.disabled = disabled


def provider(*,handler=None,approval=None):
    @asynccontextmanager
    async def connect(meter,mode):
        import openai
        native = mode=='http_agent'
        adapter = (Native if native else Adapter)(meter,None)
        adapter.sdk_errors = openai
        c = adapter.c
        from .batch_plan import BatchConfig
        if type(c) is BatchConfig:
            from .batch import BatchLedger
            if type(meter.book) is not BatchLedger:
                raise ValueError('batch ledger required')
            meter.book.authorized()
            if meter.book.mock and handler is not None:
                transport,key = httpx.MockTransport(handler),FAKE
            elif not meter.book.mock and handler is None:
                transport,key = None,credential()
            else:
                raise ValueError('batch transport mismatch')
        elif handler is not None and type(c) is Simulation:
            transport,key = httpx.MockTransport(handler),FAKE
        else:
            raise ValueError('transport not authorized')
        adapter.key = key
        opts = dict(api_key=key,base_url=c.base_url,max_retries=0,organization='',project='')
        http = dict(transport=transport,follow_redirects=False,trust_env=False,verify=True,
                    event_hooks={'request':[adapter.async_guard if native else adapter.guard],
                                 'response':[adapter.async_capture_id if native else adapter.capture_id]})
        with quiet_sdk():
            if native:
                async with httpx.AsyncClient(**http) as client:
                    adapter.sdk = openai.AsyncOpenAI(http_client=client,**opts)
                    yield adapter
            else:
                with httpx.Client(**http) as client:
                    adapter.sdk = openai.OpenAI(http_client=client,**opts)
                    yield adapter
    return connect
