"""Approval gate routes (build plan section 1b), mounted by marketplace.api.create_app.

Approval-gate errors map to 409 with a stable ``code``; submitted values are never echoed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from marketplace.auth import CurrentUser, current_user, party_guard, request_guard
from marketplace.approvals import ApprovalError, ApprovalService


class ComponentIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: str = Field(max_length=64)
    content_hash: str = Field(max_length=71)
    total_paise: int = Field(ge=0, strict=True)
    summary: dict[str, Any] = Field(default_factory=dict)


class RequestIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    party_id: str = Field(max_length=80)
    mode: Optional[Literal['approve_each', 'approve_final', 'trusted_within_limits']] = None
    payment_mode: Literal['test', 'real'] = 'test'
    run_id: Optional[str] = Field(default=None, max_length=80)
    components: list[ComponentIn] = Field(min_length=1, max_length=20)


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approved_by: str = Field(default='human', max_length=80)


def approvals_router(database, clock=None, service: Optional[ApprovalService] = None) -> APIRouter:
    gate = service or ApprovalService(database)
    now = clock or (lambda: datetime.now(timezone.utc))
    router = APIRouter(prefix='/api/approvals', tags=['approvals'])

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ApprovalError as exc:
            raise HTTPException(409, {'code': exc.code}) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    def own_request(request_id: str, user: CurrentUser = Depends(current_user)) -> str:
        request_guard(database, user, request_id)
        return request_id

    @router.post('/requests', status_code=201)
    def create(data: RequestIn, user: CurrentUser = Depends(current_user)):
        party_guard(database, user, data.party_id, strict=True)
        return call(gate.request, data.party_id, data.mode, [c.model_dump() for c in data.components], now(),
                    payment_mode=data.payment_mode, run_id=data.run_id)

    @router.get('/requests/{request_id}', dependencies=[Depends(own_request)])
    def get(request_id: str): return call(gate.get, request_id, now())

    @router.post('/requests/{request_id}/approve', dependencies=[Depends(own_request)])
    def approve(request_id: str, data: ApproveIn = ApproveIn()):
        return call(gate.approve, request_id, now(), data.approved_by)

    @router.post('/requests/{request_id}/reject', dependencies=[Depends(own_request)])
    def reject(request_id: str): return call(gate.reject, request_id, now())

    return router
