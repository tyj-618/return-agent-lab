"""Local-only HTTP demo. Start with uvicorn return_agent.api:create_app --factory."""
import inspect
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .api_runtime import AsyncDemoModel
from .execution import BoundedAgentExecutor, ExecutionConfig
from .service import SessionService, demo_connection
from .session_store import SQLiteSessions, ServiceError, utc_now

DEFAULT_DB = Path(__file__).parent / "data" / "sessions.db"


class Health(BaseModel):
    status: Literal["ok"]


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    expected_version: int = Field(ge=0)


class SessionInfo(BaseModel):
    session_id: str
    version: int
    state: Literal["idle", "awaiting_confirmation", "submitted", "cancelled"]


class Preview(BaseModel):
    preview_id: str
    product_name: str
    order_line_id: int
    quantity: int
    policy_version: str
    expires_at: datetime


class SessionView(SessionInfo):
    reply: str | None
    preview: Preview | None


class MessageResult(SessionView):
    trace_id: str
    reason_code: str | None


class CurrentSession(SessionView):
    request_id: int | None = None


class PreviewAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preview_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    expected_version: int = Field(ge=0)


class ActionResult(BaseModel):
    session_id: str
    version: int
    preview_id: str
    reply: str
    trace_id: str


class ConfirmResult(ActionResult):
    state: Literal["submitted"]
    request_id: int
    status: Literal["created"]


class CancelResult(ActionResult):
    state: Literal["cancelled"]
    status: Literal["cancelled"]


class Error(BaseModel):
    code: str
    message: str
    trace_id: str
    retryable: bool


def current_user():
    return "U001"


def failure(status, code, message, trace_id):
    error = Error(code=code, message=message, trace_id=trace_id, retryable=status in (503, 504))
    return JSONResponse(status_code=status, content=error.model_dump())


def create_app(*, model=None, identity=current_user, clock=utc_now, sessions=None,
               connect=None, db_path=DEFAULT_DB, context_builder=None, context_observer=None,
               execution_config=None, execution_observer=None, monotonic=time.monotonic,
               execution_mode="sync_threaded", async_model=None, async_model_factory=None,
               blocking_workers=None):
    native = execution_mode == "native_async"
    if execution_mode not in ("sync_threaded", "native_async"):
        raise ValueError("Unknown execution mode")
    if async_model_factory is not None and (not callable(async_model_factory)
                                            or inspect.iscoroutinefunction(async_model_factory)):
        raise ValueError("Expected a synchronous async model factory")
    if native:
        if model is not None or (async_model is not None and async_model_factory is not None):
            raise ValueError("Specify only async_model or async_model_factory")
        model = AsyncDemoModel() if async_model is None else async_model
    elif async_model is not None or async_model_factory is not None:
        raise ValueError("Async models require native_async")
    if model is not None:
        chat = getattr(model, "chat", None)
        if not callable(chat) or inspect.iscoroutinefunction(chat) != native:
            raise ValueError("Model chat does not match execution mode")

    executor = BoundedAgentExecutor(execution_config or ExecutionConfig(),
                                    clock=monotonic, observer=execution_observer,
                                    native=native, blocking_workers=blocking_workers)

    @asynccontextmanager
    async def lifespan(app):
        owned = None
        try:
            if async_model_factory is not None:
                owned = async_model_factory()
                if not inspect.iscoroutinefunction(getattr(owned, "chat", None)):
                    raise ValueError("Factory must return an async model")
                service.model = owned
            yield
        finally:
            await executor.close()
            if inspect.iscoroutinefunction(getattr(owned, "close", None)):
                await owned.close()

    if sessions is None:
        sessions = SQLiteSessions(db_path, clock=clock, seed_new=True)
    if connect is None:
        connect = sessions.connect if isinstance(sessions, SQLiteSessions) else demo_connection
    app = FastAPI(title="Return Agent · Local Demo", version="R06-B", lifespan=lifespan)
    app.state.executor = executor
    service = SessionService(model=model, sessions=sessions, clock=clock, connect=connect,
                             context_builder=context_builder, context_observer=context_observer)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return failure(422, "INVALID_REQUEST", "请求参数不合法", uuid4().hex)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        return failure(exc.status, exc.code, str(exc), exc.trace_id or getattr(request.state, "trace_id", uuid4().hex))

    @app.get("/health")
    def health() -> Health:
        return Health(status="ok")

    @app.post("/v1/sessions", status_code=201, responses={422: {"model": Error}, 503: {"model": Error}})
    def create(body: CreateSession, owner: str = Depends(identity)) -> SessionInfo:
        return SessionInfo.model_validate(service.create(owner))

    @app.get("/v1/sessions/{session_id}", responses={404: {"model": Error}, 503: {"model": Error}})
    def read(session_id: str, owner: str = Depends(identity)) -> CurrentSession:
        return CurrentSession.model_validate(service.read(session_id, owner))

    @app.post("/v1/sessions/{session_id}/messages",
              responses={s: {"model": Error} for s in (404, 409, 422, 500, 503, 504)})
    async def message(session_id: str, body: Message, request: Request,
                      key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"\S")],
                      owner: str = Depends(identity)) -> MessageResult:
        request.state.trace_id = uuid4().hex
        trace_id = request.state.trace_id

        def work(control):
            if native:
                if async_model_factory is not None and service.model is model:
                    raise ServiceError(503, "AGENT_UNAVAILABLE", "模型尚未启动")
                return service.message_async(session_id, owner, key.strip(), body.text,
                                             body.expected_version, trace_id, control=control,
                                             blocking=executor.blocking, release=executor.release)
            return service.message(session_id, owner, key.strip(), body.text,
                                   body.expected_version, trace_id, control=control)

        result = await executor.run(work, trace_id)
        return MessageResult.model_validate(result)

    action_errors = {s: {"model": Error} for s in (404, 409, 410, 422, 503)}

    @app.post("/v1/sessions/{session_id}/confirm", responses=action_errors)
    def confirm(session_id: str, body: PreviewAction, request: Request,
                key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"\S")],
                owner: str = Depends(identity)) -> ConfirmResult:
        request.state.trace_id = uuid4().hex
        return ConfirmResult.model_validate(service.action(
            session_id, owner, key.strip(), "confirm", body.preview_id,
            body.expected_version, request.state.trace_id))

    @app.post("/v1/sessions/{session_id}/cancel", responses=action_errors)
    def cancel(session_id: str, body: PreviewAction, request: Request,
               key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"\S")],
               owner: str = Depends(identity)) -> CancelResult:
        request.state.trace_id = uuid4().hex
        return CancelResult.model_validate(service.action(
            session_id, owner, key.strip(), "cancel", body.preview_id,
            body.expected_version, request.state.trace_id))

    return app


def create_native_app():
    return create_app(execution_mode="native_async")
