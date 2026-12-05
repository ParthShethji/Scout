"""Onboarding routes (build plan section 1-0), mounted by marketplace.api.create_app."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from marketplace.onboarding import DEMO_IDENTITY, DEMO_WALLET, OnboardingService, seed_demo_user


def onboarding_router(database, clock=None, *, service=None, basket_auth=None) -> APIRouter:
    """``service`` and ``basket_auth`` (bearer -> basket owner) are injectable for tests."""
    if service is None:
        service = OnboardingService(database, clock) if clock else OnboardingService(database)
    router = APIRouter(prefix='/api/onboarding', tags=['onboarding'])
    resolved = {}

    def basket_owner(request: Request) -> str:
        # The basket owner comes only from its server-owned bearer credential, never the body.
        if 'auth' not in resolved:
            from marketplace.basket_auth import TokenOwners
            resolved['auth'] = basket_auth or TokenOwners()
        return resolved['auth'](request)

    def call(fn, *args):
        try:
            return fn(*args)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValidationError as exc:
            # Never echo submitted values back (they may include IDs or mistaken secrets).
            raise HTTPException(422, exc.errors(include_url=False, include_input=False,
                                                include_context=False)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post('', status_code=201)
    def start(): return call(service.create)

    @router.post('/demo', status_code=201)
    def demo(chain: bool = False):
        # chain=true submits the real demo buyer-agent account and agent ID; both are then read on chain.
        return call(seed_demo_user, service, *((DEMO_WALLET, DEMO_IDENTITY) if chain else ()))

    @router.get('/{buyer_id}')
    def state(buyer_id: str): return call(service.state, buyer_id)

    @router.put('/{buyer_id}/basket-link')
    def link(buyer_id: str, owner: str = Depends(basket_owner)):
        return call(service.link_basket, buyer_id, owner)

    @router.delete('/{buyer_id}/basket-link')
    def unlink(buyer_id: str, owner: str = Depends(basket_owner)):
        return call(service.unlink_basket, buyer_id, owner)

    @router.post('/{buyer_id}/wallet/refresh')
    def refresh_wallet(buyer_id: str): return call(service.refresh_wallet, buyer_id)

    @router.put('/{buyer_id}/steps/{step}')
    def save(buyer_id: str, step: str, data: dict[str, Any] = Body(...)):
        return call(service.save_step, buyer_id, step, data)

    @router.post('/{buyer_id}/steps/{step}/skip')
    def skip(buyer_id: str, step: str): return call(service.skip_step, buyer_id, step)

    @router.post('/{buyer_id}/delivery/use-saved')
    def use_saved(buyer_id: str, data: dict[str, Any] = Body(...)):
        # {"providers": ["zepto"]}: stores the address already chosen in the linked basket.
        providers = data.get('providers')
        if not isinstance(providers, list) or not all(isinstance(p, str) for p in providers):
            raise HTTPException(422, [{'loc': ['providers'], 'msg': 'Choose zepto and/or instamart', 'type': 'value_error'}])
        return call(service.use_saved_addresses, buyer_id, providers)

    @router.get('/{buyer_id}/suggestions')
    def suggestions(buyer_id: str, task_id: str = Query(..., min_length=1, max_length=100)):
        return call(service.task_suggestions, buyer_id, task_id)

    @router.post('/{buyer_id}/suggestions')
    def answer(buyer_id: str, data: dict[str, Any] = Body(...)):
        # {"task_id": ..., "ids": ["flavour:chocolate"], "save": true}; save=false is "Not now".
        return call(service.answer_task_suggestions, buyer_id, data)

    return router
