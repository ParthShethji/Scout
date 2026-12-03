"""Replaceable external services. Defaults are deterministic, offline mocks."""
from __future__ import annotations
import hashlib
import math
import re
from typing import Protocol
from marketplace.models import ParsedNeed, MessageProposal, Offer

CATEGORIES = {
    'phone': 'electronics.phones.smartphones',
    'tablet': 'electronics.tablets.android',
    'laptop': 'electronics.laptops.ultrabooks',
    'headphone': 'electronics.accessories.headphones',
    'rice': 'fmcg.food.rice',
    'detergent': 'fmcg.household.cleaning',
    'soap': 'fmcg.personal_care.soap',
}

class NeedParser(Protocol):
    def parse(self, text: str, city: str) -> ParsedNeed: ...

class EmbeddingProvider(Protocol):
    def embed(self, text: str) -> list[float]: ...

class Negotiator(Protocol):
    def propose(self, history: list[dict], offer: Offer) -> MessageProposal: ...

class MockNeedParser:
    def parse(self, text, city):
        # Offline mock only. Live parser implementations receive sanitized inputs.
        category = next((v for k, v in CATEGORIES.items() if k in text.lower()), None)
        if not category:
            raise ValueError('Choose a category or mention phone, tablet, laptop, headphones, rice, detergent or soap')
        attributes = {k: v for k, v in [('condition','new'), ('brand','Samsung'), ('brand','Apple')] if v.lower() in text.lower()}
        return ParsedNeed(category_path=category, attributes=attributes, city=city)

class MockEmbeddingProvider:
    """Hash-based token vectors, not a pretrained semantic embedding model."""
    def embed(self, text):
        values = [0.0] * 64
        for word in set(re.findall(r'[a-z0-9]+', text.lower())):
            values[int(hashlib.sha256(word.encode()).hexdigest()[:8], 16) % 64] += 1
        length = math.sqrt(sum(x*x for x in values)) or 1
        return [round(x/length, 8) for x in values]

class MockNegotiator:
    def propose(self, history, offer):
        # Neither the history nor the offer contains reservation prices.
        counter = offer.model_copy(update={'price': max(1, offer.price * 97 // 100)})
        return MessageProposal(text='Can you offer a 3% reduction with the same delivery terms?', offer=counter)

def parser_input(text):
    # Conservative prototype boundary: amounts stay in structured fields.
    # Never silently send a potentially private numerical amount to a parser.
    if re.search(r'\d|₹|\$|\b(?:budget|rupees|inr|thousand|lakh|crore|hundred|maximum|spend|grand|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|million)\b', text, re.I):
        raise ValueError('Keep amounts in the private budget fields; use the description for product needs')
    return text
