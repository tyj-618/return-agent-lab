"""Single SDK dispatch. Only an explicitly injected MockTransport is provisioned."""
import base64
import json
from contextlib import contextmanager
import ssl

import httpx
import openai
from openai.types.chat import ChatCompletion

from paired.core import require, digest
from paired_live.provider import parse, strict_json, URL
from paired_live.plan import body
from eval.v2.live.deepseek_price import quote, period, cost, normalize
from .authorization import instant

TIMEOUT = httpx.Timeout(connect=10, read=10, write=10, pool=10)


# No production roots are shipped. Enrollment needs a separately reviewed
# external controller deployment, not a CLI option or a path in a plan.
_DEPLOYMENTS = ()


def production(grant):
    import subprocess
    from pathlib import Path
    from .authorization import candidate, verify
    from .registry import journal
    require(len(_DEPLOYMENTS)==1, 'paid trust root not provisioned')
    dep, = _DEPLOYMENTS
    require(dep.identity['mode']=='production', 'simulation controller')
    root = Path(__file__).resolve().parents[1]
    def git(*args):
        return subprocess.check_output(['git',*args],cwd=root).decode().strip()
    require(git('rev-parse','HEAD','HEAD^{tree}').split()==[dep.commit,dep.tree]
            and not git('status','--porcelain','--untracked-files=no'), 'deployment drift')
    p = candidate(grant['claims']['scope'])
    require(dep.seals[p['scope']]==p['plan_hash'], 'unapproved build')
    with journal(dep.control,dep.ledger,'production') as book:
        require(book.state.identity==dep.identity, 'live identity')
        verify(grant,dep.identity['public'],p,dep.identity['ledger'],
               grant['claims']['start'],'production')
    return dep


def _https_transport():
    return httpx.HTTPTransport(verify=ssl.create_default_context(), trust_env=False, retries=0)


class Boundary(httpx.BaseTransport):
    def __init__(self, inner):
        self.inner = inner
        self.ticket = None

    def handle_request(self, request):
        ticket, self.ticket = self.ticket, None
        require(ticket and request.method=='POST' and str(request.url)==URL and
                request.headers['host']=='api.deepseek.com', 'transport boundary')
        send, record = ticket
        final_gate = send(request.content)
        dispatch_at = final_gate()
        response = self.inner.handle_request(request)
        raw = response.read()
        # Never journal a reflected credential. Do not copy response headers.
        token = request.headers['authorization'].split()[-1].encode()
        require(token not in raw and token not in response.headers.get('x-request-id','').encode(),
                'credential reflection')
        record(response.status_code, response.headers.get('x-request-id'), raw, dispatch_at)
        return response

    def close(self):
        self.inner.close()


@contextmanager
def _client(inner, credential):
    boundary = Boundary(inner)
    with httpx.Client(transport=boundary, follow_redirects=False, trust_env=False,
                      timeout=TIMEOUT) as client:
        sdk = openai.OpenAI(api_key=credential, organization='', project='', webhook_secret='',
                            base_url='https://api.deepseek.com', max_retries=0,
                            timeout=TIMEOUT, http_client=client)
        yield sdk, boundary


def mock_client(transport):
    require(type(transport) is httpx.MockTransport, 'MockTransport required')
    return _client(transport, 'offline-placeholder')


def measurement(b):
    require(digest(b)==digest(body(b['messages'], b['tools'])), 'model configuration')
    size = len(json.dumps(b, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode())
    estimate = (size+128+1)//2
    require(estimate<=10000, 'input_limit')
    adjusted = (estimate*3+1)//2
    return dict(input_bytes=size, estimated_input_tokens=estimate,
                adjusted_input_tokens=adjusted, reserve=str(quote(adjusted,512)))


def derive(r):
    """Decode persisted bytes, without constructing a client or invoking a fixture."""
    x = r['response']
    raw = base64.b64decode(x['raw'], validate=True)
    require(digest(raw)==x['sha256'], 'response hash')
    try:
        data = strict_json(raw)
    except (ValueError, UnicodeError):
        data = None
    status = x['status']
    wire = dict(status=status, data=data, error=None if status==200 else 'http_error')
    result = parse(wire, r['body'])
    band = period(instant(r['sent_at']), instant(x['received']))
    if result['cost'] is not None:
        u = normalize(data['usage'])
        result['cost'] = str(cost(u, band))
    parsed = None
    if isinstance(data, dict) and status==200:
        try:
            parsed = ChatCompletion.construct(**data).model_dump(mode='json',exclude_unset=True)
        except (TypeError, ValueError, AttributeError, KeyError, IndexError):
            result.update(error='sdk_decode',result=None)
    return dict(wire=wire, result=result, sdk=parsed, band=band)


def invoke(client, b, send, record):
    sdk, boundary = client
    opts = b.copy()
    opts['extra_body'] = dict(thinking=opts.pop('thinking'))
    boundary.ticket = send, record
    try:
        x = sdk.chat.completions.with_raw_response.create(**opts)
        return x.parse().model_dump(mode='json',exclude_unset=True), None
    except (openai.APIError, ValueError, TypeError, AttributeError) as exc:
        return None, type(exc.__cause__ or exc).__name__
    finally:
        boundary.ticket = None
