from contextlib import asynccontextmanager
import asyncio
import logging
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from marketplace.db import Database
from marketplace.models import NeedInput, ProfileInput, RFQInput, QuoteInput, Confirmation, Resolution, Offer
from marketplace.service import Marketplace
from marketplace.user_graph import GraphNeedInput

log=logging.getLogger(__name__)

def create_app(db=None, service=None, task_options=None):
    """``task_options`` go to the task workspace router (e.g. a live x402 ``quote_fetcher`` for the dev server)."""
    database=db or Database()
    from marketplace.llm import configured_agents
    parser,negotiator=configured_agents()
    market=service or Marketplace(database,parser=parser,negotiator=negotiator)
    @asynccontextmanager
    async def lifespan(app):
        # Explicit `python -m marketplace init` and `seed` commands own setup.
        # Starting an API must never populate application inventory implicitly.
        async def deadlines():
            while True:
                try: await asyncio.to_thread(market.expire)
                except Exception: log.error('Deadline sweep failed; retrying on next tick')
                await asyncio.sleep(10)
        task=asyncio.create_task(deadlines())
        yield
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
    app=FastAPI(title='Scout · Agent Marketplace',lifespan=lifespan)
    @app.exception_handler(ValueError)
    async def invalid(request:Request,exc:ValueError):
        return JSONResponse(status_code=409,content={'detail':str(exc)})
    from marketplace.onboarding_api import onboarding_router; app.include_router(onboarding_router(database))
    from marketplace.approvals_api import approvals_router; app.include_router(approvals_router(database))
    from marketplace.party_api import party_router; app.include_router(party_router(database))
    from marketplace.tasks_api import tasks_router; app.include_router(tasks_router(database, **(task_options or {})))
    from marketplace.x402 import create_x402_router; from marketplace.sellers import paid_quote_provider; app.include_router(create_x402_router(paid_quote_provider))
    @app.get('/api/health')
    def health(): return {'status':'ok','database':'postgresql','payments':'mock','agents':type(market.negotiator).__name__}
    @app.get('/api/network')
    def network():
        with database.tx() as c:
            return {'sellers':c.one('SELECT count(*) n FROM agents')['n'],'listings':c.one('SELECT count(*) n FROM listings')['n'],'categories':[str(x['path']) for x in c.all('SELECT path FROM categories ORDER BY path')]}
    @app.post('/api/buyers')
    def buyer(data:ProfileInput): return market.profile(data)
    @app.post('/api/needs')
    def need(data:NeedInput): return market.create_need(data)
    @app.post('/api/integrated/needs')
    def integrated_need(data:GraphNeedInput): return market.create_graph_need(data)
    @app.get('/api/needs/{need_id}/discovery')
    def discovery(need_id:str): return market.discovery(need_id)
    @app.post('/api/needs/{need_id}/rfqs')
    def rfq(need_id:str,data:RFQInput): return market.start_rfq(need_id,**data.model_dump())
    @app.get('/api/rfqs/{rfq_id}')
    def get_rfq(rfq_id:str): return market.rfq(rfq_id)
    @app.post('/api/rfqs/{rfq_id}/mock-quotes')
    def mock_quotes(rfq_id:str): return market.mock_quotes(rfq_id)
    @app.post('/api/rfqs/{rfq_id}/quotes')
    def quote(rfq_id:str,data:QuoteInput): return market.submit_quote(rfq_id,data.listing_id,data.offer)
    @app.post('/api/rfqs/{rfq_id}/unseal')
    def unseal(rfq_id:str): return market.unseal(rfq_id)
    @app.get('/api/rfqs/{rfq_id}/threads')
    def threads(rfq_id:str): return market.threads(rfq_id)
    @app.post('/api/threads/{thread_id}/negotiate')
    def negotiate(thread_id:str): return market.negotiate(thread_id)
    @app.post('/api/threads/{thread_id}/is-acceptable')
    def acceptable(thread_id:str,data:Offer): return {'acceptable':market.is_acceptable(thread_id,data)}
    @app.post('/api/threads/{thread_id}/accept')
    def accept(thread_id:str): return market.accept(thread_id)
    @app.get('/api/deals/{deal_id}')
    def deal(deal_id:str): return market.deal(deal_id)
    @app.post('/api/deals/{deal_id}/hold')
    def hold(deal_id:str,data:Confirmation): return market.hold(deal_id,data.human_approved)
    @app.post('/api/deals/{deal_id}/confirm')
    def confirm(deal_id:str): return market.confirm(deal_id)
    @app.post('/api/deals/{deal_id}/dispute')
    def dispute(deal_id:str): return market.dispute(deal_id)
    @app.post('/api/deals/{deal_id}/resolve')
    def resolve(deal_id:str,data:Resolution): return market.resolve(deal_id,data.action)
    @app.post('/api/deadlines/sweep')
    def sweep(): return market.expire()
    return app

app=create_app()
