"""Explicit loopback-only OAuth/schema verification; no catalog/cart/order calls.

Run python -m marketplace.verify_zepto. Open the URL in .data/zepto-start-url.
Tokens are encrypted in memory and discarded when the process exits. The tool
catalog is saved privately in .data/zepto-tools.json for manual adapter review.
"""
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from marketplace.basket_repository import MemoryBasketRepository
from marketplace.zepto_connection import ZeptoConnections
from marketplace.zepto_provider import ZeptoProvider
from commerce.discovery.providers import ProviderError


def create_app():
    import json
    root = Path(__file__).resolve().parents[1] / '.data'
    root.mkdir(mode=0o700, exist_ok=True)
    start_key = secrets.token_urlsafe(32)
    repo = MemoryBasketRepository()
    port = int(os.environ.get('ZEPTO_VERIFY_PORT', '8012'))
    redirect = os.environ.get('ZEPTO_REDIRECT_URI', f'http://localhost:{port}/oauth/callback')
    connections = ZeptoConnections(repo, Fernet.generate_key(), redirect)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    url_file = root / 'zepto-start-url'
    url_file.write_text(f'http://localhost:{port}/start/' + start_key)
    url_file.chmod(0o600)

    @app.get('/start/{key}')
    async def start(key: str):
        if not secrets.compare_digest(key, start_key):
            raise HTTPException(404)
        session = secrets.token_urlsafe(32)
        try:
            result = await connections.connect('verification-owner', session)
        except ProviderError as exc:
            raise HTTPException(409, exc.code) from None
        response = RedirectResponse(result['authorization_url'])
        response.set_cookie('relay_verify_session', session, httponly=True, samesite='lax', max_age=600)
        return response

    @app.get('/oauth/callback')
    @app.get('/callback')
    async def callback(request: Request, state: str = '', code: str = '', iss: str = ''):
        try:
            await connections.callback(state, code, request.cookies.get('relay_verify_session'), iss)
            tools = await ZeptoProvider(connections).inspect('verification-owner')
            destination = root / 'zepto-tools.json'
            destination.write_text(json.dumps(tools, indent=2))
            destination.chmod(0o600)
        except ProviderError as exc:
            raise HTTPException(409, exc.code) from None
        response = HTMLResponse('<h1>Zepto connection verified</h1><p>The tool schemas have been saved locally for review. No searches, cart changes or orders were made. You can return to the chat.</p>')
        response.delete_cookie('relay_verify_session')
        return response

    return app


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(create_app(), host='127.0.0.1', port=int(os.environ.get('ZEPTO_VERIFY_PORT', '8012')), access_log=False)
