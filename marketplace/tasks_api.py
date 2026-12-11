"""Task workspace routes (Day 4, docs/day4-task-api.md), mounted by marketplace.api.create_app.

Errors are ``{"detail": {"code", "message"}}`` with fixed messages: request bodies, budgets, caps
and other private amounts are never echoed. Bodies are validated here (not by FastAPI) so a bad
body cannot be reflected back by the default validation handler.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from commerce.discovery.providers import ProviderError
from marketplace.approvals import ApprovalError
from marketplace.auth import CurrentUser, buyer_guard, current_user, party_guard
from marketplace.tasks import PROVIDER_MESSAGES, TaskError, TaskService
from marketplace.zepto_cart import MAX_LINE_QUANTITY

APPROVAL_MESSAGES = {'approval_required': 'Approve this task before paying',
                     'approval_mismatch': 'Something changed after you approved; approve again',
                     'approval_expired': 'The approval expired; approve again',
                     'approval_consumed': 'This approval was already used',
                     'approval_not_pending': 'This approval was already decided'}


class CreateIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    buyer_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=3, max_length=1000)


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approval_mode: Optional[Literal['approve_each', 'approve_final', 'trusted_within_limits']] = None
    payment_mode: Optional[Literal['test', 'real']] = None


class FillIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: Literal['zepto'] = 'zepto'


class ItemIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product_variant_id: str = Field(min_length=1, max_length=120)
    store_product_id: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=0, le=MAX_LINE_QUANTITY, strict=True)


class SkipIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    phrase: str = Field(min_length=1, max_length=120)


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {'code': code, 'message': message})


def parse(model, body):
    try:
        return model.model_validate(body if body is not None else {})
    except ValidationError as exc:  # field names only, never the submitted values
        fields = sorted({'.'.join(str(p) for p in e['loc']) or 'body' for e in exc.errors()})
        raise _error(422, 'invalid_request', 'Invalid fields: ' + ', '.join(fields)) from None


def call(fn, *args):
    try:
        return fn(*args)
    except HTTPException:
        raise
    except TaskError as exc:
        raise _error(exc.status, exc.code, exc.message) from None
    except ApprovalError as exc:  # includes PaymentModeRefused (real_mode_* codes)
        raise _error(409, exc.code, APPROVAL_MESSAGES.get(exc.code) or PROVIDER_MESSAGES.get(exc.code)
                     or 'Approval refused') from None
    except ProviderError as exc:
        code = getattr(exc, 'code', 'provider_error')
        status = 502 if code in ('provider_request_failed', 'provider_unavailable') else 409
        raise _error(status, code, PROVIDER_MESSAGES.get(code, 'Zepto could not complete this step')) from None
    except LookupError as exc:  # fixed messages ('Task not found', 'Line not found', ...)
        raise _error(404, 'not_found', str(exc)) from None
    except ValidationError:
        raise _error(409, 'invalid_state', 'This step cannot run with the task as planned') from None
    except ValueError as exc:  # service refusals carry fixed text, never request content
        raise _error(409, 'invalid_state', str(exc)) from None


def tasks_router(database, *, clock=None, env=None, service: Optional[TaskService] = None, **options) -> APIRouter:
    """``options`` go to TaskService (seller_verifier, zepto, sleep, planner_client...)."""
    if service is None:
        if 'planner_client' not in options:
            from marketplace.party_api import configured_client
            options['planner_client'] = configured_client()
        service = TaskService(database, clock=clock or (lambda: datetime.now(timezone.utc)), env=env, **options)
    tasks = service
    router = APIRouter(prefix='/api/tasks', tags=['tasks'])

    def mine(task_id: str, user: CurrentUser = Depends(current_user)) -> str:
        party_guard(database, user, task_id)
        return task_id

    @router.post('', status_code=201)
    def create(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        data = parse(CreateIn, body)
        buyer_guard(database, user, data.buyer_id)
        return call(tasks.create, data.buyer_id, data.text)

    @router.get('')
    def listing(buyer_id: str, user: CurrentUser = Depends(current_user)):
        buyer_guard(database, user, buyer_id)
        return call(tasks.list, buyer_id)

    @router.get('/{task_id}', dependencies=[Depends(mine)])
    def get(task_id: str):
        return call(tasks.view, task_id)

    @router.patch('/{task_id}/settings', dependencies=[Depends(mine)])
    def settings(task_id: str, body: Any = Body(default=None)):
        data = parse(SettingsIn, body)
        return call(tasks.update_settings, task_id, data.approval_mode, data.payment_mode)

    @router.post('/{task_id}/lines/{line_id}/source', dependencies=[Depends(mine)])
    def source(task_id: str, line_id: str):
        return call(tasks.source, task_id, line_id)

    @router.get('/{task_id}/lines/{line_id}/negotiation', dependencies=[Depends(mine)])
    def negotiation(task_id: str, line_id: str):
        return call(tasks.negotiation, task_id, line_id)

    @router.post('/{task_id}/lines/{line_id}/negotiate', dependencies=[Depends(mine)])
    def negotiate(task_id: str, line_id: str):
        return call(tasks.negotiate, task_id, line_id)

    @router.post('/{task_id}/lines/{line_id}/accept', dependencies=[Depends(mine)])
    def accept(task_id: str, line_id: str):
        return call(tasks.accept, task_id, line_id)

    @router.post('/{task_id}/cart/fill', dependencies=[Depends(mine)])
    def fill(task_id: str, body: Any = Body(default=None)):
        return call(tasks.fill, task_id, parse(FillIn, body).provider)

    @router.post('/{task_id}/cart/items', dependencies=[Depends(mine)])
    def item(task_id: str, body: Any = Body(default=None)):
        data = parse(ItemIn, body)
        return call(tasks.set_item, task_id, data.product_variant_id, data.store_product_id, data.quantity)

    @router.post('/{task_id}/cart/lines/{line_id}/skip', dependencies=[Depends(mine)])
    def skip(task_id: str, line_id: str, body: Any = Body(default=None)):
        return call(tasks.skip, task_id, line_id, parse(SkipIn, body).phrase)

    @router.post('/{task_id}/approval', dependencies=[Depends(mine)])
    def request_approval(task_id: str):
        return call(tasks.request_approval, task_id)

    @router.post('/{task_id}/approval/approve', dependencies=[Depends(mine)])
    def approve(task_id: str):
        return call(tasks.decide, task_id, True)

    @router.post('/{task_id}/approval/reject', dependencies=[Depends(mine)])
    def reject(task_id: str):
        return call(tasks.decide, task_id, False)

    @router.post('/{task_id}/execute', dependencies=[Depends(mine)])
    def execute(task_id: str):
        return call(tasks.execute, task_id)

    @router.post('/{task_id}/lines/{line_id}/confirm', dependencies=[Depends(mine)])
    def confirm(task_id: str, line_id: str):
        return call(tasks.confirm, task_id, line_id)

    @router.post('/{task_id}/lines/{line_id}/dispute', dependencies=[Depends(mine)])
    def dispute(task_id: str, line_id: str):
        return call(tasks.dispute, task_id, line_id)

    @router.get('/{task_id}/timeline', dependencies=[Depends(mine)])
    def timeline(task_id: str):
        return call(tasks.timeline, task_id)

    return router
