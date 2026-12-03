"""Explicit server-owned bearer credentials for the local agent API.

Map SHA-256 token digests to canonical owners. No owner identity is accepted from
the request body. Deployments can inject an external verified-session resolver.
"""
import hashlib
import hmac
import json
import os

from fastapi import HTTPException, Request


class TokenOwners:
    def __init__(self, digests=None):
        self.digests = digests if digests is not None else json.loads(os.environ.get('BASKET_TOKEN_OWNERS', '{}'))
        if not isinstance(self.digests, dict) or any(len(k) != 64 or not isinstance(v, str) or not v for k, v in self.digests.items()):
            raise ValueError('BASKET_TOKEN_OWNERS must map SHA-256 digests to canonical owners')

    def __call__(self, request: Request):
        header = request.headers.get('authorization', '')
        if not header.startswith('Bearer '):
            raise HTTPException(401, 'A bearer credential is required')
        digest = hashlib.sha256(header[7:].encode()).hexdigest()
        for expected, owner in self.digests.items():
            if hmac.compare_digest(digest, expected):
                return owner
        raise HTTPException(401, 'Invalid or revoked credential')
