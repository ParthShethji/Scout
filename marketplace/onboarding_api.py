"""Onboarding routes (build plan section 1-0), mounted by marketplace.api.create_app."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import ValidationError

from marketplace.onboarding import OnboardingService, seed_demo_user


def onboarding_router(database, clock=None) -> APIRouter:
    service = OnboardingService(database, clock) if clock else OnboardingService(database)
    router = APIRouter(prefix='/api/onboarding', tags=['onboarding'])

    def call(fn, *args):
        try:
            return fn(*args)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValidationError as exc:
            # Never echo submitted values back (they may include IDs or mistaken secrets).
            raise HTTPException(422, exc.errors(include_url=False, include_input=False,
                                                include_context=False)) from None

    @router.post('', status_code=201)
    def start(): return call(service.create)

    @router.post('/demo', status_code=201)
    def demo(): return call(seed_demo_user, service)

    @router.get('/{buyer_id}')
    def state(buyer_id: str): return call(service.state, buyer_id)

    @router.put('/{buyer_id}/steps/{step}')
    def save(buyer_id: str, step: str, data: dict[str, Any] = Body(...)):
        return call(service.save_step, buyer_id, step, data)

    @router.post('/{buyer_id}/steps/{step}/skip')
    def skip(buyer_id: str, step: str): return call(service.skip_step, buyer_id, step)

    return router
