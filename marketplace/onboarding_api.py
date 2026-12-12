"""Onboarding routes (build plan section 1-0), mounted by marketplace.api.create_app."""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError

from marketplace.auth import CurrentUser, buyer_guard, current_user, operator_only, require_owner
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, InvalidSuggestion, PaymentNotConfigured, seed_demo_user


def product_onboarding_service(database, env=None, clock=None) -> OnboardingService:
    """The product app (SCOUT_TASK_FLOW=v2, as tasks_api.flow_options) gets the sandbox Stripe card setup and the
    taste agent. Anything else (every test) stays unconfigured, so no Stripe client is built from a loaded .env.
    stripe_client refuses any key but sk_test_."""
    env = os.environ if env is None else env
    kwargs = {}
    if env.get('SCOUT_TASK_FLOW') == 'v2':
        from marketplace.agents.llm import llm_from_env
        from marketplace.agents.taste import propose_taste
        from marketplace.payments.billing import StripePaymentSetup
        from marketplace.payments.stripe_client import stripe_client
        kwargs = dict(payment_setup=StripePaymentSetup(database, stripe_client(env)),
                      taste_proposer=propose_taste, llm=llm_from_env(env))
    return OnboardingService(database, clock, **kwargs) if clock else OnboardingService(database, **kwargs)


def onboarding_router(database, clock=None, *, service=None, basket_auth=None) -> APIRouter:
    """``service`` and ``basket_auth`` (bearer -> basket owner) are injectable for tests."""
    if service is None:
        service = product_onboarding_service(database, clock=clock)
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
        except PaymentNotConfigured as exc:
            raise HTTPException(503, str(exc)) from None
        except InvalidSuggestion as exc:
            raise HTTPException(422, [{'loc': ['ids'], 'msg': str(exc), 'type': 'value_error'}]) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValidationError as exc:
            # Never echo submitted values back (they may include IDs or mistaken secrets).
            raise HTTPException(422, exc.errors(include_url=False, include_input=False,
                                                include_context=False)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def mine(buyer_id: str, user: CurrentUser = Depends(current_user)) -> str:
        buyer_guard(database, user, buyer_id)
        return buyer_id

    @router.post('', status_code=201)
    def start(user: CurrentUser = Depends(current_user)): return call(service.create, user.id)

    @router.post('/demo', status_code=201)
    def demo(user: CurrentUser = Depends(current_user)):
        # Reseeds the shared demo buyer (resets its guardrails): only the demo user may.
        require_owner(user, DEMO_BUYER_ID)
        return call(seed_demo_user, service)

    @router.get('/{buyer_id}', dependencies=[Depends(mine)])
    def state(buyer_id: str): return call(service.state, buyer_id)

    @router.put('/{buyer_id}/basket-link', dependencies=[Depends(mine)])
    def link(buyer_id: str, owner: str = Depends(basket_owner)):
        return call(service.link_basket, buyer_id, owner)

    @router.delete('/{buyer_id}/basket-link', dependencies=[Depends(mine)])
    def unlink(buyer_id: str, owner: str = Depends(basket_owner)):
        return call(service.unlink_basket, buyer_id, owner)

    @router.put('/{buyer_id}/steps/{step}', dependencies=[Depends(mine)])
    def save(buyer_id: str, step: str, data: dict[str, Any] = Body(...)):
        return call(service.save_step, buyer_id, step, data)

    @router.post('/{buyer_id}/steps/{step}/skip', dependencies=[Depends(mine)])
    def skip(buyer_id: str, step: str): return call(service.skip_step, buyer_id, step)

    @router.post('/{buyer_id}/delivery/use-saved', dependencies=[Depends(mine)])
    def use_saved(buyer_id: str, data: dict[str, Any] = Body(...)):
        # {"providers": ["zepto"]}: stores the address already chosen in the linked basket.
        providers = data.get('providers')
        if not isinstance(providers, list) or not all(isinstance(p, str) for p in providers):
            raise HTTPException(422, [{'loc': ['providers'], 'msg': 'Choose zepto and/or instamart', 'type': 'value_error'}])
        return call(service.use_saved_addresses, buyer_id, providers)

    @router.post('/{buyer_id}/payment/setup', dependencies=[Depends(mine)])
    def payment_setup(buyer_id: str, user: CurrentUser = Depends(current_user)):
        # Returns a SetupIntent client_secret for Stripe Elements; card data never touches Scout.
        out = call(service.payment_setup, buyer_id, user.email)
        return {**out, 'publishable_key': os.environ.get('STRIPE_PUBLISHABLE_KEY')}

    @router.post('/{buyer_id}/payment/complete', dependencies=[Depends(mine)])
    def payment_complete(buyer_id: str): return call(service.payment_complete, buyer_id)

    @router.post('/{buyer_id}/taste/suggest', dependencies=[Depends(mine)])
    def taste_suggest(buyer_id: str, data: dict[str, Any] = Body(...)):
        # Proposes only; {"chat": [...], "signals": [...]}. Nothing is saved until /taste/confirm.
        chat, signals = data.get('chat'), data.get('signals') or []
        if not isinstance(chat, list) or not all(isinstance(m, str) for m in chat) or len(chat) > 50 \
                or not isinstance(signals, list) or len(signals) > 50:
            raise HTTPException(422, [{'loc': ['chat'], 'msg': 'Send a list of messages', 'type': 'value_error'}])
        return call(service.propose_taste, buyer_id, chat, signals)

    @router.post('/{buyer_id}/taste/confirm', dependencies=[Depends(mine)])
    def taste_confirm(buyer_id: str, data: dict[str, Any] = Body(...)):
        ids = data.get('ids')
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise HTTPException(422, [{'loc': ['ids'], 'msg': 'Choose suggestions to save', 'type': 'value_error'}])
        return call(service.confirm_taste, buyer_id, ids)

    @router.get('/{buyer_id}/suggestions', dependencies=[Depends(mine)])
    def suggestions(buyer_id: str, task_id: str = Query(..., min_length=1, max_length=100)):
        return call(service.task_suggestions, buyer_id, task_id)

    @router.post('/{buyer_id}/suggestions', dependencies=[Depends(mine)])
    def answer(buyer_id: str, data: dict[str, Any] = Body(...)):
        # {"task_id": ..., "ids": ["flavour:chocolate"], "save": true}; save=false is "Not now".
        return call(service.answer_task_suggestions, buyer_id, data)

    return router


def business_router(database, *, client=None, base_url=None, env=None, clock=None) -> APIRouter:
    """Business sign-up path: details, CSV catalog, persona, payout setup and the payout ledger. Owner-only
    (everything is ``/me``).

    No response, at any depth, carries a seller floor; errors are ``{"detail": {"code", "message", ...}}`` and
    never echo submitted values. ``client`` (a Stripe client) and ``base_url`` are injectable for tests.
    """
    from fastapi.responses import PlainTextResponse
    from marketplace.business import MAX_CSV_BYTES, BusinessError, BusinessService
    kwargs = {'clock': clock} if clock else {}
    service = BusinessService(database, client=client, base_url=base_url, env=env, **kwargs)
    router = APIRouter(prefix='/api/business', tags=['business'])

    def call(fn, *args):
        try:
            return fn(*args)
        except BusinessError as exc:
            raise HTTPException(exc.status, {'code': exc.code, 'message': exc.message, **exc.extra}) from None

    @router.post('')
    def signup(response: Response, data: Any = Body(None), user: CurrentUser = Depends(current_user)):
        view, created = call(service.signup, user.id, data)
        response.status_code = 201 if created else 200
        return view

    @router.post('/{agent_id}/promote')
    def promote_business(agent_id: str, _=Depends(operator_only)):
        from marketplace.business import promote
        with database.tx() as c:
            if not promote(c, agent_id):
                raise HTTPException(404, {'code': 'not_promotable', 'message': 'No business on probation with that id'})
        return {'business_id': agent_id, 'status': 'active'}

    @router.get('/registry')
    def registry(user: CurrentUser = Depends(current_user)):
        from marketplace.sellers.registry import public_registry
        with database.tx() as c:
            return {'sellers': public_registry(c)}

    @router.get('/me')
    def me(user: CurrentUser = Depends(current_user)): return call(service.me, user.id)

    @router.put('/me')
    def details(data: Any = Body(None), user: CurrentUser = Depends(current_user)):
        return call(service.update_details, user.id, data)

    @router.post('/me/catalog/import')
    async def import_catalog(request: Request, user: CurrentUser = Depends(current_user)):
        declared = request.headers.get('content-length')
        if declared and declared.isdigit() and int(declared) > MAX_CSV_BYTES:
            raise HTTPException(413, {'code': 'too_large', 'message': 'The file is too large (limit 1 MB)'})
        raw = b''
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_CSV_BYTES:
                raise HTTPException(413, {'code': 'too_large', 'message': 'The file is too large (limit 1 MB)'})
        return call(service.import_csv, user.id, raw)

    @router.get('/me/catalog')
    def catalog(user: CurrentUser = Depends(current_user)): return call(service.catalog, user.id)

    @router.get('/me/catalog.csv')
    def catalog_csv(user: CurrentUser = Depends(current_user)):
        return Response(call(service.export_csv, user.id), media_type='text/csv; charset=utf-8',
                        headers={'content-disposition': 'attachment; filename="catalog.csv"'})

    @router.get('/me/catalog/{listing_id}')
    def item(listing_id: str, user: CurrentUser = Depends(current_user)):
        return call(service.item, user.id, listing_id)

    @router.put('/me/catalog/{listing_id}')
    def update_item(listing_id: str, data: Any = Body(None), user: CurrentUser = Depends(current_user)):
        return call(service.update_item, user.id, listing_id, data)

    @router.get('/me/persona')
    def get_persona(user: CurrentUser = Depends(current_user)): return call(service.get_persona, user.id)

    @router.put('/me/persona')
    def put_persona(data: Any = Body(None), user: CurrentUser = Depends(current_user)):
        return call(service.set_persona, user.id, data)

    @router.post('/me/payout')
    def payout(user: CurrentUser = Depends(current_user)): return call(service.payout, user.id)

    @router.get('/me/payouts')
    def payouts(user: CurrentUser = Depends(current_user)): return call(service.payouts, user.id)

    return router
