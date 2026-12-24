"""Real SDK serialization, in-memory fictional service. No credential resolver."""
import asyncio
import json
import time
from contextlib import asynccontextmanager, contextmanager
from uuid import uuid4

import httpx

from return_agent.llm import LLMError, _normalize
from ..offline_model import decide
from ..telemetry import Recorder
from .budget import BudgetStop, admit, measurement
from .config import digest

FAKE = 'B1-FICTIONAL-DO-NOT-USE'


class Meter(Recorder):
    def __init__(self, book):
        row = book.row
        super().__init__(book.data['run_id'],row['case_id'],row['mode'])
        self.book = book
        self.denied = None

    def record(self,kind,call,result,error,duration):
        if kind=='model' and isinstance(error,BudgetStop):
            self.denied = str(error)
            return  # no dispatch, hence no model event
        super().record(kind,call,result,error,duration)
        if kind=='model':
            x = self.book.calls[-1]
            event = self.events[-1]
            event['request_attempt_id'] = x['id']
            if self.book.c.provider=='deepseek' and x['result']:
                r = x['result']
                event.update(termination=r['category'],finish_reason=r['finish_reason'],
                             response_shape_hash=digest(r['shape']))
                for key in ('prompt_tokens','completion_tokens','total_tokens','cached_tokens','reasoning_tokens'):
                    event[key] = (r['usage'] or {}).get(key)

    @contextmanager
    def span(self,kind,agent=None,call=None):
        if kind in ('tool','server_tool') and self.book.gate:
            self.book.gate.before_tool()
        if kind=='agent':
            agent.max_llm_retries = self.book.c.agent_max_retries
        if kind=='model':
            if self.book.gate:
                self.book.gate.before_model()
            try:
                admit(self.book.c,self.book.calls)
            except BudgetStop as exc:
                self.denied = str(exc)
                raise
        with super().span(kind,agent,call) as value:
            yield value


def scenario(script,number):
    if script=='retry':
        return 'limited' if number==1 else 'normal'
    if script=='reference':
        return 'timeout' if number==3 else 'normal'
    return script


def mock_usage(script,number):
    kind = scenario(script,number)
    if kind=='missing':
        return None
    if kind=='partial':
        return dict(prompt_tokens=100,completion_tokens=None)
    p = 200 if script=='reference' and number==2 else 100
    return dict(prompt_tokens=p,completion_tokens=50,total_tokens=p+50,
                cached_tokens=int(kind=='special'),reasoning_tokens=0)


def respond(request,body,script,number):
    kind = scenario(script,number)
    if kind=='timeout':
        raise httpx.ReadTimeout(FAKE,request=request)
    if kind=='disconnect':
        raise httpx.ReadError(FAKE,request=request)
    if kind=='cancel':
        raise asyncio.CancelledError()
    if kind in ('limited','error'):
        return httpx.Response(429 if kind=='limited' else 500,json={'error':{'message':FAKE}})
    answer = decide(body['messages'],body['tools'],None)
    if kind=='text':
        answer = {'text':'请补充信息。'}
    if kind=='invalid' and body['messages'][-1]['role']=='user':
        answer = dict(tool_calls=[dict(id='bad',name='query_orders',arguments_raw='[]')])
    calls = [dict(id=t['id'],type='function',function=dict(name=t['name'],arguments=t['arguments_raw']))
             for t in answer.get('tool_calls',[])]
    msg = dict(role='assistant',content=answer.get('text'),tool_calls=calls)
    choice = dict(index=0,message=msg,finish_reason='tool_calls' if calls else 'stop')
    return httpx.Response(200,headers={'x-request-id':f'mock-{number}'},json=dict(
        id=f'sim-{number}',object='chat.completion',created=0,model=body['model'],
        system_fingerprint='synthetic-v1',choices=[choice],usage=mock_usage(script,number)))


class Client:
    def __init__(self,meter,sdk):
        self.meter,self.sdk = meter,sdk
        self.book = meter.book
        self.c = self.book.c
        self.model = self.c.model

    def transport(self,request):
        body = json.loads(request.content)
        x = self.current
        if (str(request.url)!=self.c.base_url+'/chat/completions' or request.method!='POST'
                or digest(body)!=x['params']['body_hash'] or body['max_tokens']!=self.c.max_output_tokens
                or body['model']!=self.model or body['temperature']!=self.c.temperature):
            raise ValueError('unexpected SDK envelope')
        # Synthetic service charges one padded input block. Whole serialized
        # requests must fit, including system, tools, history and tool output.
        if len(request.content)>self.c.max_input_tokens*256:
            raise ValueError('mock envelope too large')
        self.book.send(x)
        number = sum(a['sent_at'] is not None for a in self.book.calls)
        return respond(request,body,self.book.plan['script'],number)

    def extras(self):
        return {}

    def finalize(self,result):
        pass

    @contextmanager
    def attempt(self,messages,tools,timeout):
        r = self.meter
        body = dict(messages=messages,tools=tools,model=self.model,temperature=self.c.temperature,
                    max_tokens=self.c.max_output_tokens,**self.extras())
        seconds = min(timeout,self.c.request_timeout)
        params = dict(model=self.model,provider=self.c.provider,temperature=self.c.temperature,
                      max_tokens=self.c.max_output_tokens,timeout=seconds,max_retries=0,
                      body_hash=digest(body),prompt_hash=digest(messages[0]),tools_hash=digest(tools),
                      message_count=len(messages),**self.extras(),**measurement(self.c,body))
        n = r.attempt+1 if r.step==r.agent._step else 1
        fields = dict(step=r.agent._step,frame_index=r.index,attempt_index=n,params=params)
        try:
            self.current = x = self.book.reserve(uuid4().hex,fields)
        except BudgetStop:
            self.book.row['denied_params'] = params
            raise
        result = dict(category='error',usage=None,request_id=None,response_model=None,
                      version=None,finish_reason=None,tool_ids=[])
        start = time.monotonic()
        try:
            yield body,seconds,result
        except asyncio.CancelledError:
            result['category']='cancelled'
            raise
        except self.sdk_errors.RateLimitError:
            result['category']='limited'
            raise LLMError('provider limit') from None
        except self.sdk_errors.APITimeoutError:
            result['category']='timeout'
            raise TimeoutError('provider timeout') from None
        except self.sdk_errors.APIConnectionError:
            result['category']='disconnect'
            raise ConnectionError('provider disconnect') from None
        except self.sdk_errors.OpenAIError:
            raise RuntimeError('provider failure') from None
        except Exception:
            if self.c.provider!='deepseek':
                raise
            raise RuntimeError('invalid provider response') from None
        finally:
            result['latency_ms']=(time.monotonic()-start)*1000
            if x['status']=='sent' and self.book.crash!='sent':
                self.finalize(result)
                self.book.settle(x['id'],result)
            elif x['status']=='reserved' and not self.book.broken:
                # A transport guard or SDK serialization failed before dispatch.
                # Keep the last durable reservation recoverable. The adapter
                # catches SDK exceptions, so latch the failure until run exits.
                self.book.broken = True

    def normalize(self,response,result):
        value = _normalize(response)
        result.update(category='success',usage=value['usage'] if response.usage else None,
                      request_id=response._request_id,response_model=response.model,
                      version=response.system_fingerprint,finish_reason=value['finish_reason'],
                      tool_ids=[t['id'] for t in value['tool_calls']])
        return value

    def chat(self,messages,tools,timeout):
        with self.attempt(messages,tools,timeout) as (body,seconds,result):
            return self.normalize(self.sdk.chat.completions.create(**body,timeout=seconds),result)


class AsyncClient(Client):
    async def chat(self,messages,tools,timeout):
        with self.attempt(messages,tools,timeout) as (body,seconds,result):
            reply = await self.sdk.chat.completions.create(**body,timeout=seconds)
            return self.normalize(reply,result)


@asynccontextmanager
async def model(meter,mode):
    if mode=='fixed_flow':
        yield None
        return
    import openai
    native = mode=='http_agent'
    adapter = (AsyncClient if native else Client)(meter,None)
    adapter.sdk_errors = openai
    transport = httpx.MockTransport(adapter.transport)
    options = dict(api_key=FAKE,base_url=adapter.c.base_url,max_retries=0,
                   organization='fictional',project='fictional')
    if native:
        async with httpx.AsyncClient(transport=transport,trust_env=False) as client:
            adapter.sdk = openai.AsyncOpenAI(http_client=client,**options)
            yield adapter
    else:
        with httpx.Client(transport=transport,trust_env=False) as client:
            adapter.sdk = openai.OpenAI(http_client=client,**options)
            yield adapter
