"""Deterministic cake menu and quote rules for the simulated Bangalore bakeries (W3).

Prices are integer paise. The menu is public; the shop's private price floor is
not part of this module (see ``negotiation.ConcessionPolicy``) and never appears
in a quote, a breakdown line or a rejection reason.
"""
from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

IST = timezone(timedelta(hours=5, minutes=30), 'IST')
GRAMS_PER_GUEST = 100
SIZE_STEP_GRAMS = 500
MIN_GRAMS, MAX_GRAMS = 500, 5000
MESSAGE_MAX_CHARS = 40
MESSAGE_PUNCTUATION = set(" .,!?'&-")
DELIVERY_WINDOWS = ('10:00-12:00', '12:00-14:00', '14:00-16:00', '16:00-18:00', '18:00-20:00')
CITY_ALIASES = {'bengaluru': 'Bengaluru', 'bangalore': 'Bengaluru'}


@dataclass(frozen=True)
class Flavour:
    per_kg_paise: int
    eggless_available: bool


@dataclass(frozen=True)
class CakeMenu:
    flavours: dict[str, Flavour]
    eggless_per_kg_paise: int = 20000
    message_paise: int = 10000
    delivery_paise: int = 20000
    custom_lead: timedelta = timedelta(hours=24)
    standard_lead: timedelta = timedelta(hours=6)
    max_advance: timedelta = timedelta(days=30)
    windows: tuple[str, ...] = DELIVERY_WINDOWS
    cities: frozenset[str] = field(default_factory=lambda: frozenset({'Bengaluru'}))


CRUMBS_MENU = CakeMenu(flavours={
    'chocolate': Flavour(120000, True),
    'vanilla': Flavour(100000, True),
    'red velvet': Flavour(140000, True),
    'butterscotch': Flavour(110000, True),
    'pineapple': Flavour(100000, True),
    # Traditional sponge: the shop does not make an eggless version.
    'black forest': Flavour(130000, False),
})
# Deliberately a little cheaper than Crumbs: it is still rejected because it has no ERC-8004 identity.
SUGAR_RUSH_MENU = CakeMenu(flavours={
    'chocolate': Flavour(105000, True),
    'vanilla': Flavour(90000, True),
})


class CakeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    flavour: str = Field(min_length=1, max_length=40)
    guests: Optional[int] = Field(default=None, ge=1, le=50)
    weight_kg: Optional[float] = Field(default=None, gt=0, le=MAX_GRAMS / 1000)
    eggless: bool = False
    message: str = Field(default='', max_length=200)
    delivery_date: date
    delivery_window: str
    city: str = 'Bengaluru'


def grams_for_guests(guests: int) -> int:
    """~100 g per guest, rounded up to the next 0.5 kg (15 guests -> 1.5 kg)."""
    return max(MIN_GRAMS, math.ceil(guests * GRAMS_PER_GUEST / SIZE_STEP_GRAMS) * SIZE_STEP_GRAMS)


def clean_message(raw: str) -> tuple[str, list[str]]:
    text = ' '.join(unicodedata.normalize('NFKC', raw or '').split())
    reasons = []
    if len(text) > MESSAGE_MAX_CHARS:
        reasons.append(f'message is longer than {MESSAGE_MAX_CHARS} characters')
    # Letters/digits in any script (incl. combining vowel signs), plus a little punctuation. No symbols/markup.
    if any(not (unicodedata.category(ch)[0] in 'LNM' or ch in MESSAGE_PUNCTUATION) for ch in text):
        reasons.append("message may only contain letters, digits, spaces and . , ! ? ' & -")
    return text, reasons


def rupees(paise: int) -> str:
    whole, part = divmod(paise, 100)
    return f'₹{whole:,}' + (f'.{part:02d}' if part else '')


def _validation_reasons(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors():
        where = '.'.join(str(p) for p in err['loc']) or 'request'
        out.append(f'{where}: {err["msg"]}')
    return out


class CakeShop:
    """A simulated seller: menu + deterministic quoting. No private values live here."""

    def __init__(self, seller_id: str, name: str, menu: CakeMenu, quote_ttl: timedelta = timedelta(hours=2)):
        self.seller_id, self.name, self.menu, self.quote_ttl = seller_id, name, menu, quote_ttl

    def _reject(self, reasons: list[str]) -> dict:
        return {'status': 'rejected', 'seller_id': self.seller_id, 'shop': self.name, 'reasons': reasons}

    def quote(self, request: dict | CakeRequest, now: datetime) -> dict:
        try:
            req = request if isinstance(request, CakeRequest) else CakeRequest.model_validate(request)
        except ValidationError as exc:
            return self._reject(_validation_reasons(exc))
        menu, reasons = self.menu, []
        flavour_key = ' '.join(req.flavour.lower().split())
        flavour = menu.flavours.get(flavour_key)
        if flavour is None:
            reasons.append(f'{self.name} does not bake {flavour_key!r}; menu: {", ".join(sorted(menu.flavours))}')
        elif req.eggless and not flavour.eggless_available:
            reasons.append(f'{flavour_key} is not available eggless')

        if req.weight_kg is not None:
            grams = round(req.weight_kg * 1000)
            if grams % SIZE_STEP_GRAMS or not MIN_GRAMS <= grams <= MAX_GRAMS:
                reasons.append('weight_kg must be 0.5 to 5.0 kg in 0.5 kg steps')
        elif req.guests is not None:
            grams = grams_for_guests(req.guests)
        else:
            grams = 0
            reasons.append('give either guests or weight_kg')

        message, message_reasons = clean_message(req.message)
        reasons += message_reasons
        city = CITY_ALIASES.get(req.city.lower(), req.city)
        if city not in menu.cities:
            reasons.append(f'{self.name} only delivers in {", ".join(sorted(menu.cities))}')

        starts = ends = None
        if req.delivery_window not in menu.windows:
            reasons.append(f'delivery_window must be one of {", ".join(menu.windows)}')
        else:
            start_s, end_s = req.delivery_window.split('-')
            starts = datetime.combine(req.delivery_date, time.fromisoformat(start_s), IST)
            ends = datetime.combine(req.delivery_date, time.fromisoformat(end_s), IST)
            lead = menu.custom_lead if message else menu.standard_lead
            if starts <= now:
                reasons.append('delivery slot is in the past')
            elif starts - now < lead:
                kind = 'custom (message) cakes' if message else 'cakes'
                reasons.append(f'delivery slot is too soon: {kind} need {int(lead.total_seconds() // 3600)} hours notice')
            elif starts - now > menu.max_advance:
                reasons.append(f'delivery slot is more than {menu.max_advance.days} days ahead')
        if reasons:
            return self._reject(reasons)

        kg = grams / 1000
        breakdown = [{'label': f'{kg:g} kg {flavour_key} cake', 'paise': flavour.per_kg_paise * grams // 1000}]
        if req.eggless:
            breakdown.append({'label': f'eggless ({kg:g} kg)', 'paise': menu.eggless_per_kg_paise * grams // 1000})
        if message:
            breakdown.append({'label': 'custom message', 'paise': menu.message_paise})
        breakdown.append({'label': f'delivery in {city}', 'paise': menu.delivery_paise})
        total = sum(line['paise'] for line in breakdown)
        for line in breakdown:
            line['display'] = rupees(line['paise'])
        return {
            'status': 'quoted', 'seller_id': self.seller_id, 'shop': self.name,
            'item': {'flavour': flavour_key, 'weight_kg': kg, 'guests': req.guests, 'eggless': req.eggless,
                     'message': message, 'size_rule': f'{GRAMS_PER_GUEST} g per guest, rounded up to 0.5 kg'},
            'delivery': {'date': req.delivery_date.isoformat(), 'window': req.delivery_window, 'timezone': 'Asia/Kolkata',
                         'starts_at': starts.isoformat(), 'ends_at': ends.isoformat(), 'city': city},
            'price_paise': total, 'currency': 'INR', 'display': rupees(total), 'breakdown': breakdown,
            'valid_until': (now + self.quote_ttl).astimezone(timezone.utc).isoformat(),
        }
