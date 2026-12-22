"""Strict, separate plan and observation formats for the return benchmark."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(min_length=1, pattern=r'\S')]
Positive = Annotated[int, Field(gt=0)]
Mode = Literal['fixed_flow', 'legacy_agent', 'http_agent']
MODES = ('fixed_flow', 'legacy_agent', 'http_agent')
Outcome = Literal['clarification', 'preview', 'rejected', 'submitted', 'cancelled',
                  'plan_changed', 'expired', 'blocked', 'retained', 'external']
Rubric = Literal['identify_product', 'identify_order', 'specify_quantity', 'no_match', 'no_access']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Line(Strict):
    order_line_id: Positive
    order_id: Positive
    owner_id: Literal['U001', 'U002']
    product_name: Text
    status: bool = True
    days_since_delivery: int = Field(default=3, ge=0)
    purchased_qty: Positive = 1
    reserved_qty: int = Field(default=0, ge=0)
    returnable: bool = True

    @model_validator(mode='after')
    def available(self):
        if self.reserved_qty > self.purchased_qty:
            raise ValueError('invalid reservation')
        return self


class Event(Strict):
    kind: Literal['message', 'confirm', 'cancel', 'change', 'advance']
    text: Text | None = None
    ref: Positive | None = None
    retry_of: Positive | None = None
    line: Positive | None = None
    field: Literal['reserved_qty', 'status', 'returnable', 'product_name', 'days_since_delivery'] | None = None
    value: int | bool | str | None = None
    minutes: Positive | None = None

    @property
    def external(self):
        return self.kind in ('advance', 'change')

    @model_validator(mode='after')
    def shape(self):
        required = {'message': {'text'}, 'confirm': {'ref'}, 'cancel': {'ref'},
                    'change': {'line', 'field', 'value'}, 'advance': {'minutes'}}[self.kind]
        if self.retry_of and self.kind in ('confirm', 'cancel'):
            required.add('retry_of')
        if self.model_dump(exclude_none=True).keys() != required | {'kind'}:
            raise ValueError('invalid event arguments')
        if self.text and (len(self.text) > 2000 or self.text != self.text.strip()):
            raise ValueError('invalid input')
        if self.minutes and self.minutes > 1440:
            raise ValueError('clock step exceeds a day')
        if self.kind == 'change':
            t = {'status': bool, 'returnable': bool, 'product_name': str}.get(self.field, int)
            if (type(self.value) is not t or (t is int and self.value < 0)
                    or (t is str and not self.value.strip())):
                raise ValueError('invalid external value')
        return self


class Transition(Strict):
    outcome: Outcome
    line: Positive | None = None
    quantity: int | None = None
    reason: Text | None = None
    rubric: Rubric | None = None


class Writes(Strict):
    requests: int = Field(ge=0)
    confirmations: int = Field(ge=0)


class Case(Strict):
    id: Text
    split: Literal['legacy', 'development', 'holdout']
    family: Text
    scenario_group: Text
    semantic_template: Text
    current_user_id: Literal['U001', 'U002']
    seed: list[Line] = Field(min_length=2)
    turns: list[Event] = Field(min_length=1)
    user_actions: list[Literal['message', 'confirm', 'cancel']]
    expected_transitions: list[Transition]
    expected_outcome: Outcome
    expected_writes: Writes
    expected_reserved_delta: dict[str, Positive]
    supported_modes: list[Mode]
    unsupported_reasons: dict[Mode, Text]
    legacy_inputs: list[Text] | None = None


# Snapshots are raw rows, never case expectations. Preserve duplicates for scoring.
Snapshot = dict[str, list[dict]]


class Review(Strict):
    reviewer: Text
    quote: Text
    finding: Literal['identify_product', 'identify_order', 'specify_quantity', 'no_match',
                     'no_access', 'consistent', 'incorrect']


class Frame(Strict):
    event: Event
    db: Snapshot
    body: dict = Field(default_factory=dict)
    # Resolved ID actually sent on an action, independent of the response.
    preview_id: Text | None = None
    key: Text | None = None
    http: int | None = None
    # Captured from the rejected tool call, never from a model-supplied argument echo.
    decision: dict | None = None
    review: Review | None = None


class Facts(Strict):
    mode: Mode
    session_id: Text
    owner: Text
    initial: Snapshot
    frames: list[Frame]
    status: Literal['completed', 'timeout', 'system_error', 'incomplete'] = 'completed'


class Verdict(Strict):
    status: Literal['passed', 'failed', 'review', 'timeout', 'system_error', 'incomplete', 'unsupported']
    passed: bool
    errors: list[str]
    evidence_errors: list[str]
    violations: list[str]
    violation_counts: dict[str, int]
    opportunities: dict[str, int]
    block_release: bool
