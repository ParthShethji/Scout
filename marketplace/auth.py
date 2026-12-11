"""The user seam. Real sign-in arrives in V0; until then ``current_user`` is the seeded demo buyer.

Every user-scoped route already depends on ``current_user`` and enforces ownership, so V0 only
changes how the user is identified.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request

from marketplace.onboarding import DEMO_BUYER_ID

PARTY_KIND = 'party.private'


@dataclass(frozen=True)
class CurrentUser:
    id: str
    email: str


DEMO_USER = CurrentUser(id=DEMO_BUYER_ID, email='demo@scout.test')


def current_user(request: Request = None) -> CurrentUser:
    """FastAPI dependency. Swapped for real session/JWT verification in V0."""
    return DEMO_USER


def require_owner(user: CurrentUser, buyer_id: Optional[str]) -> None:
    if buyer_id != user.id:
        raise HTTPException(403, 'This belongs to another account')


def buyer_guard(database, user: CurrentUser, buyer_id: str) -> None:
    """403 unless ``buyer_id`` is the user. An unknown buyer is left to the route's own 404."""
    if buyer_id == user.id:
        return
    with database.tx() as c:
        known = c.one('SELECT 1 AS x FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
    if known is not None:
        require_owner(user, buyer_id)


def party_guard(database, user: CurrentUser, party_id: str) -> None:
    """403 unless the user owns the planned party/task (or a buyer-keyed party id).

    Ids with no owner on record (nothing planned, no such buyer) pass through to the route's own
    404 or validation, since there is nothing of anyone's to protect.
    """
    with database.tx() as c:
        row = c.one('SELECT payload FROM events WHERE aggregate_id=? AND kind=? ORDER BY created_at DESC LIMIT 1',
                    (party_id, PARTY_KIND))
        if row is not None:
            from marketplace.db import loads
            owner = loads(row['payload'])['plan']['buyer_id']
        else:
            known = c.one('SELECT 1 AS x FROM buyer_agents WHERE buyer_id=?', (party_id,))
            owner = party_id if known is not None else None
    if owner is not None:
        require_owner(user, owner)


def request_guard(database, user: CurrentUser, request_id: str) -> None:
    """Approval requests belong to whoever owns their party."""
    with database.tx() as c:
        row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='approval.requested'", (request_id,))
    if row is not None:
        from marketplace.db import loads
        party_guard(database, user, loads(row['payload'])['party_id'])
