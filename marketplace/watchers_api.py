"""Watcher routes (I2): /api/watches. Only the owner can create, list or stop their watches.

Errors are ``{"detail": {"code", "message"}}`` with fixed text; request bodies are never echoed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from marketplace.auth import CurrentUser, current_user
from marketplace.watchers import WatchError, WatchService, watch_interval


class WatchIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    phrase: str = Field(min_length=1, max_length=120)
    provider: Literal['zepto', 'instamart', 'shopify']
    target_price_paise: Optional[int] = Field(default=None, gt=0, strict=True)
    restock: bool = False


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {'code': code, 'message': message})


def build_service(db, env=None) -> Optional[WatchService]:
    """The watcher service on the v2 task flow's providers, or None when that flow is not configured
    (SCOUT_TASK_FLOW=v2 and its stores). Used by the routes and the scheduler thread."""
    from marketplace.tasks import TaskService
    from marketplace.tasks_api import flow_options
    options = flow_options(db, env)
    if not options or not options.get('providers'):
        return None
    interval = watch_interval(env)
    return WatchService(db, options['providers'], options['meter'], lambda: datetime.now(timezone.utc),
                        tasks=TaskService(db, **options), min_gap_seconds=interval / 2)


def watchers_router(db, *, service: Optional[WatchService] = None, env=None,
                    service_factory: Optional[Callable[[], Optional[WatchService]]] = None) -> APIRouter:
    router = APIRouter(prefix='/api/watches', tags=['watchers'])
    holder = {'service': service}

    def svc() -> WatchService:
        if holder['service'] is None:
            holder['service'] = (service_factory or (lambda: build_service(db, env)))()
        if holder['service'] is None:
            raise _error(503, 'watchers_unavailable', 'Watchers are not configured on this server')
        return holder['service']

    def refuse(exc: WatchError) -> HTTPException:
        return _error(exc.status, exc.code, exc.message)

    @router.get('')
    def list_watches(user: CurrentUser = Depends(current_user)):
        return svc().list(user.id)

    @router.post('')
    def create_watch(body: dict = Body(default=None), user: CurrentUser = Depends(current_user)):
        try:
            data = WatchIn.model_validate(body if body is not None else {})
        except ValidationError as exc:  # field names only, never the submitted values
            fields = sorted({'.'.join(str(p) for p in e['loc']) or 'body' for e in exc.errors()})
            raise _error(422, 'invalid_request', 'Invalid fields: ' + ', '.join(fields)) from None
        try:
            return svc().create(user.id, data.phrase, data.provider, data.target_price_paise, data.restock)
        except WatchError as exc:
            raise refuse(exc) from None

    @router.delete('/{watch_id}')
    def stop_watch(watch_id: str, user: CurrentUser = Depends(current_user)):
        try:
            svc().stop(watch_id, owner=user.id)
        except WatchError as exc:  # another user's watch is indistinguishable from a missing one
            raise refuse(exc) from None
        return {'ok': True}

    return router
