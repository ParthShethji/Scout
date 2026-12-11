"""Party planner routes (W4a), mounted by marketplace.api.create_app.

Persistence is append-only, aggregate = party_id, no schema change:
  plan.created   public view only: no budget, shares, names, city or free text
  party.private  the full plan plus the request text
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from marketplace.auth import CurrentUser, buyer_guard, current_user, party_guard
from marketplace.db import event, loads
from marketplace.party_planner import PartyPlan, build_plan, public_view

PRIVATE_KIND, PUBLIC_KIND = 'party.private', 'plan.created'


class PartyInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    buyer_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=3, max_length=1000)
    honoree: Optional[str] = Field(default=None, max_length=40)


def configured_client():
    """A structured model client only when OLLAMA_MODEL is set; never downloads a model."""
    model = os.getenv('OLLAMA_MODEL')
    if not model:
        return None
    from marketplace.llm import OllamaStructuredClient
    return OllamaStructuredClient(model, os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'))


class PartyService:
    def __init__(self, db, clock=lambda: datetime.now(timezone.utc), client=None):
        self.db, self.clock, self.client = db, clock, client

    def create(self, buyer_id: str, text: str, honoree: Optional[str] = None) -> PartyPlan:
        with self.db.tx() as c:
            row = c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
        if row is None:
            raise LookupError('Buyer not found')
        now = self.clock()
        # The model call (if any) runs outside the transaction.
        plan = build_plan(buyer_id, text, loads(row['taste_profile']), now, honoree=honoree, client=self.client)
        with self.db.tx() as c:
            event(c, plan.party_id, PUBLIC_KIND, public_view(plan), now)
            event(c, plan.party_id, PRIVATE_KIND, {'plan': plan.model_dump(mode='json'), 'text': text}, now)
        return plan

    def get(self, party_id: str) -> PartyPlan:
        with self.db.tx() as c:
            row = c.one('SELECT payload FROM events WHERE aggregate_id=? AND kind=? ORDER BY created_at DESC LIMIT 1',
                        (party_id, PRIVATE_KIND))
        if row is None:
            raise LookupError('Party not found')
        return PartyPlan.model_validate(loads(row['payload'])['plan'])


def party_router(database, clock=None, client=None) -> APIRouter:
    service = PartyService(database, clock or (lambda: datetime.now(timezone.utc)),
                           client if client is not None else configured_client())
    router = APIRouter(prefix='/api/parties', tags=['parties'])

    def call(fn, *args):
        try:
            return fn(*args).model_dump(mode='json')
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValidationError:  # never echo inputs back
            raise HTTPException(422, 'Could not build a valid party plan from this request') from None
        except ValueError as exc:  # planner refusals carry fixed messages, never the request text
            raise HTTPException(422, str(exc)) from None

    @router.post('', status_code=201)
    def create(data: PartyInput, user: CurrentUser = Depends(current_user)):
        buyer_guard(database, user, data.buyer_id)
        return call(service.create, data.buyer_id, data.text, data.honoree)

    @router.get('/{party_id}')
    def get(party_id: str, user: CurrentUser = Depends(current_user)):
        party_guard(database, user, party_id)
        return call(service.get, party_id)

    return router
