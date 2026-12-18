"""Local-only HTTP demo. Start with uvicorn return_agent.api:create_app --factory."""
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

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
    state: Literal["idle", "awaiting_confirmation"]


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
               connect=None, db_path=DEFAULT_DB):
    if sessions is None:
        sessions = SQLiteSessions(db_path, clock=clock, seed_new=True)
    if connect is None:
        connect = sessions.connect if isinstance(sessions, SQLiteSessions) else demo_connection
    app = FastAPI(title="Return Agent · Local Preview", version="R04-A")
    service = SessionService(model=model, sessions=sessions, clock=clock, connect=connect)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return failure(422, "INVALID_REQUEST", "请求参数不合法", uuid4().hex)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        return failure(exc.status, exc.code, str(exc), getattr(request.state, "trace_id", uuid4().hex))

    @app.get("/health")
    def health() -> Health:
        return Health(status="ok")

    @app.post("/v1/sessions", status_code=201, responses={422: {"model": Error}, 503: {"model": Error}})
    def create(body: CreateSession, owner: str = Depends(identity)) -> SessionInfo:
        return SessionInfo.model_validate(service.create(owner))

    @app.get("/v1/sessions/{session_id}", responses={404: {"model": Error}, 503: {"model": Error}})
    def read(session_id: str, owner: str = Depends(identity)) -> SessionView:
        return SessionView.model_validate(service.read(session_id, owner))

    @app.post("/v1/sessions/{session_id}/messages",
              responses={s: {"model": Error} for s in (404, 409, 422, 503, 504)})
    def message(session_id: str, body: Message, request: Request,
                key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"\S")],
                owner: str = Depends(identity)) -> MessageResult:
        request.state.trace_id = uuid4().hex
        result = service.message(session_id, owner, key.strip(), body.text,
                                 body.expected_version, request.state.trace_id)
        return MessageResult.model_validate(result)

    return app
