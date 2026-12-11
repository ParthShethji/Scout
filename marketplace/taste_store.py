"""Per-category taste (task A4): onboarding + confirmed suggestions + explicit signals.

Signals are the user's own acts (accepted, swapped, rejected) and are kept as bounded counters.
Model proposals are never facts: they count only after ``confirm_suggestions``. User text is
normalised and length-bounded, only ever stored as a value, never as a key or path, and never run.
``taste_for_line`` is what the planner and matcher receive: no amounts at any depth.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from marketplace.auth import CurrentUser, buyer_guard, current_user
from marketplace.core.contracts import CartItem, PlanLine, TasteSuggestion
from marketplace.db import dumps, event, loads
from marketplace.onboarding import DIETARY_RULES, InvalidSuggestion, TasteEntry, TasteProfile, clean_taste_text

MAX_SIGNAL_COUNT = 20   # per-kind counter cap, so old behaviour cannot dominate forever
MAX_RECENT = 5          # last N signals kept per key
MAX_RECORDS = 200       # signal keys kept per buyer; the stalest are evicted
MAX_CONFIRMED = 200
LIKE_AT, AVOID_AT = 2.0, -4.0  # net score: accepted +1, swapped -0.5, rejected -2; avoid needs two rejections
_WEIGHTS = {'accepted': 1.0, 'swapped': -0.5, 'rejected': -2.0}


_clean = clean_taste_text
STOPWORDS = frozenset('the a an organic fresh pure premium natural new best original classic pack combo of and'.split())


def _cat(category) -> str:
    c = _clean(category)
    return c[:-1] if len(c) > 3 and c.endswith('s') else c


def _brand(item: CartItem) -> str:
    """An explicit brand wins; otherwise the first title word that is not a generic stopword."""
    explicit = _clean(getattr(item, 'brand', None) or (getattr(item, 'attributes', None) or {}).get('brand'))
    if explicit:
        return explicit
    return next((w for w in _clean(item.title, 120).split() if w not in STOPWORDS and len(w) > 1), '')


def _entries_from_signals(records: list[dict]) -> list[TasteEntry]:
    out = []
    for r in records:
        counts = r.get('counts') or {}
        net = sum(_WEIGHTS[k] * min(int(counts.get(k, 0)), MAX_SIGNAL_COUNT) for k in _WEIGHTS)
        last = (r.get('recent') or [{}])[-1].get('kind')
        if net <= AVOID_AT:
            out.append(TasteEntry(category=r['category'], kind='avoids_brand', value=r['value'],
                                  confidence=min(1.0, 0.5 + 0.1 * max(-net, 0)), source='rejection'))
        elif net >= LIKE_AT and last != 'rejected':
            out.append(TasteEntry(category=r['category'], kind='likes_brand', value=r['value'],
                                  confidence=min(1.0, 0.4 + 0.1 * net), source='purchase'))
    return out


def build_profile(profile: dict) -> TasteProfile:
    base = TasteProfile.from_onboarding(profile)
    confirmed = [TasteEntry.model_validate(e) for e in profile.get('taste_confirmed') or []]
    learned = _entries_from_signals(profile.get('taste_signals') or [])
    rejected = {(_cat(e.category), e.value) for e in learned if e.kind == 'avoids_brand'}
    merged, seen = [], set()
    for e in [*base.entries, *confirmed, *learned]:
        if e.kind == 'likes_brand' and (_cat(e.category), e.value) in rejected:
            continue  # a rejected brand stops being preferred, whatever put it there
        key = (_cat(e.category) if e.category != '*' else '*', e.kind, e.value)
        if key not in seen:
            seen.add(key)
            merged.append(e)
    # Cap each section so learned avoids are never pushed out by earlier entries.
    cap = 400 // 2
    kept = merged[:cap] + [e for e in merged[cap:] if e.source == 'rejection'][:cap]
    return TasteProfile(entries=kept, allergens=base.allergens)


def apply_confirmed(profile: TasteProfile, suggestions: list[TasteSuggestion]) -> TasteProfile:
    """Pure: a new profile with the user-confirmed suggestions added. Unconfirmed ones never get here."""
    entries = list(profile.entries)
    for s in suggestions:
        value = _clean(s.value)
        if not value or not _clean(s.category):
            continue
        entry = TasteEntry(category=_clean(s.category), kind=s.kind, value=value, confidence=1.0, source='onboarding')
        if not any((_cat(e.category), e.kind, e.value) == (_cat(entry.category), entry.kind, entry.value) for e in entries):
            entries.append(entry)
    return TasteProfile(entries=entries[:400], allergens=list(profile.allergens))


def _lock(conn, buyer_id) -> dict:
    row = conn.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=? FOR UPDATE', (buyer_id,))
    if row is None:
        raise LookupError('Buyer not found')
    return loads(row['taste_profile'])


def load_taste(conn, buyer_id) -> TasteProfile:
    row = conn.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
    if row is None:
        raise LookupError('Buyer not found')
    return build_profile(loads(row['taste_profile']))


def confirm_suggestions(conn, buyer_id, suggestions: list[TasteSuggestion], *, now=None) -> TasteProfile:
    """Persists suggestions the user confirmed. Dietary ones join the onboarding hard-constraint path."""
    now = now or datetime.now(timezone.utc)
    profile = _lock(conn, buyer_id)
    onboarding = profile.setdefault('onboarding', {'version': 1, 'steps': {}})
    kept = list(profile.get('taste_confirmed') or [])
    for s in suggestions:
        if s.kind == 'dietary':
            value = _clean(s.value)
            if value not in DIETARY_RULES:
                raise InvalidSuggestion('Scout can only save vegetarian or eggless as a dietary rule')
            if not any(c.get('attribute') == 'dietary' and c.get('value') == value
                       for c in onboarding.get('confirmed_suggestions') or []):
                onboarding.setdefault('confirmed_suggestions', []).append(
                    {'attribute': 'dietary', 'value': value, 'evidence': [], 'confirmed_at': now.isoformat()})
            continue
        for e in apply_confirmed(TasteProfile(), [s]).entries:
            if e.model_dump() not in kept:
                kept.append(e.model_dump())
    profile['taste_confirmed'] = kept[-MAX_CONFIRMED:]
    conn.execute('UPDATE buyer_agents SET taste_profile=? WHERE buyer_id=?', (dumps(profile), buyer_id))
    event(conn, buyer_id, 'taste.suggestions_confirmed', {'count': len(suggestions)}, now)
    return build_profile(profile)


def record_signal(conn, buyer_id, *, kind: Literal['accepted', 'swapped', 'rejected'], item: CartItem,
                  line: PlanLine, now=None) -> None:
    """Records one explicit user act about an item's brand in the line's category."""
    if kind not in _WEIGHTS:
        raise ValueError('Unknown signal kind')
    now = now or datetime.now(timezone.utc)
    brand, category = _brand(item), _cat(line.category) or 'general'
    if not brand:
        return
    profile = _lock(conn, buyer_id)
    records = list(profile.get('taste_signals') or [])
    rec = next((r for r in records if r['category'] == category and r['value'] == brand), None)
    if rec is None:
        rec = {'category': category, 'value': brand, 'counts': {}, 'recent': []}
        records.append(rec)
    rec['counts'][kind] = min(int(rec['counts'].get(kind, 0)) + 1, MAX_SIGNAL_COUNT)
    rec['recent'] = [*rec['recent'], {'kind': kind, 'at': now.isoformat()}][-MAX_RECENT:]
    rec['touched'] = now.isoformat()
    records = sorted(records, key=lambda r: r.get('touched', ''))[-MAX_RECORDS:]
    profile['taste_signals'] = records
    conn.execute('UPDATE buyer_agents SET taste_profile=? WHERE buyer_id=?', (dumps(profile), buyer_id))
    event(conn, buyer_id, 'taste.signal', {'kind': kind, 'category': category}, now)


def taste_for_line(profile: TasteProfile, line: PlanLine) -> dict:
    """The preferences relevant to one line; the only taste planners and matchers see. No amounts."""
    cat = _cat(line.category)
    mine = [e for e in profile.entries if e.category == '*' or (cat and _cat(e.category) == cat)]
    mine.sort(key=lambda e: -e.confidence)

    def vals(kind): return list(dict.fromkeys(e.value for e in mine if e.kind == kind))
    avoided = vals('avoids_brand')
    out = {'category': cat or None,
           'brands_liked': [b for b in vals('likes_brand') if b not in avoided],
           'brands_avoided': avoided,
           'flavours': vals('likes_flavour'),
           'dietary': [d for d in dict.fromkeys(e.value for e in profile.entries if e.kind == 'dietary')],
           'allergens': list(profile.allergens)}
    size, sens = vals('size'), vals('price_sensitivity')
    if size: out['size'] = size[0]
    if sens: out['sensitivity'] = sens[0]
    return out


class SignalBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['accepted', 'swapped', 'rejected']
    item: CartItem
    line: PlanLine


def taste_router(database, clock=None) -> APIRouter:
    router = APIRouter(prefix='/api/taste', tags=['taste'])
    now = clock or (lambda: datetime.now(timezone.utc))

    def mine(buyer_id: str, user: CurrentUser = Depends(current_user)) -> str:
        buyer_guard(database, user, buyer_id)
        return buyer_id

    def read(buyer_id):
        try:
            with database.tx() as c:
                return load_taste(c, buyer_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @router.get('/{buyer_id}', dependencies=[Depends(mine)])
    def get_taste(buyer_id: str): return read(buyer_id).model_dump()

    @router.get('/{buyer_id}/line', dependencies=[Depends(mine)])
    def for_line(buyer_id: str, category: str = Query(max_length=40)):
        return taste_for_line(read(buyer_id), PlanLine(line_id='q', phrase='q', tier='local', quantity=1,
                                                       category=category))

    @router.post('/{buyer_id}/signals', status_code=201, dependencies=[Depends(mine)])
    def signal(buyer_id: str, body: SignalBody):
        try:
            with database.tx() as c:
                record_signal(c, buyer_id, kind=body.kind, item=body.item, line=body.line, now=now())
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        return {'recorded': True}

    return router
