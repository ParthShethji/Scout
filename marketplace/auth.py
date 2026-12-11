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


def party_guard(database, user: CurrentUser, party_id: str, *, strict: bool = False) -> None:
    """403 unless the user owns the planned party/task (or a buyer-keyed party id).

    An id with no owner on record (nothing planned, no such buyer) is 404 when ``strict`` (write
    paths: nobody may claim an id nobody owns yet) and otherwise passes to the route's own 404.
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
    if owner is None:
        if strict:
            raise HTTPException(404, 'Not found')
        return
    require_owner(user, owner)


def request_guard(database, user: CurrentUser, request_id: str) -> None:
    """Approval requests belong to whoever owns their party."""
    with database.tx() as c:
        row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='approval.requested'", (request_id,))
    if row is None:
        raise HTTPException(404, 'Approval request not found')
    from marketplace.db import loads
    party_guard(database, user, loads(row['payload'])['party_id'], strict=True)


def _owner_or_404(database, sql: str, key: str) -> str:
    with database.tx() as c:
        row = c.one(sql, (key,))
    if row is None:
        raise HTTPException(404, 'Record not found')
    return row['buyer_id']


def need_guard(database, user: CurrentUser, need_id: str) -> None:
    require_owner(user, _owner_or_404(database, 'SELECT buyer_id FROM needs WHERE need_id=?', need_id))


def rfq_guard(database, user: CurrentUser, rfq_id: str) -> None:
    require_owner(user, _owner_or_404(
        database, 'SELECT n.buyer_id FROM rfqs r JOIN needs n ON n.need_id=r.need_id WHERE r.rfq_id=?', rfq_id))


def thread_guard(database, user: CurrentUser, thread_id: str) -> None:
    require_owner(user, _owner_or_404(
        database, 'SELECT n.buyer_id FROM threads t JOIN rfqs r ON r.rfq_id=t.rfq_id '
                  'JOIN needs n ON n.need_id=r.need_id WHERE t.thread_id=?', thread_id))


def deal_guard(database, user: CurrentUser, deal_id: str) -> None:
    require_owner(user, _owner_or_404(
        database, 'SELECT n.buyer_id FROM deals d JOIN needs n ON n.need_id=d.need_id WHERE d.deal_id=?', deal_id))


def operator_only() -> None:
    """Operator actions (deadline sweep) need SCOUT_OPERATOR=1 in the server environment."""
    import os
    if os.environ.get('SCOUT_OPERATOR') != '1':
        raise HTTPException(403, 'Operator only')
