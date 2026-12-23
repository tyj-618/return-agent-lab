"""In-process HTTP transport, preserving original request envelopes on retry."""
import json
from uuid import uuid4

import httpx

from return_agent.api import create_app
from ..telemetry import instrument, observer
from .evidence import http_events, require, terminal
from ..offline_model import AsyncOfflineModel, OfflineModel


async def connect(stack, env, owner, engine, model):
    native = engine == 'native_async'
    if model is None:
        model = AsyncOfflineModel() if native else OfflineModel()
    model = instrument(model)
    rec = observer.get()
    app = create_app(execution_observer=rec.executor if rec else None,
                     db_path=env.path, clock=lambda: env.now, identity=lambda: owner,
                     execution_mode=engine, **({'async_model':model} if native else {'model':model}))
    await stack.enter_async_context(app.router.lifespan_context(app))
    client = await stack.enter_async_context(httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://offline'))
    response = await client.post('/v1/sessions', json={})
    response.raise_for_status()
    return client, app.state.executor, response.json()


def request(event, version, pid):
    message = event.kind == 'message'
    fields = dict(text=event.text) if message else dict(preview_id=pid)
    return dict(route='messages' if message else event.kind, key=uuid4().hex,
                payload=dict(expected_version=version, **fields))


def decision(frame, previous, *, deepseek=False):
    turns, prior = frame.db['chat_turns'], previous['chat_turns']
    require(turns[:len(prior)] == prior, 'rewritten chat history')
    if frame.http != 200:
        require(turns == prior, 'unexpected turn on error')
        return None
    require(len(turns) == len(prior)+1, 'missing or extra message turn')
    events = http_events(json.loads(turns[-1]['messages_json']),deepseek=deepseek)
    result = terminal(events)
    require(frame.body.get('reason_code') == (result and result['reason']),
            'response reason_code differs from final preview')
    return result
