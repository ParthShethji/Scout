"""Explicit in-memory demo server, isolated from real accounts and databases.

Run: uvicorn marketplace.basket_demo:create_app --factory --port 8011
Sign in with the public demo token: basket-demo
"""
import hashlib

from commerce.discovery.providers import demo_providers
from marketplace.basket_api import create_app as basket_app
from marketplace.basket_auth import TokenOwners
from marketplace.basket_repository import MemoryBasketRepository


def create_app():
    return basket_app(repository=MemoryBasketRepository(), providers=demo_providers(),
                      auth=TokenOwners({hashlib.sha256(b'basket-demo').hexdigest(): 'demo-owner'}))
