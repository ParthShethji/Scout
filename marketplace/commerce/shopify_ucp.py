"""Shopify stores as a ``CartProvider`` (marketplace.core.contracts) over the Universal Commerce Protocol (UCP).

A UCP store advertises ``/.well-known/ucp``; the document lists its MCP endpoint (normally ``/api/ucp/mcp``) under
``ucp.services["dev.ucp.shopping"]`` (the entry whose ``transport`` is ``mcp``) and its capabilities under
``ucp.capabilities``. Tools used: ``search_catalog`` (catalog), ``create_cart`` / ``update_cart`` / ``get_cart``
(cart). Carts are guest carts: no login. Every call carries ``meta["ucp-agent"].profile`` = Scout's agent profile URL.
``update_cart`` has PUT semantics (the full ``line_items`` list is resent each time).

Specs: https://shopify.dev/docs/agents/carts-and-checkout/cart-mcp, .../get-started/build-a-cart and
.../catalog/storefront-catalog. Amounts are minor units (``{"amount": 1899, "currency": "USD"}`` = $18.99). INR
amounts are already paise; USD cents are converted at ``SCOUT_INR_PER_USD`` (default 85); other currencies are
skipped (search) or refused as ``schema_incompatible`` (cart).

Scout creates these carts, so every line is Scout-managed (nothing of a user's to preserve). The cart id per
(owner, store) lives in the injected ``carts`` mapping, in-memory by default: Lane I persists this.

Only search_catalog / create_cart / update_cart / get_cart are reachable (``_tool`` is an allow-list). Checkout and
payment tools (``create_checkout``, ``complete_checkout``...) are never called: payment happens only through
Scout's Stripe sandbox stand-in payee.

Safety: https only; the host (and the advertised MCP host) is resolved and refused if any address is private,
loopback, link-local, reserved or multicast; no redirects; 10 s timeout; 1 MiB response cap. Resolution happens
before connecting, so a DNS-rebinding race is not closed (acceptable for the hackathon).

Discover stores: ``python -m marketplace.commerce.shopify_ucp --discover shop1.com shop2.com``.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
from collections.abc import MutableMapping
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import httpx
from pydantic import BaseModel

from marketplace.core.contracts import Cart, CartItem, ProviderError
from marketplace.zepto_cart import cart_hash

MAX_RESPONSE_BYTES = 1_000_000
TIMEOUT_SECONDS = 10.0
MAX_LINE_QUANTITY = 20
CART_CAPABILITY = 'dev.ucp.shopping.cart'
ALLOWED_TOOLS = frozenset({'search_catalog', 'create_cart', 'update_cart', 'get_cart'})
CHECKOUT_TOOLS = frozenset({'create_checkout', 'update_checkout', 'get_checkout', 'complete_checkout', 'cancel_checkout'})
STORES_FILE = Path(__file__).resolve().parents[2] / 'fixtures' / 'shopify_stores.json'
_HOST = re.compile(r'^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$|^\[?[0-9a-f:.]+\]?$')


class UcpProfile(BaseModel):
    domain: str
    mcp_url: str
    capabilities: list[str]


def _unavailable(message: str) -> ProviderError:
    return ProviderError('unavailable', message)


def _default_resolver(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]


async def _check_host(host: str, resolver) -> None:
    """Refuse hosts that resolve to anything but a public address."""
    try:
        ips = [host.strip('[]')] if _HOST.match(host) and (':' in host or host.replace('.', '').isdigit()) \
            else await asyncio.to_thread(resolver, host)
        if not ips:
            raise OSError('no address')
        for ip in ips:
            addr = ipaddress.ip_address(ip.split('%')[0])
            if getattr(addr, 'ipv4_mapped', None) is not None:
                addr = addr.ipv4_mapped
            if not addr.is_global:
                raise _unavailable(f'refusing non-public host {host}')
    except ProviderError:
        raise
    except (OSError, ValueError):
        raise _unavailable(f'cannot resolve {host}') from None


def _clean_domain(domain: str) -> str:
    domain = domain.strip().lower()
    if '://' in domain:
        if not domain.startswith('https://'):
            raise _unavailable('only https stores are allowed')
        domain = domain[len('https://'):]
    domain = domain.rstrip('/')
    if not _HOST.match(domain) or domain == 'localhost' or domain.endswith(('.localhost', '.local', '.internal')):
        raise _unavailable(f'invalid or non-public store host {domain!r}')
    return domain


async def _http(client: httpx.AsyncClient, method: str, url: str, **kw) -> tuple[int, bytes]:
    """One request with the size cap; (status, body). Network failures become ProviderError('unavailable')."""
    try:
        async with client.stream(method, url, **kw) as response:
            body = b''
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise _unavailable('response too large')
            return response.status_code, body
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise _unavailable(f'{type(error).__name__}') from None


def _client(transport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=False,
                             headers={'accept': 'application/json'})


async def discover(domain: str, *, transport=None, resolver=None) -> UcpProfile | None:
    """Read ``https://{domain}/.well-known/ucp``. None if the store doesn't advertise a usable UCP MCP endpoint;
    ``ProviderError('unavailable')`` for a non-https / non-public host, an unsafe advertised endpoint or a network error."""
    resolver = resolver or _default_resolver
    host = _clean_domain(domain)
    await _check_host(host, resolver)
    async with _client(transport) as client:
        status, body = await _http(client, 'GET', f'https://{host}/.well-known/ucp')
    if status != 200:
        return None
    try:
        ucp = json.loads(body)['ucp']
        entries = ucp['services']['dev.ucp.shopping']
        endpoint = next(e['endpoint'] for e in entries if e.get('transport') == 'mcp')
        capabilities = sorted(ucp.get('capabilities') or {})
        url = httpx.URL(endpoint)
    except (ValueError, KeyError, TypeError, StopIteration, AttributeError, httpx.InvalidURL):
        return None
    if url.scheme != 'https' or not url.host:
        return None
    await _check_host(url.host, resolver)
    return UcpProfile(domain=host, mcp_url=str(url), capabilities=capabilities)


def _paise(amount, currency, inr_per_usd: Decimal) -> int | None:
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        return None
    if currency == 'INR':
        return amount
    if currency == 'USD':
        return int((Decimal(amount) * inr_per_usd).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return None


class ShopifyUcpProvider:
    name = 'shopify'

    def __init__(self, stores: list[str], *, transport=None, agent_profile_url: str,
                 carts: MutableMapping[tuple[str, str], str] | None = None, inr_per_usd: Decimal | None = None,
                 resolver=None):
        self.stores = [_clean_domain(s) for s in stores]
        self.transport, self.agent_profile_url = transport, agent_profile_url
        self.carts = {} if carts is None else carts  # (owner, domain) -> cart id; Lane I persists this
        raw = inr_per_usd if inr_per_usd is not None else os.environ.get('SCOUT_INR_PER_USD', '85')
        try:
            rate = Decimal(str(raw))
        except ArithmeticError:
            raise ValueError(f'SCOUT_INR_PER_USD must be a positive number, got {raw!r}') from None
        if not rate.is_finite() or rate <= 0:
            raise ValueError(f'SCOUT_INR_PER_USD must be a positive number, got {raw!r}')
        self.inr_per_usd = rate
        self.resolver = resolver
        self._profiles: dict[str, UcpProfile] = {}

    # --- UCP plumbing ---------------------------------------------------------------------------
    async def _profile(self, domain: str) -> UcpProfile:
        if domain not in self._profiles:
            profile = await discover(domain, transport=self.transport, resolver=self.resolver)
            if profile is None or CART_CAPABILITY not in profile.capabilities:
                raise _unavailable(f'{domain} does not advertise UCP carts')
            self._profiles[domain] = profile
        return self._profiles[domain]

    async def _tool(self, profile: UcpProfile, name: str, arguments: dict) -> dict:
        """Call one allow-listed UCP tool; returns its structuredContent."""
        if name not in ALLOWED_TOOLS:
            raise _unavailable(f'tool {name} is not allowed')
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': name, 'arguments': {'meta': {'ucp-agent': {'profile': self.agent_profile_url}}, **arguments}}}
        try:
            await _check_host(httpx.URL(profile.mcp_url).host, self.resolver or _default_resolver)  # DNS may have changed
        except httpx.InvalidURL:
            raise _unavailable('invalid MCP endpoint') from None
        async with _client(self.transport) as client:
            status, body = await _http(client, 'POST', profile.mcp_url, json=payload)
        if status != 200:
            raise _unavailable(f'{profile.domain} answered HTTP {status}')
        try:
            message = json.loads(body)
        except ValueError:
            raise ProviderError('schema_incompatible', 'non-JSON UCP response') from None
        if not isinstance(message, dict):
            raise ProviderError('schema_incompatible', 'unexpected UCP response')
        if 'error' in message:
            raise _unavailable(f'{profile.domain}: {name} failed')
        result = message.get('result')
        if not isinstance(result, dict) or result.get('isError'):
            raise _unavailable(f'{profile.domain}: {name} failed')
        content = result.get('structuredContent')
        if not isinstance(content, dict):
            raise ProviderError('schema_incompatible', 'missing structuredContent')
        return content

    def _parse_cart(self, content: dict) -> tuple[str | None, list[dict], bool]:
        """(cart id, lines, not_found). Line: {variant, title, quantity, unit_price_paise}."""
        cart = content.get('cart')
        if not isinstance(cart, dict):
            raise ProviderError('schema_incompatible', 'missing cart')
        messages = cart.get('messages') or []
        if any(isinstance(m, dict) and m.get('type') == 'error' and m.get('code') == 'not_found' for m in messages):
            return None, [], True
        if any(isinstance(m, dict) and m.get('type') == 'error' for m in messages):
            raise _unavailable('store reported a cart error')
        rows = cart.get('line_items')
        if not isinstance(rows, list) or not isinstance(cart.get('id'), str):
            raise ProviderError('schema_incompatible', 'malformed cart')
        lines = []
        for row in rows:
            try:
                variant, quantity = row['item']['id'], row['quantity']
                price = _paise(row['item']['price'], cart.get('currency'), self.inr_per_usd)
                title = row['item'].get('title') or variant
            except (KeyError, TypeError, AttributeError):
                raise ProviderError('schema_incompatible', 'malformed cart line') from None
            if (not isinstance(variant, str) or isinstance(quantity, bool) or not isinstance(quantity, int)
                    or quantity < 0 or price is None):
                raise ProviderError('schema_incompatible', 'malformed cart line')
            if quantity:
                lines.append(dict(variant=variant, title=str(title), quantity=quantity, unit_price_paise=price))
        return cart['id'], lines, False

    # --- CartProvider ---------------------------------------------------------------------------
    async def search(self, owner: str, phrase: str, limit: int = 10) -> list[CartItem]:
        async def one(domain):
            profile = await self._profile(domain)
            content = await self._tool(profile, 'search_catalog', {'catalog': {'query': phrase}})
            products = content.get('products') or []
            if not isinstance(products, list):
                raise ProviderError('schema_incompatible', 'malformed products')
            out = []
            for product in products:
                variants = product.get('variants') if isinstance(product, dict) else None
                for variant in variants if isinstance(variants, list) else []:
                    try:
                        price = _paise(variant['price']['amount'], variant['price']['currency'], self.inr_per_usd)
                        if price is None or not variant['id'] or not product['id']:
                            continue
                        if (variant.get('availability') or {}).get('available') is False:
                            continue
                        out.append(CartItem(provider=self.name, product_id=product['id'], variant_id=variant['id'],
                                            title=str(variant.get('title') or product.get('title') or variant['id']),
                                            unit_price_paise=price, quantity=1, merchant=domain))
                    except (KeyError, TypeError, ValueError, AttributeError):  # incl. pydantic ValidationError
                        continue
            return out
        async def safe(domain):
            try:
                return await one(domain)
            except ProviderError:
                raise
            except Exception:  # malformed store data must not break the other stores
                raise ProviderError('schema_incompatible', f'{domain}: malformed catalog response') from None
        results = await asyncio.gather(*(safe(d) for d in self.stores), return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors and len(errors) == len(results):
            raise errors[0]
        return [i for r in results if not isinstance(r, BaseException) for i in r][:limit]

    async def set_items(self, owner: str, items: list[CartItem]) -> Cart:
        wanted: dict[str, dict[str, tuple[int, str]]] = {}
        missing = []
        for item in items:
            if (item.merchant not in self.stores or not item.variant_id or type(item.quantity) is not int
                    or not 1 <= item.quantity <= MAX_LINE_QUANTITY):
                missing.append(item.title)
                continue
            lines = wanted.setdefault(item.merchant, {})
            quantity = lines.get(item.variant_id, (0, ''))[0] + item.quantity
            if quantity > MAX_LINE_QUANTITY:
                missing.append(item.title)
                continue
            lines[item.variant_id] = (quantity, item.title)
        items_out = []
        for domain in self.stores:
            key = (owner, domain)
            lines = wanted.get(domain, {})
            if not lines and key not in self.carts:
                continue
            profile = await self._profile(domain)
            line_items = [{'quantity': q, 'item': {'id': v}} for v, (q, _) in sorted(lines.items())]
            cart_id, parsed, gone = None, [], True
            if key in self.carts:
                content = await self._tool(profile, 'update_cart', {'id': self.carts[key], 'cart': {'line_items': line_items}})
                cart_id, parsed, gone = self._parse_cart(content)
            if gone:
                self.carts.pop(key, None)
                if not line_items:
                    continue
                cart_id, parsed, gone = self._parse_cart(await self._tool(profile, 'create_cart', {'cart': {'line_items': line_items}}))
                if gone:
                    raise _unavailable(f'{domain} would not create a cart')
            self.carts[key] = cart_id
            returned = {l['variant'] for l in parsed}
            missing += [t for v, (_, t) in lines.items() if v not in returned]
            items_out += self._items(domain, parsed)
        return self._cart(items_out, missing)

    async def view(self, owner: str) -> Cart:
        items_out = []
        for domain in self.stores:
            key = (owner, domain)
            if key not in self.carts:
                continue
            content = await self._tool(await self._profile(domain), 'get_cart', {'id': self.carts[key]})
            cart_id, parsed, gone = self._parse_cart(content)
            if gone:
                self.carts.pop(key, None)
                continue
            items_out += self._items(domain, parsed)
        return self._cart(items_out, [])

    def _items(self, domain, lines) -> list[CartItem]:
        return [CartItem(provider=self.name, product_id=l['variant'], variant_id=l['variant'], title=l['title'],
                         unit_price_paise=l['unit_price_paise'], quantity=l['quantity'], merchant=domain)
                for l in lines]

    def _cart(self, items: list[CartItem], missing: list[str]) -> Cart:
        items = sorted(items, key=lambda i: (i.merchant, i.variant_id or ''))
        subtotal = sum(i.unit_price_paise * i.quantity for i in items)
        raw = dict(items=[dict(product_variant_id=f'{i.merchant}|{i.variant_id}', store_product_id=i.product_id,
                               quantity=i.quantity, unit_price_paise=i.unit_price_paise) for i in items],
                   subtotal_paise=subtotal)
        return Cart(provider=self.name, items=items, subtotal_paise=subtotal, content_hash=cart_hash(raw), missing=missing)


async def _discover_all(domains: list[str]) -> list[dict]:
    found = []
    for domain in domains:
        try:
            profile = await discover(domain)
        except ProviderError as error:
            print(f'{domain}: skipped ({error})')
            continue
        if profile and CART_CAPABILITY in profile.capabilities:
            print(f'{domain}: ok {profile.mcp_url}')
            found.append(profile.model_dump())
        else:
            print(f'{domain}: no UCP cart capability')
    return found


if __name__ == '__main__':
    import sys
    if '--discover' not in sys.argv or len(sys.argv) < 3:
        raise SystemExit('usage: python -m marketplace.commerce.shopify_ucp --discover <domain> [<domain> ...]')
    stores = asyncio.run(_discover_all([a for a in sys.argv[1:] if a != '--discover']))
    if stores:
        STORES_FILE.parent.mkdir(exist_ok=True)
        STORES_FILE.write_text(json.dumps(stores, indent=2) + '\n')
        print(f'wrote {len(stores)} stores to {STORES_FILE}')
