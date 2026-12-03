"""Authenticated basket API. Run with uvicorn marketplace.basket_api:create_app --factory."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import Field

from commerce.discovery.contracts import Contract, LineRequest
from commerce.discovery.coordinator import Coordinator
from commerce.discovery.interpretation import OllamaInterpreter, interpret_request
from commerce.discovery.providers import UnavailableProvider
from marketplace.basket_auth import TokenOwners
from marketplace.basket_repository import PostgresBasketRepository
from marketplace.basket_service import BasketService, Conflict

log = logging.getLogger(__name__)


class RedactOAuthQuery(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            target = record.args[2]
            if target.split('?', 1)[0] in {'/callback', '/oauth/callback', '/api/basket/providers/zepto/callback', '/api/basket/providers/instamart/callback'}:
                record.args = (*record.args[:2], target.split('?', 1)[0], *record.args[3:])
        return True


class Command(Contract):
    revision: int = Field(ge=0)


class BuyingAction(Command):
    action: str
    thread_id: str | None = None


class DeliveryAddress(Command):
    address_id: str = Field(min_length=1, max_length=200)


class AddLines(Command):
    lines: list[LineRequest] = Field(min_length=1, max_length=50)


class NaturalRequest(Command):
    text: str = Field(min_length=1, max_length=4000)
    location: str | None = None


class EditLine(Command):
    request: LineRequest | None = None
    archive: bool = False


class Search(Command):
    line_ids: list[str] = Field(min_length=1, max_length=50)
    mode: str = 'search'


class Allocation(Contract):
    snapshot_id: str
    quantity: int = Field(gt=0, strict=True)


class Select(Command):
    allocations: list[Allocation] = Field(min_length=1)


class Budget(Command):
    budget_paise: int | None = Field(default=None, gt=0, strict=True)


from marketplace.models import Limits


class P2PEntry(Command):
    limits: Limits


def create_app(repository=None, providers=None, auth=None, interpreter=None, run_worker=True, connections=None,
               matcher=None, validation=None, instamart_connections=None):
    access_logger = logging.getLogger('uvicorn.access')
    if not any(isinstance(f, RedactOAuthQuery) for f in access_logger.filters):
        access_logger.addFilter(RedactOAuthQuery())
    if repository is None:
        from marketplace.db import Database
        repository = PostgresBasketRepository(Database())
    if connections is None and os.environ.get('BASKET_CONNECTION_KEY') and os.environ.get('ZEPTO_REDIRECT_URI'):
        from marketplace.zepto_connection import ZeptoConnections
        connections = ZeptoConnections(repository, os.environ['BASKET_CONNECTION_KEY'], os.environ['ZEPTO_REDIRECT_URI'])
    if instamart_connections is None and os.environ.get('BASKET_CONNECTION_KEY') and os.environ.get('INSTAMART_REDIRECT_URI'):
        from marketplace.instamart_connection import InstamartConnections
        instamart_connections = InstamartConnections(repository, os.environ['BASKET_CONNECTION_KEY'], os.environ['INSTAMART_REDIRECT_URI'])
    connection_registry = {k: v for k, v in {'zepto': connections, 'instamart': instamart_connections}.items() if v is not None}
    if providers is None:
        from marketplace.basket_p2p import MarketplaceProvider
        if connections:
            from pathlib import Path
            from marketplace.zepto_provider import ZeptoProvider
            from marketplace.zepto_live import LiveZeptoProvider
            path = os.environ.get('ZEPTO_REVIEWED_CONTRACT')
            contract = json.loads(Path(path).read_text()) if path else None
            zepto = ZeptoProvider(connections, contract) if contract else LiveZeptoProvider(connections)
        else:
            zepto = UnavailableProvider('zepto', 'quick_commerce', 'connection_setup_required')
        if instamart_connections:
            from marketplace.instamart_provider import InstamartProvider
            instamart = InstamartProvider(instamart_connections)
        else:
            instamart = UnavailableProvider('instamart', 'quick_commerce', 'connection_setup_required')
        providers = [zepto, instamart, MarketplaceProvider(repository.db)]
    if validation is None:
        from commerce.discovery.validation import OptionalValidation, OllamaReview, OllamaValidator, CLMValidator
        backend = os.environ.get('BASKET_VALIDATOR', 'off')
        reviewer_model = os.environ.get('BASKET_AMBIGUITY_MODEL')
        base_url = os.environ.get('OLLAMA_BASE_URL', 'http://127.0.0.1:11434')
        reviewer = OllamaReview(reviewer_model, base_url) if reviewer_model else None
        if backend == 'clm':
            factory = lambda: CLMValidator(os.environ.get('CLM_BASE_URL', 'http://127.0.0.1:8700'),
                os.environ.get('CLM_MODEL', 'clm-latest'), os.environ.get('CLM_API_KEY'))
        elif backend == 'small_model':
            factory = lambda: OllamaValidator(os.environ.get('BASKET_VALIDATOR_MODEL', 'gemma4:e2b'), base_url)
        else:
            factory = None
        validation = OptionalValidation(backend, reviewer, factory)
    service = BasketService(repository, Coordinator(providers, matcher=matcher), validation=validation)
    authenticate = auth or TokenOwners()
    if interpreter is None and os.environ.get('BASKET_INTERPRETER_MODEL'):
        interpreter = OllamaInterpreter(os.environ['BASKET_INTERPRETER_MODEL'],
            os.environ.get('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'))

    async def worker():
        while True:
            try:
                owners = await asyncio.to_thread(repository.pending_owners)
                await asyncio.gather(*(service.run_pending(owner) for owner in owners))
            except Exception:
                log.error('Basket worker iteration failed; durable work will be retried')
            await asyncio.sleep(.5)

    @asynccontextmanager
    async def lifespan(app):
        # Schema initialization and seeding are explicit CLI operations.
        task = asyncio.create_task(worker()) if run_worker else None
        yield
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title='Scout global basket', lifespan=lifespan)
    app.state.basket_service = service

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse(status_code=409, content={'detail': str(exc)})

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse(status_code=422, content={'detail': str(exc)})

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse(status_code=404, content={'detail': 'Resource not found'})

    from commerce.discovery.providers import ProviderError

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return JSONResponse(status_code=409, content={'detail': exc.code})

    @app.get('/api/basket')
    def current(owner=Depends(authenticate)):
        return service.read(owner)

    @app.post('/api/basket/lines', status_code=201)
    def add(data: AddLines, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.add(owner, idempotency_key, data.revision, data.lines)

    @app.post('/api/basket/requests', status_code=201)
    async def natural(data: NaturalRequest, idempotency_key: str = Header(), owner=Depends(authenticate)):
        # Check completed retries before doing model work. Persistence prevents
        # duplicate additions, even if competing processes interpret concurrently.
        basket = repository.read(owner)
        cache_key = 'natural:' + idempotency_key
        payload = dict(command='natural', text=data.text, location=data.location)
        saved = basket['commands'].get(cache_key)
        if saved:
            return service._command(owner, cache_key, payload, data.revision, lambda b: {})
        if data.revision != basket['revision']:
            raise Conflict('Basket revision changed; reload before adding')
        lines, assessment = await interpret_request(data.text, location=data.location, interpreter=interpreter)
        # One atomic command adds interpreted lines and stores the call accounting.
        from commerce.discovery.contracts import identity
        from marketplace.basket_service import emit
        def action(basket):
            ids = []
            for request in lines:
                line_id = identity()
                basket['lines'][line_id] = dict(line_id=line_id, revision=1, request=request.model_dump(mode='json'),
                    archived=False, discovery='not_started', selection='unselected', handoff='not_ready',
                    candidates=[], allocations=[], attempts=[], assessments=[dict(stage='interpretation', **assessment)],
                    cursor=0, active_operation=None)
                ids.append(line_id)
            emit(basket, 'lines.added', line_ids=ids, interpretation_calls=assessment['interpretation'])
            return {'line_ids': ids, 'interpretation': assessment}
        return service._command(owner, cache_key, payload, data.revision, action)

    @app.post('/api/basket/lines/{line_id}')
    def edit(line_id: str, data: EditLine, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.edit(owner, idempotency_key, data.revision, line_id, data.request, data.archive)

    @app.post('/api/basket/budget')
    def budget(data: Budget, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.set_budget(owner, idempotency_key, data.revision, data.budget_paise)

    @app.post('/api/basket/discovery', status_code=202)
    def search(data: Search, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.start(owner, idempotency_key, data.revision, data.line_ids, data.mode)

    @app.get('/api/basket/operations/{operation_id}')
    def operation(operation_id: str, owner=Depends(authenticate)):
        op = repository.read(owner)['operations'].get(operation_id)
        if not op:
            raise HTTPException(404, 'Operation not found')
        return {k: v for k, v in op.items() if k not in {'lease_token'}}

    @app.post('/api/basket/operations/{operation_id}/cancel')
    def cancel(operation_id: str, data: Command, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.cancel(owner, idempotency_key, data.revision, operation_id)

    @app.post('/api/basket/lines/{line_id}/selection')
    def select(line_id: str, data: Select, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return service.select(owner, idempotency_key, data.revision, line_id, [a.model_dump() for a in data.allocations])

    @app.post('/api/basket/groups/{group_id}/handoff')
    async def handoff(group_id: str, data: Command, idempotency_key: str = Header(), owner=Depends(authenticate)):
        return await service.handoff(owner, idempotency_key, data.revision, group_id)

    @app.post('/api/basket/lines/{line_id}/p2p-need', status_code=201)
    def p2p_entry(line_id: str, data: P2PEntry, idempotency_key: str = Header(), owner=Depends(authenticate)):
        from marketplace.basket_p2p_handoff import prepare_p2p
        return prepare_p2p(service, owner, idempotency_key, data.revision, line_id, data.limits)

    @app.get('/api/basket/lines/{line_id}/buying')
    def buying_status(line_id: str, owner=Depends(authenticate)):
        from marketplace.basket_buying import buying
        return buying(service, owner, line_id)

    @app.post('/api/basket/lines/{line_id}/buying')
    def buying_action(line_id: str, data: BuyingAction, idempotency_key: str = Header(), owner=Depends(authenticate)):
        from marketplace.basket_buying import buying
        return buying(service, owner, line_id, key=idempotency_key, revision=data.revision,
                      action=data.action, thread_id=data.thread_id)

    @app.get('/api/basket/events')
    def events(after: int = 0, owner=Depends(authenticate)):
        return [e for e in repository.read(owner)['events'] if e['sequence'] > after]

    @app.get('/api/basket/events/stream')
    async def stream(after: int = 0, owner=Depends(authenticate)):
        async def generate():
            cursor = after
            # Finite streams allow credential revocation to take effect on reconnect.
            for _ in range(30):
                basket = await asyncio.to_thread(repository.read, owner)
                for event in basket['events']:
                    if event['sequence'] > cursor:
                        cursor = event['sequence']
                        yield f'id: {cursor}\ndata: {json.dumps(event)}\n\n'
                yield ': heartbeat\n\n'
                await asyncio.sleep(1)
        return StreamingResponse(generate(), media_type='text/event-stream', headers={'Cache-Control': 'no-store'})

    @app.get('/api/basket/providers')
    def provider_status(owner=Depends(authenticate)):
        return [{'provider_id': p.provider_id, 'tier': p.tier,
                 'state': connection_registry[p.provider_id].status(owner)['state'] if p.provider_id in connection_registry else
                    p.reason if isinstance(p, UnavailableProvider) else 'configured',
                 'can_connect': p.provider_id in connection_registry,
                 'delivery': ({k: v for k, v in (connection_registry[p.provider_id].record(owner) or {}).get('delivery', {}).items()
                               if k in {'label', 'city'}} if p.provider_id in connection_registry else None),
                 'simulation': p.provider_id.startswith('demo-')} for p in providers]

    def connection_service(provider_id='zepto'):
        if provider_id not in connection_registry:
            raise HTTPException(409, 'Configure the encryption key and provider callback URI first')
        return connection_registry[provider_id]

    @app.post('/api/basket/providers/{provider_id}/connect')
    async def connect(provider_id: str, data: Command, request: Request, idempotency_key: str = Header(), owner=Depends(authenticate)):
        import secrets
        conn = connection_service(provider_id)
        payload = dict(command=provider_id+'_connect')
        saved = repository.read(owner)
        if idempotency_key in saved['commands']:
            return service._command(owner, idempotency_key, payload, data.revision, lambda b: {})
        if saved['revision'] != data.revision:
            raise Conflict('Basket revision changed')
        browser_session = request.cookies.get('relay_oauth_session' if provider_id == 'zepto' else 'relay_oauth_session_'+provider_id) or secrets.token_urlsafe(32)
        def commit(row, result):
            def apply(basket):
                basket.setdefault('provider_connections', {})[provider_id] = row
                return result
            return service._command(owner, idempotency_key, payload, data.revision, apply)
        result = await conn.connect(owner, browser_session, commit=commit)
        response = JSONResponse(result)
        response.set_cookie('relay_oauth_session' if provider_id == 'zepto' else 'relay_oauth_session_'+provider_id, browser_session, max_age=600,
                            httponly=True, secure=conn.redirect_uri.startswith('https:'), samesite='lax')
        return response

    @app.get('/api/basket/providers/{provider_id}/callback')
    async def callback(request: Request, provider_id: str, state: str = '', code: str = '', iss: str = ''):
        result = await connection_service(provider_id).callback(state, code, request.cookies.get('relay_oauth_session' if provider_id == 'zepto' else 'relay_oauth_session_'+provider_id), iss)
        response = HTMLResponse('<!doctype html><title>Shopping account connected</title><h1>Shopping account connected</h1>'
                                '<p>Close this tab and return to your basket to choose a delivery address.</p>',
                                headers={'Cache-Control': 'no-store'})
        response.delete_cookie('relay_oauth_session' if provider_id == 'zepto' else 'relay_oauth_session_'+provider_id)
        return response

    @app.post('/api/basket/providers/{provider_id}/disconnect')
    async def disconnect(provider_id: str, data: Command, idempotency_key: str = Header(), owner=Depends(authenticate)):
        conn = connection_service(provider_id)
        payload = dict(command=provider_id+'_disconnect')
        saved = repository.read(owner)
        if idempotency_key in saved['commands']:
            return service._command(owner, idempotency_key, payload, data.revision, lambda b: {})
        if saved['revision'] != data.revision:
            raise Conflict('Basket revision changed')
        from commerce.discovery.contracts import identity
        old = {}
        def detach(basket):
            old.update(basket.get('provider_connections', {}).get(provider_id) or {})
            basket.setdefault('provider_connections', {})[provider_id] = dict(
                connection_id=identity(), status='disconnected')
            return dict(state='disconnected', remote_revocation_confirmed=False)
        result = service._command(owner, idempotency_key, payload, data.revision, detach)
        if old:
            revoked = await conn.revoke(old)
            def complete(basket):
                saved_result = basket['commands'][idempotency_key]['result']
                saved_result.update(revoked)
                return saved_result
            result = repository.mutate(owner, complete)
        return result

    @app.get('/api/basket/providers/{provider_id}/schema')
    async def inspect_schema(provider_id: str, owner=Depends(authenticate)):
        provider = service.coordinator.providers.get(provider_id)
        if not hasattr(provider, 'inspect'):
            raise HTTPException(409, 'Provider connection setup is required')
        return await provider.inspect(owner)

    def live_provider(provider_id):
        provider = service.coordinator.providers.get(provider_id)
        if not hasattr(provider, 'addresses'):
            raise HTTPException(409, 'Provider address selection is unavailable in this configuration')
        return provider

    @app.get('/api/basket/providers/{provider_id}/addresses')
    async def addresses(provider_id: str, owner=Depends(authenticate)):
        return JSONResponse(await live_provider(provider_id).addresses(owner), headers={'Cache-Control': 'no-store'})

    @app.post('/api/basket/providers/{provider_id}/address')
    async def address(provider_id: str, data: DeliveryAddress, idempotency_key: str = Header(), owner=Depends(authenticate)):
        payload = dict(command=provider_id+'_address', address_id=data.address_id)
        saved = repository.read(owner)
        if idempotency_key in saved['commands']:
            return service._command(owner, idempotency_key, payload, data.revision, lambda b: {})
        if saved['revision'] != data.revision:
            raise Conflict('Basket revision changed')
        def commit(connection_id, delivery):
            def apply(basket):
                row = basket['provider_connections'][provider_id]
                if row['connection_id'] != connection_id or row['status'] not in {'reviewed', 'connected_unreviewed'}:
                    raise ProviderError('connection_changed')
                row.update(delivery=delivery, status='reviewed')
                # Existing selections need a fresh search when their address changes.
                for line in basket['lines'].values():
                    if any(c['offer']['provider_id'] == provider_id for c in line['candidates']):
                        line.update(selection='stale', handoff='not_ready')
                return {'label': delivery['label'], 'city': delivery['city']}
            return service._command(owner, idempotency_key, payload, data.revision, apply)
        return await live_provider(provider_id).choose_address(owner, data.address_id, commit)

    @app.get('/oauth/callback')
    @app.get('/callback')
    async def legacy_callback(request: Request, state: str = '', code: str = '', iss: str = ''):
        import hashlib
        digest = hashlib.sha256(state.encode()).hexdigest()
        matches = [p for p in connection_registry if repository.connection_owner(digest, p) is not None]
        if len(matches) != 1:
            raise ProviderError('invalid_oauth_state')
        return await callback(request, matches[0], state, code, iss)

    return app
