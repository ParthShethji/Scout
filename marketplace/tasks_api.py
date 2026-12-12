"""Task workspace routes (Day 4, docs/day4-task-api.md), mounted by marketplace.api.create_app.

Errors are ``{"detail": {"code", "message"}}`` with fixed messages: request bodies, budgets, caps
and other private amounts are never echoed. Bodies are validated here (not by FastAPI) so a bad
body cannot be reflected back by the default validation handler.
"""
from __future__ import annotations

import logging
import os

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from commerce.discovery.providers import ProviderError
from marketplace.approvals import ApprovalError
from marketplace.auth import CurrentUser, buyer_guard, current_user, party_guard
from marketplace.core.contracts import ProviderError as StoreError
from marketplace.guardrails import GuardrailsRefused
from marketplace.tasks import PAYMENT_REFUSED, PROVIDER_MESSAGES, TaskError, TaskService
from marketplace.zepto_cart import MAX_LINE_QUANTITY

APPROVAL_MESSAGES = {'approval_required': 'Approve this task before paying',
                     'approval_mismatch': 'Something changed after you approved; approve again',
                     'approval_expired': 'The approval expired; approve again',
                     'approval_consumed': 'This approval was already used',
                     'approval_not_pending': 'This approval was already decided'}


STORE_MESSAGES = {'reconnect_required': 'Your store session expired; reconnect the store',
                  'schema_incompatible': 'The store changed its tools; Scout paused this store'}


class CreateIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    buyer_id: Optional[str] = Field(default=None, min_length=1, max_length=80)  # default: the signed-in user
    text: str = Field(min_length=3, max_length=1000)


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approval_mode: Optional[Literal['approve_each', 'approve_final', 'trusted_within_limits']] = None
    payment_mode: Optional[Literal['test', 'real']] = None


class FillIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: Optional[Literal['zepto', 'instamart', 'shopify']] = None  # None: every store the task uses


class ChooseIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: Literal['zepto', 'instamart']


class SwapIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: Literal['zepto', 'instamart', 'shopify']
    product_id: str = Field(min_length=1, max_length=200)
    variant_id: Optional[str] = Field(default=None, max_length=200)


class ItemIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product_variant_id: str = Field(min_length=1, max_length=120)
    store_product_id: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=0, le=MAX_LINE_QUANTITY, strict=True)


class SkipIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    phrase: str = Field(min_length=1, max_length=120)


log = logging.getLogger(__name__)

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
    except StoreError as exc:  # a store adapter (contracts): only that store needs attention
        status = 409 if exc.code == 'reconnect_required' else 502
        raise _error(status, exc.code, STORE_MESSAGES.get(exc.code, 'The store could not complete this step')) from None
    except ProviderError as exc:
        code = getattr(exc, 'code', 'provider_error')
        status = 502 if code in ('provider_request_failed', 'provider_unavailable') else 409
        raise _error(status, code, PROVIDER_MESSAGES.get(code, 'Zepto could not complete this step')) from None
    except GuardrailsRefused:  # guardrails: reason codes go to the task timeline, never to the message
        raise _error(409, 'payment_refused', PAYMENT_REFUSED) from None
    except LookupError as exc:  # fixed messages ('Task not found', 'Line not found', ...)
        raise _error(404, 'not_found', str(exc)) from None
    except ValidationError:
        raise _error(409, 'invalid_state', 'This step cannot run with the task as planned') from None
    except ValueError as exc:  # service refusals carry fixed text, never request content
        raise _error(409, 'invalid_state', str(exc)) from None


def flow_options(database, env=None) -> dict:
    """TaskService options for the v2 task flow, built from the environment when SCOUT_TASK_FLOW=v2 (else {}:
    the v1 party workspace). Stripe is sandbox-only (stripe_client refuses live keys); stores are included only
    when configured; each user's store connection comes from onboarding (``connections_for``)."""
    import json
    import os
    from decimal import Decimal
    from pathlib import Path
    env = os.environ if env is None else env
    if env.get('SCOUT_TASK_FLOW') != 'v2':
        return {}
    from marketplace.agents.llm import llm_from_env
    from marketplace.onboarding import OnboardingService
    from marketplace.payments.billing import StripeUsageMeter
    from marketplace.payments.settlement_stripe import StripeSettlement
    from marketplace.payments.stripe_client import stripe_client
    from marketplace.payments.wallet import StripeAgentWallet
    client = stripe_client(env)
    from marketplace.payments.payouts import payout_mode
    # SCOUT_PAYOUT_MODE: 'ledger' (default; platform INR charges, split recorded) or 'connect' (destination charges).
    wallet = StripeAgentWallet(database, client, inr_per_usd=Decimal(env.get('SCOUT_INR_PER_USD') or '85'),
                               payout_mode=payout_mode(env))
    onboarding = OnboardingService(database)

    def connection(provider):
        def find(user_id):
            cid = onboarding.connections_for(user_id).get(provider)
            if not cid:
                raise StoreError('reconnect_required')
            return cid
        return find
    providers = {}
    key = env.get('BASKET_CONNECTION_KEY')
    if key:
        from marketplace.basket_repository import PostgresBasketRepository
        repo = PostgresBasketRepository(database)
        if env.get('ZEPTO_REDIRECT_URI'):
            from marketplace.commerce.zepto_adapter import ZeptoCartProvider
            from marketplace.zepto_connection import CART_SCOPES, ZeptoConnections
            providers['zepto'] = ZeptoCartProvider(ZeptoConnections(repo, key, env['ZEPTO_REDIRECT_URI'], scopes=CART_SCOPES),
                                                   connection_for=connection('zepto'))
        if env.get('INSTAMART_REDIRECT_URI'):
            from marketplace.commerce.instamart_cart import InstamartCartProvider
            from marketplace.instamart_connection import InstamartConnections
            providers['instamart'] = InstamartCartProvider(InstamartConnections(repo, key, env['INSTAMART_REDIRECT_URI']),
                                                           connection_for=connection('instamart'))
    if env.get('SCOUT_AGENT_PROFILE_URL'):
        from marketplace.commerce.shopify_ucp import STORES_FILE, ShopifyUcpProvider
        stores = [s['domain'] for s in json.loads(Path(STORES_FILE).read_text())] if Path(STORES_FILE).exists() else []
        if stores:
            providers['shopify'] = ShopifyUcpProvider(stores, agent_profile_url=env['SCOUT_AGENT_PROFILE_URL'])
    return dict(llm=llm_from_env(env), providers=providers, wallet=wallet,
                settlement=StripeSettlement(database, wallet), meter=StripeUsageMeter(database, client))


def tasks_router(database, *, clock=None, env=None, service: Optional[TaskService] = None, autopilot=None,
                 **options) -> APIRouter:
    """``options`` go to TaskService (seller_verifier, zepto, sleep, planner_client...; ``providers``, ``wallet``,
    ``settlement``, ``meter`` and ``llm`` select the v2 task flow)."""
    if service is None:
        if 'planner_client' not in options:
            from marketplace.party_api import configured_client
            options['planner_client'] = configured_client()
        service = TaskService(database, clock=clock or (lambda: datetime.now(timezone.utc)), env=env, **options)
    tasks = service
    router = APIRouter(prefix='/api/tasks', tags=['tasks'])
    # Autopilot (SCOUT_AUTOPILOT=1, v2 flow): a new task runs end to end with no clicks; approving finishes it.
    if autopilot is None and (env if env is not None else os.environ).get('SCOUT_AUTOPILOT') == '1' \
            and getattr(tasks, 'providers', None):
        from marketplace.autopilot import Autopilot
        autopilot = Autopilot(tasks, database)
        try:
            autopilot.resume_stuck()  # runs cut off by a restart are marked stopped, never left "running"
        except Exception:
            log.exception('could not mark interrupted autopilot runs')

    def awaiting(task_id: str) -> bool:
        from marketplace.autopilot import state
        run = state(database, task_id)
        return autopilot is not None and run is not None and run['status'] == 'awaiting_approval'

    def mine(task_id: str, user: CurrentUser = Depends(current_user)) -> str:
        party_guard(database, user, task_id)
        return task_id

    @router.post('', status_code=201)
    def create(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        data = parse(CreateIn, body)
        buyer_id = data.buyer_id or user.id
        buyer_guard(database, user, buyer_id)
        view = call(tasks.create, buyer_id, data.text)
        if autopilot is not None and view.get('task_id'):
            autopilot.start(view['task_id'])
            view['autopilot'] = {'status': 'running', 'step': None, 'reason': None}
        return view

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

    @router.get('/{task_id}/lines/{line_id}/a2a', dependencies=[Depends(mine)])
    def a2a(task_id: str, line_id: str):
        return call(tasks.a2a, task_id, line_id)

    @router.post('/{task_id}/lines/{line_id}/negotiate', dependencies=[Depends(mine)])
    def negotiate(task_id: str, line_id: str):
        return call(tasks.negotiate, task_id, line_id)

    @router.post('/{task_id}/lines/{line_id}/accept', dependencies=[Depends(mine)])
    def accept(task_id: str, line_id: str):
        return call(tasks.accept, task_id, line_id)

    @router.post('/{task_id}/cart/fill', dependencies=[Depends(mine)])
    def fill(task_id: str, body: Any = Body(default=None)):
        return call(tasks.fill, task_id, parse(FillIn, body).provider)

    @router.post('/{task_id}/cart/choose', dependencies=[Depends(mine)])
    def choose(task_id: str, body: Any = Body(default=None)):
        return call(tasks.choose_store, task_id, parse(ChooseIn, body).provider)

    @router.post('/{task_id}/lines/{line_id}/swap', dependencies=[Depends(mine)])
    def swap(task_id: str, line_id: str, body: Any = Body(default=None)):
        data = parse(SwapIn, body)
        return call(tasks.swap_item, task_id, line_id, data.provider, data.product_id, data.variant_id)

    @router.post('/{task_id}/lines/{line_id}/reject', dependencies=[Depends(mine)])
    def reject_item(task_id: str, line_id: str):
        return call(tasks.reject_item, task_id, line_id)

    @router.get('/{task_id}/taste-suggestions', dependencies=[Depends(mine)])
    def taste_suggestions(task_id: str):
        return call(tasks.taste_suggestions, task_id)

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
        if awaiting(task_id):  # one tap: approve, then the run pays and finishes
            call(tasks.decide, task_id, True)
            return call(autopilot.after_approval, task_id)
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
