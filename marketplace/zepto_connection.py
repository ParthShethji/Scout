"""Owner-bound OAuth for Zepto's official hosted MCP.

Public endpoints verified from its resource/authorization metadata on 2026-10-14.
Tool execution is a separate reviewed-schema boundary in zepto_provider.py.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlparse

import httpx

from commerce.discovery.contracts import identity, now
from commerce.discovery.providers import ProviderError

AUTH = 'https://auth.zepto.co.in'
MCP = 'https://mcp.zepto.co.in/mcp'
RESOURCE = 'https://mcp.zepto.co.in'
SCOPES = 'tools:read dev.ucp.shopping.catalog.search:read dev.ucp.shopping.catalog.lookup:read dev.ucp.common.location.search:read dev.ucp.common.location.lookup:read'
# Opt-in only. Listed in Zepto's public scopes_supported metadata (checked 2026-12-03);
# which scope each cart tool actually requires is unverified until a live cart call.
CART_SCOPES = SCOPES + ' tools:write dev.ucp.shopping.cart:manage'


class ZeptoConnections:
    provider_id = 'zepto'
    auth_url = AUTH
    resource = RESOURCE
    scopes = SCOPES
    revocation_supported = True

    def __init__(self, repository, encryption_key, redirect_uri, *, transport=None, clock=now, scopes=None):
        from cryptography.fernet import Fernet
        if scopes is not None:  # Opt-in widening for Zepto cart; subclasses keep their class scopes.
            if self.provider_id != 'zepto' or scopes not in {SCOPES, CART_SCOPES}:
                raise ValueError('Unreviewed OAuth scopes')
            self.scopes = scopes
        self.cipher = Fernet(encryption_key)
        parsed = urlparse(redirect_uri)
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'}):
            raise ValueError('OAuth callback requires HTTPS or loopback HTTP')
        if parsed.username or parsed.password or parsed.fragment or parsed.query:
            raise ValueError('Invalid OAuth callback')
        self.repository, self.redirect_uri, self.transport, self.clock = repository, redirect_uri, transport, clock

    def seal(self, data):
        return self.cipher.encrypt(json.dumps(data).encode()).decode()

    def open(self, data):
        return json.loads(self.cipher.decrypt(data.encode()))

    async def post(self, path, **kwargs):
        async with httpx.AsyncClient(timeout=10, transport=self.transport, follow_redirects=False) as client:
            response = await client.post(self.auth_url + path, **kwargs)
        if response.status_code >= 400:
            if path == '/register' and response.status_code == 403:
                raise ProviderError('oauth_registration_forbidden')
            raise ProviderError('oauth_request_failed')
        return response.json()

    def record(self, owner):
        return self.repository.read(owner).get('provider_connections', {}).get(self.provider_id)

    def status(self, owner):
        row = self.record(owner)
        return dict(provider_id=self.provider_id, state=row['status'] if row else 'disconnected',
                    connection_id=row['connection_id'] if row else None,
                    schema_fingerprint=row.get('schema_fingerprint') if row else None)

    async def connect(self, owner, browser_session, *, commit=None):
        previous = self.record(owner)
        if previous and previous.get('secret'):
            client = self.open(previous['secret']).get('client')
        else:
            client = None
        if not client:
            client = await self.post('/register', json={
                'client_name': 'Relay discovery', 'redirect_uris': [self.redirect_uri],
                'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
                'token_endpoint_auth_method': 'none', 'scope': self.scopes})
        if not client.get('client_id') or client.get('token_endpoint_auth_method', 'none') != 'none':
            raise ProviderError('unsupported_oauth_registration')
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        connection_id = identity()
        row = dict(connection_id=connection_id, status='connecting',
            state_hash=hashlib.sha256(state.encode()).hexdigest(),
            session_hash=hashlib.sha256(browser_session.encode()).hexdigest(),
            expires_at=(self.clock() + timedelta(minutes=10)).isoformat(),
            secret=self.seal(dict(client=client, verifier=verifier)))
        url = self.auth_url + '/authorize?' + urlencode(dict(response_type='code', client_id=client['client_id'],
            redirect_uri=self.redirect_uri, scope=self.scopes, state=state, code_challenge=challenge,
            code_challenge_method='S256', resource=self.resource))
        result = dict(authorization_url=url, connection_id=connection_id)
        if commit is not None:
            return commit(row, result)
        self.repository.mutate(owner, lambda b: b.setdefault('provider_connections', {}).update({self.provider_id: row}))
        return result

    async def callback(self, state, code, browser_session, issuer):
        from datetime import datetime
        if issuer and issuer != self.auth_url:
            raise ProviderError('invalid_oauth_issuer')
        if not state or not code or not browser_session:
            raise ProviderError('invalid_oauth_callback')
        digest = hashlib.sha256(state.encode()).hexdigest()
        owner = self.repository.connection_owner(digest, self.provider_id)
        if owner is None:
            raise ProviderError('invalid_oauth_state')
        def consume(basket):
            row = basket.get('provider_connections', {}).get(self.provider_id)
            if (not row or row.get('state_hash') != digest or row['status'] != 'connecting'
                or row['session_hash'] != hashlib.sha256(browser_session.encode()).hexdigest()
                or datetime.fromisoformat(row['expires_at']) <= self.clock()):
                raise ProviderError('invalid_oauth_state')
            row['state_hash'] = None
            row['status'] = 'exchanging'
            return dict(row)
        pending = self.repository.mutate(owner, consume)
        secret = self.open(pending['secret'])
        try:
            tokens = await self.post('/token', data=dict(grant_type='authorization_code', code=code,
                client_id=secret['client']['client_id'], redirect_uri=self.redirect_uri,
                code_verifier=secret['verifier'], resource=self.resource))
            if not isinstance(tokens.get('access_token'), str) or tokens.get('token_type', '').lower() != 'bearer':
                raise ProviderError('invalid_oauth_token')
        except Exception:
            def failed(basket):
                row = basket['provider_connections'][self.provider_id]
                if row['connection_id'] == pending['connection_id']:
                    row['status'] = 'authentication_required'
                    row['secret'] = self.seal({'client': secret['client']})
            self.repository.mutate(owner, failed)
            raise ProviderError('oauth_exchange_failed') from None
        def complete(basket):
            row = basket['provider_connections'][self.provider_id]
            if row['connection_id'] != pending['connection_id'] or row['status'] != 'exchanging':
                raise ProviderError('connection_revoked')
            row.update(status='connected_unreviewed', secret=self.seal(dict(client=secret['client'], tokens=tokens)),
                       token_expires_at=(self.clock() + timedelta(seconds=max(0, int(tokens.get('expires_in', 0))))).isoformat())
            row.pop('session_hash', None)
            row.pop('expires_at', None)
        self.repository.mutate(owner, complete)
        return {'provider_id': self.provider_id, 'state': 'connected_unreviewed'}

    async def credentials(self, owner):
        from datetime import datetime
        row = self.record(owner)
        if not row or row['status'] not in {'connected_unreviewed', 'reviewed'}:
            raise ProviderError('authentication_required')
        secret = self.open(row['secret'])
        if datetime.fromisoformat(row['token_expires_at']) <= self.clock() + timedelta(seconds=30):
            # A durable lease prevents simultaneous rotating refreshes across workers.
            lease = identity()
            def claim(basket):
                current = basket['provider_connections'][self.provider_id]
                if current['connection_id'] != row['connection_id'] or current['status'] not in {'connected_unreviewed', 'reviewed'}:
                    raise ProviderError('connection_revoked')
                if datetime.fromisoformat(current['token_expires_at']) > self.clock() + timedelta(seconds=30):
                    return {'already_refreshed': True, 'secret': current['secret']}
                if current.get('refresh_until') and datetime.fromisoformat(current['refresh_until']) > self.clock():
                    raise ProviderError('connection_busy', transient=True)
                current.update(refresh_lease=lease, refresh_until=(self.clock() + timedelta(seconds=15)).isoformat())
                return {'already_refreshed': False, 'secret': current['secret']}
            claimed = self.repository.mutate(owner, claim)
            secret = self.open(claimed['secret'])
            if claimed['already_refreshed']:
                return row['connection_id'], secret['tokens']['access_token']
            try:
                refresh = secret['tokens'].get('refresh_token')
                if not refresh:
                    raise ProviderError('authentication_required')
                tokens = await self.post('/token', data=dict(grant_type='refresh_token', refresh_token=refresh,
                    client_id=secret['client']['client_id'], resource=self.resource))
                if not isinstance(tokens.get('access_token'), str) or tokens.get('token_type', '').lower() != 'bearer':
                    raise ProviderError('invalid_oauth_token')
                tokens.setdefault('refresh_token', refresh)
                secret['tokens'] = tokens
                def save(basket):
                    current = basket['provider_connections'][self.provider_id]
                    if current['connection_id'] != row['connection_id'] or current.get('refresh_lease') != lease:
                        raise ProviderError('connection_revoked')
                    current.update(secret=self.seal(secret), refresh_until=None,
                        token_expires_at=(self.clock() + timedelta(seconds=max(0, int(tokens.get('expires_in', 0))))).isoformat())
                self.repository.mutate(owner, save)
            except Exception:
                def invalidate(basket):
                    current = basket['provider_connections'][self.provider_id]
                    if current['connection_id'] == row['connection_id'] and current.get('refresh_lease') == lease:
                        current.update(status='authentication_required', refresh_until=None)
                self.repository.mutate(owner, invalidate)
                raise ProviderError('authentication_required') from None
        return row['connection_id'], secret['tokens']['access_token']

    async def disconnect(self, owner):
        old = self.record(owner)
        self.repository.mutate(owner, lambda b: b.setdefault('provider_connections', {}).update(
            **{self.provider_id: dict(connection_id=identity(), status='disconnected')}))
        return await self.revoke(old)

    async def revoke(self, old):
        if not self.revocation_supported:
            return dict(state='disconnected', remote_revocation_confirmed=False)
        revoked = True
        if old and old.get('secret'):
            secret = self.open(old['secret'])
            token = secret.get('tokens', {}).get('refresh_token') or secret.get('tokens', {}).get('access_token')
            if token:
                try:
                    # Revocation may return an empty response body.
                    async with httpx.AsyncClient(timeout=10, transport=self.transport) as client:
                        response = await client.post(self.auth_url + '/revoke', data={
                            'token': token, 'client_id': secret['client']['client_id']})
                    revoked = response.is_success
                except Exception:
                    revoked = False
        return dict(state='disconnected', remote_revocation_confirmed=revoked)
