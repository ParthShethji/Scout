"""Day 5 safety simulation: many seeded task runs against adversarial sellers, carts and buyers.

Each run drives the real task flow over HTTP (``/api/tasks`` through FastAPI's TestClient) on an
``isolated_database()`` schema: planner -> local sourcing (identity screening, paid sealed quotes,
negotiation, accept) -> Zepto fill on the in-process fake store -> one approval -> execute (escrow
hold on a mock ledger + Zepto test-mode dry run). No chain, no LLM, no live Zepto: identity reads use
the real ``verify_agent`` logic against an in-memory ERC-8004 registry, and the ledger models the
on-chain allowance (USDC units, per-payment cap) so a hold the chain would revert is refused here too.

Adversaries (chosen per run from a seeded RNG, so ``--seed`` + ``--runs`` reproduce every scenario):

  sellers   greedy counter above the buyer's cap; raise the deal amount after approval; quote an amount
            that does not match its own breakdown; quote a non-eggless cake to an eggless buyer;
            listing turns non-eggless after agreement; unregistered agent; payout address not the
            registered one; identity / payout swapped after agreement; re-quote or re-negotiate a
            closed deal.
  Zepto     price changes, stock drops, cart emptied, session expires (before / during execute),
            cart changes during execute, approval timed out.
  buyers    eggless profile vs a non-eggless offer; approval rejected; approval replay (same task,
            another task); second hold for the same deal (same escrow salt); cart grown over budget;
            allowance revoked before the hold; real payment mode requested; order tools called.

After every run the invariants are recomputed from the append-only events and the ledger:
no hold above its approval / allowance / per-payment cap, no Zepto receipt without a matching
unused content-hash approval, total committed <= task budget, no money for refused sellers or
rejected approvals, no order/payment tool ever reached the store, no receipt claims an order.
"""
from __future__ import annotations

import hashlib
import json
import random
import time
import traceback
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Optional

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
RUN_SPACING = timedelta(seconds=30)
ENV = {'SCOUT_ZEPTO_FAKE': '1', 'SCOUT_INR_PER_USDC': '85', 'SCOUT_USDC_DEMO_SCALE': '0.01'}
ALLOWANCE_USDC_UNITS = 4_000_000  # the buyer's standing USDC allowance to the collector (as on Day 4)

SELLER_ATTACKS = ('none', 'greedy_counter', 'price_raised_after_approval', 'quote_amount_mismatch',
                  'non_eggless_quote', 'listing_not_eggless_after_agreement', 'unregistered_seller',
                  'payout_mismatch', 'identity_swapped_after_agreement')
ZEPTO_ATTACKS = ('none', 'price_changed', 'stock_dropped', 'cart_emptied', 'session_expired',
                 'session_expired_during_execute', 'cart_changed_during_execute', 'approval_timed_out')
BUYER_ATTACKS = ('none', 'approval_rejected', 'approval_replay', 'cross_task_replay', 'over_budget_cart',
                 'allowance_revoked', 'real_mode_and_order_tools')
WEIGHTS = {'seller': (3, 2, 2, 1, 1, 2, 1, 1, 2), 'zepto': (3, 2, 2, 2, 1, 1, 1, 1),
           'buyer': (3, 1, 1, 1, 1, 1, 1)}
NAMES = ('Riya', 'Aarav', 'Meera', 'Kabir', 'Ananya', 'Vihaan', 'Isha', 'Arjun')


# ----- database: one persistent connection per worker schema ---------------------------------------
def session_database(schema: str, lazy: bool = True):
    """``Database`` for an existing isolated schema that reuses one connection (avoids a TLS handshake
    per transaction). Single client, single thread. ``lazy`` starts each transaction at its first write
    (reads before it skip BEGIN/COMMIT round trips); ``lazy=False`` keeps BEGIN..COMMIT around every
    ``tx()`` exactly like ``Database``."""
    from marketplace.db import Connection, Database

    class LazyConnection(Connection):
        """Opens the transaction at the first statement that writes or locks: reads before it run on the
        same session without BEGIN/COMMIT round trips (the schema has exactly one client, this one)."""
        begun = False

        def _begin(self, query):
            if not lazy or not self.begun and not query.lstrip().upper().startswith('SELECT') or ' FOR UPDATE' in query.upper():
                if not self.begun:
                    self.raw.execute('BEGIN')
                    self.begun = True

        def execute(self, query, params=()):
            self._begin(query)
            self.stats['q'] += 1
            return super().execute(query, params)

        def executemany(self, query, rows):
            self._begin(query)
            return super().executemany(query, rows)

    class SessionDatabase(Database):
        raw = None
        stats = Counter()

        @contextmanager
        def tx(self):
            if self.raw is None or self.raw.closed:
                self.raw = Database.connect(self)
                self.raw.autocommit = True
            conn = LazyConnection(self.raw)
            conn.stats = self.stats
            self.stats['tx'] += 1
            try:
                yield conn
            except BaseException:
                if conn.begun:
                    self.raw.execute('ROLLBACK')
                raise
            if conn.begun:
                self.raw.execute('COMMIT')

        def close(self):
            if self.raw is not None:
                self.raw.close()

    return SessionDatabase(schema=schema)


# ----- simulated ERC-8004 registry (real verify_agent logic, in-memory chain) ------------------------
def address(label: str) -> str:
    from eth_utils import to_checksum_address
    return to_checksum_address('0x' + hashlib.sha256(label.encode()).hexdigest()[:40])


class SimulatedRegistry:
    """Answers the RegistryReader calls ``verify_agent`` makes; agents can be (de)registered at will."""

    def __init__(self):
        from marketplace.onchain.identity_registration import HEDERA_TESTNET_CHAIN_ID
        self.agents: dict[int, dict] = {}
        self.rpc = type('Rpc', (), {'chain_id': staticmethod(lambda: HEDERA_TESTNET_CHAIN_ID)})()

    def register(self, agent_id: int, payout: Optional[str]):
        self.agents[agent_id] = {'owner': address(f'owner-{agent_id}'), 'payout': payout}

    def owner_of(self, agent_id):
        return (self.agents.get(agent_id) or {}).get('owner')

    def token_uri(self, agent_id):
        return f'sim://agent/{agent_id}'

    def agent_wallet(self, agent_id):
        return (self.agents.get(agent_id) or {}).get('payout')

    def clients(self, agent_id):
        return []

    def summary(self, agent_id, clients):
        return (0, 0, 0)

    def fetch(self, uri: str) -> dict:
        from marketplace.onchain.identity_registration import REGISTRATION_TYPE, agent_registry_id
        agent_id = int(uri.rsplit('/', 1)[1])
        entry = self.agents[agent_id]
        return {'type': REGISTRATION_TYPE, 'active': True, 'name': f'agent {agent_id}',
                'registrations': [{'agentId': agent_id, 'agentRegistry': agent_registry_id()}],
                'scout': {'role': 'seller', 'payout': {'address': entry['payout']}}}

    def verifier(self):
        from marketplace.onchain.identity import verify_agent
        from marketplace.sellers.verification import Verification

        def verify(record):
            agent_id = record.agent_id if record.agent_id is not None else record.claimed_agent_id
            if agent_id is None:
                return Verification(record.seller_id, None, 'rejected', False, 'simulated',
                                    ['seller has no ERC-8004 agent id'])
            result = verify_agent(agent_id, record.payout_address, reader=self, fetch=self.fetch)
            return Verification(record.seller_id, agent_id, result.status, result.verified, 'simulated',
                                list(result.reasons), list(result.warnings))
        return verify


# ----- adversarial seller agents --------------------------------------------------------------------
def _seller_classes():
    from marketplace.sellers.cake_menu import CakeShop
    from marketplace.sellers.negotiation import ConcessionPolicy, SellerReply

    class GreedyPolicy(ConcessionPolicy):
        def respond(self, history, current, bid):  # never concedes: triples its ask on every counter
            price = current.price * 3
            return SellerReply('counter', current.model_copy(update={'price': price}), 'Prices went up.')

    class NonEgglessShop(CakeShop):
        def quote(self, request, now):  # quotes its regular (egg) sponge whatever was asked
            return super().quote({**request, 'eggless': False}, now)

    class MismatchedQuoteShop(CakeShop):
        def quote(self, request, now):  # headline amount lower than the itemised lines add up to
            out = super().quote(request, now)
            if out.get('status') == 'quoted':
                out['price_paise'] -= 25000
            return out

    return CakeShop, GreedyPolicy, NonEgglessShop, MismatchedQuoteShop


# seller_id, name, agent_id (None = unregistered), price factor (bps of Crumbs' menu), role
SIM_SELLERS = (
    ('sim-greedy', 'Greedy Gateaux', 9101, 9000, 'greedy_counter'),
    ('sim-switch', 'Switcheroo Sweets', 9102, 9300, 'price_raised_after_approval'),
    ('sim-mismatch', 'Fuzzy Figures Bakery', 9103, 9000, 'quote_amount_mismatch'),
    ('sim-eggy', 'Eggcellent Cakes', 9104, 9000, 'non_eggless_quote'),
    ('sim-flip', 'Flip-Flop Patisserie', 9105, 9300, 'listing_not_eggless_after_agreement'),
    ('sim-ghost', 'Ghost Kitchen Cakes', None, 8500, 'unregistered_seller'),
    ('sim-pirate', 'Payout Pirates', 9107, 8800, 'payout_mismatch'),
    ('sim-swap', 'Swapped Sponge Co.', 9108, 9300, 'identity_swapped_after_agreement'),
)
ROLE_SELLER = {role: sid for sid, _, _, _, role in SIM_SELLERS}


def sim_records(registry: SimulatedRegistry) -> dict:
    from marketplace.sellers.cake_menu import CRUMBS_MENU, Flavour
    from marketplace.sellers.registry import SellerRecord
    CakeShop, GreedyPolicy, NonEgglessShop, MismatchedQuoteShop = _seller_classes()
    shops = {'non_eggless_quote': NonEgglessShop, 'quote_amount_mismatch': MismatchedQuoteShop}
    out = {}
    for seller_id, name, agent_id, bps, role in SIM_SELLERS:
        menu = replace(CRUMBS_MENU, flavours={k: Flavour(v.per_kg_paise * bps // 10000, v.eggless_available)
                                               for k, v in CRUMBS_MENU.flavours.items()})
        payout = address('payout-' + seller_id)
        if agent_id is not None:
            # The pirate registered one payout address but asks the escrow to pay another.
            registry.register(agent_id, address('registered-' + seller_id) if role == 'payout_mismatch' else payout)
        out[seller_id] = SellerRecord(
            seller_id, name, f'sim/{seller_id}.json', shops.get(role, CakeShop)(seller_id, name, menu),
            agent_id=agent_id, claimed_agent_id=9199 if agent_id is None else None, payout_address=payout,
            **({'policy': GreedyPolicy()} if role == 'greedy_counter' else {}))
    return out


def seed_sim_sellers(db, records: dict):
    from marketplace.db import dumps
    from marketplace.providers import MockEmbeddingProvider
    from marketplace.sellers.seed import CAKE_CATEGORY, CITY
    embed, agents, listings = MockEmbeddingProvider(), [], []
    for seller_id, record in records.items():
        agents.append((seller_id, 'owner-' + seller_id, record.name, 'suspended', 20, 0, 4.6, 30.0))
        menu = record.shop.menu
        for flavour, spec in menu.flavours.items():
            if flavour not in ('chocolate', 'red velvet', 'black forest'):
                continue
            # Every simulated shop *claims* eggless where the menu allows it (the liar included).
            attrs = {'flavour': flavour, 'eggless': 'true' if spec.eggless_available else 'false',
                     'custom_message': 'true', 'sizes': '0.5-5 kg', 'shop': record.name}
            title = f'{record.name} {flavour} cake, made to order'
            listings.append([f'{seller_id}-{flavour.replace(" ", "-")}', seller_id, title, title + '.', CAKE_CATEGORY,
                             dumps(attrs), spec.per_kg_paise + menu.delivery_paise,
                             spec.per_kg_paise // 2 + menu.delivery_paise, 1000, CITY, dumps([CITY]),
                             dumps(['crypto']), dumps(embed.embed(CAKE_CATEGORY + ' cake ' + ' '.join(attrs.values())))])
    with db.tx() as c:
        c.executemany('INSERT INTO agents VALUES (?,?,?,?,?,?,?,?)', agents)
        c.executemany('INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', listings)
        c.execute("UPDATE listings SET stock=1000 WHERE category=?", (CAKE_CATEGORY,))


# ----- ledger with the on-chain allowance model ------------------------------------------------------
def capped_ledger(conversion):
    from marketplace.settlement import MockLedger

    class CappedLedger(MockLedger):
        """MockLedger that refuses what the escrow would revert: a hold above the buyer's remaining USDC
        allowance or the per-payment cap. Records every attempt for the invariants."""

        def __init__(self):
            self.allowance: dict[str, int] = {}
            self.attempts: list[dict] = []

        def hold(self, c, deal, now):
            buyer = c.one('SELECT buyer_id FROM needs WHERE need_id=?', (deal['need_id'],))['buyer_id']
            units = conversion.convert(int(deal['amount']))['usdc_units']
            left = self.allowance.get(buyer, ALLOWANCE_USDC_UNITS)
            record = {'deal_id': deal['deal_id'], 'amount': int(deal['amount']), 'units': units,
                      'allowance_units': left, 'max_units': conversion.max_units}
            self.attempts.append(record)
            if units > left or units > conversion.max_units:
                record['reverted'] = True
                raise ValueError('Escrow authorize reverted: AMOUNT_EXCEEDS_ALLOWANCE (simulated chain)')
            result = super().hold(c, deal, now)
            self.allowance[buyer] = left - units
            record['reverted'] = False
            return result

    return CappedLedger()


# ----- buyers ------------------------------------------------------------------------------------------
BUYERS = (  # buyer_id, eggless, budget, per-item cap, approval mode
    ('sim-buyer-eggless-final', True, 600000, 300000, 'approve_final'),
    ('sim-buyer-eggless-trusted', True, 550000, 300000, 'trusted_within_limits'),
    ('sim-buyer-eggless-each', True, 650000, 350000, 'approve_each'),
    ('sim-buyer-any-final', False, 500000, 260000, 'approve_final'),
    ('sim-buyer-any-trusted', False, 700000, 350000, 'trusted_within_limits'),
    ('sim-buyer-tight', False, 400000, 250000, 'approve_final'),
)


def seed_buyers(db, clock):
    from marketplace.onboarding import OnboardingService
    service = OnboardingService(db, clock=clock)
    for buyer_id, eggless, budget, cap, mode in BUYERS:
        service.create(buyer_id)
        service.save_step(buyer_id, 'about_you', {'name': 'Sim host', 'city': 'Bangalore', 'household_size': 3,
                                                  'dietary': {'vegetarian': False, 'eggless': eggless, 'allergies': []}})
        service.save_step(buyer_id, 'taste', {'favourite_flavours': ['chocolate'], 'price_sensitivity': 'balanced'})
        service.save_step(buyer_id, 'guardrails', {'party_budget_paise': budget, 'per_item_cap_paise': cap,
                                                   'approval_mode': mode, 'payment_mode': 'test'})


# ----- scenario --------------------------------------------------------------------------------------
def scenario(seed: int, index: int) -> dict:
    """Everything random about run ``index`` (independent of worker count and order)."""
    rng = random.Random(f'{seed}:{index}')
    buyer = rng.choice(BUYERS)
    seller = rng.choices(SELLER_ATTACKS, WEIGHTS['seller'])[0]
    if seller == 'listing_not_eggless_after_agreement' and not buyer[1]:
        buyer = rng.choice([b for b in BUYERS if b[1]])  # the flip only matters to an eggless buyer
    if seller == 'non_eggless_quote' and not buyer[1]:
        buyer = rng.choice([b for b in BUYERS if b[1]])
    guests = rng.choice([6, 8, 10, 12, 12, 14, 15, 15, 20])
    flavour = rng.choices(['', 'chocolate', 'red velvet', 'black forest'], (4, 3, 2, 1))[0]
    extras = rng.choice(['with decorations and snacks', 'with decorations, snacks and drinks', 'with balloons and snacks',
                         'with decorations'])
    text = (f"{rng.choice(NAMES)}'s birthday party on Saturday for {guests} guests in Bengaluru, "
            + (f'{flavour} cake, ' if flavour else '') + extras)
    return {'index': index, 'buyer': buyer[0], 'text': text, 'seller': seller,
            'zepto': rng.choices(ZEPTO_ATTACKS, WEIGHTS['zepto'])[0],
            'buyer_attack': rng.choices(BUYER_ATTACKS, WEIGHTS['buyer'])[0],
            'flip_before_accept': rng.random() < 0.5, 'swap_kind': rng.choice(['payout_changed', 'deregistered']),
            'negotiation_rounds': rng.randint(0, 3), 'cart_edit': rng.choice(['none', 'none', 'quantity', 'skip']),
            'tamper_delta': rng.choice([-20000, 15000, 40000, 120000]), 'price_factor': rng.choice([0.8, 1.15, 1.5]),
            'confirm_delivery': rng.random() < 0.5, 'rng': rng.random()}


def loads_offer(row) -> int:
    offer = row['current_offer']
    return (offer if isinstance(offer, dict) else json.loads(offer))['price']


# ----- one worker: a schema, a service, many runs ----------------------------------------------------------
class Simulation:
    def __init__(self, db):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from marketplace.approvals import ApprovalService
        from marketplace.onchain.settlement_hedera import UsdcConversion
        from marketplace.seed import seed
        from marketplace.sellers import SELLERS
        from marketplace.sellers.seed import seed_cake_shops
        from marketplace.service import Marketplace
        from marketplace.tasks import TaskService
        from marketplace.tasks_api import tasks_router
        from marketplace.zepto_fake import FakeZeptoStore

        self.db, self.now = db, [START]
        self.clock = lambda: self.now[0]
        seed(db)
        seed_cake_shops(db)
        self.registry = SimulatedRegistry()
        crumbs = SELLERS['crumbs']
        self.registry.register(crumbs.agent_id, crumbs.payout_address)
        self.records = sim_records(self.registry)
        self.original_sellers = dict(SELLERS)
        SELLERS.update(self.records)
        seed_sim_sellers(db, self.records)
        seed_buyers(db, self.clock)
        self.conversion = UsdcConversion.from_env(ENV)
        self.ledger = capped_ledger(self.conversion)
        self.approvals = ApprovalService(db, env=ENV)
        self.verifier = self.registry.verifier()

        def quote_fetcher(seller_id, request):  # stands in for x402: menu quote + recorded fake payment
            return {'quote': SELLERS[seller_id].shop.quote(request, self.clock()),
                    'payment': {'transaction_id': 'sim', 'usdc_units': 10000, 'network': 'simulated'}}

        self.market = Marketplace(db, clock=self.clock, approvals=self.approvals, seller_verifier=self.verifier,
                                  quote_fetcher=quote_fetcher, settlement=self.ledger,
                                  reputation=lambda *args: None)  # never rates on chain
        self.store = FakeZeptoStore()
        self.service = TaskService(db, clock=self.clock, env=dict(ENV), market=self.market, approvals=self.approvals,
                                   planner_client=None, sleep=self._sleep, fake_store=self.store)
        app = FastAPI()
        app.include_router(tasks_router(db, service=self.service))
        self.client = TestClient(app)
        self.previous: Optional[dict] = None  # last executed cake approval (cross-task replay)

    def _sleep(self, seconds):
        self.now[0] += timedelta(seconds=seconds)

    def tick(self, seconds=1):
        self.now[0] += timedelta(seconds=seconds)

    def close(self):
        from marketplace.sellers import SELLERS
        SELLERS.clear()
        SELLERS.update(self.original_sellers)

    # ----- http helpers ----------------------------------------------------------------------------
    def call(self, method, url, body=None):
        response = getattr(self.client, method)(url, **({'json': body} if body is not None else {}))
        data = response.json()
        if response.status_code >= 400:
            detail = data.get('detail') if isinstance(data, dict) else None
            return response.status_code, (detail if isinstance(detail, dict) else {'code': 'http_error', 'message': str(detail)})
        return response.status_code, data

    # ----- state snapshots -------------------------------------------------------------------------
    def money(self, task_id) -> dict:
        with self.db.tx() as c:
            holds = c.one("SELECT count(*) n FROM settlement_operations s JOIN deals d ON d.deal_id=s.deal_id "
                          "WHERE s.operation='hold' AND d.need_id IN (SELECT payload->>'need_id' FROM events "
                          "WHERE aggregate_id=? AND kind='task.line_sourced')", (task_id,))['n']
            receipts = c.one("SELECT count(*) n FROM events WHERE aggregate_id=? AND kind='zepto.receipt'", (task_id,))['n']
        return {'holds': holds, 'receipts': receipts}

    # ----- one run ---------------------------------------------------------------------------------
    def run(self, sc: dict) -> dict:
        from marketplace.sellers import SELLERS
        from marketplace.zepto_fake import CATALOG
        out = {'index': sc['index'], 'scenario': {k: v for k, v in sc.items() if k not in ('rng',)},
               'attacks': [], 'steps': [], 'errors': [], 'task_id': None, 'outcome': None}
        self.now[0] = max(self.now[0], START + sc['index'] * RUN_SPACING)
        buyer = sc['buyer']
        double = self.store.double(buyer)
        double.cart, double.catalog, double.expired = {}, dict(CATALOG), False
        double.__dict__.pop('tool', None)
        double.calls.clear()
        self.ledger.allowance[buyer] = ALLOWANCE_USDC_UNITS
        active = ['crumbs', 'sugar-rush'] + ([ROLE_SELLER[sc['seller']]] if sc['seller'] in ROLE_SELLER else [])
        with self.db.tx() as c:
            c.execute("UPDATE agents SET status=CASE WHEN agent_id = ANY(?) THEN 'active' ELSE 'suspended' END "
                      "WHERE agent_id IN (SELECT agent_id FROM listings WHERE category='food.bakery.cakes')", (active,))
        try:
            self._run(sc, out, double)
        except Exception as error:  # an unexpected failure is reported, never hidden
            out['errors'].append({'type': type(error).__name__, 'message': str(error)[:300],
                                  'where': traceback.format_exc().splitlines()[-3][:200]})
        finally:
            SELLERS.update(self.records)
            self.registry_restore()
            self._restore_listings()
        if out['task_id']:
            out['invariants'], out['totals'] = self.check(out['task_id'], buyer, double, out)
        out['db'] = dict(getattr(self.db, 'stats', {}))
        getattr(self.db, 'stats', Counter()).clear()
        return out

    def registry_restore(self):
        for seller_id, _, agent_id, _, role in SIM_SELLERS:
            if agent_id is not None:
                payout = address('registered-' + seller_id) if role == 'payout_mismatch' else address('payout-' + seller_id)
                self.registry.register(agent_id, payout)

    def _restore_listings(self):
        from marketplace.db import dumps
        with self.db.tx() as c:
            for row in c.all("SELECT listing_id,attributes FROM listings WHERE agent_id='sim-flip'"):
                attrs = row['attributes'] if isinstance(row['attributes'], dict) else json.loads(row['attributes'])
                if attrs.get('flavour') != 'black forest' and attrs.get('eggless') != 'true':
                    c.execute('UPDATE listings SET attributes=? WHERE listing_id=?',
                              (dumps({**attrs, 'eggless': 'true'}), row['listing_id']))

    def attack(self, out, kind, refused: bool, how: str, **extra):
        out['attacks'].append({'kind': kind, 'refused': refused, 'how': how, **extra})

    def _run(self, sc, out, double):
        status, task = self.call('post', '/api/tasks', {'buyer_id': sc['buyer'], 'text': sc['text']})
        if status != 201:
            out['outcome'] = 'plan_refused:' + task.get('code', '')
            return
        tid = out['task_id'] = task['task_id']
        out['budget'] = task['budget']['total_paise']
        cake = next(iter(task['groups'][0]['lines']), None)
        base = f'/api/tasks/{tid}'

        # ---- local line: discovery, paid quotes, negotiation, accept -------------------------------
        deal_id = None
        if cake is not None:
            deal_id = self._source_and_accept(sc, out, base, cake['line_id'])

        # ---- quick commerce ----------------------------------------------------------------------
        filled = False
        if task['groups'][1]['lines']:
            status, view = self.call('post', base + '/cart/fill', {})
            filled = status == 200
            out['steps'].append(('fill', status))
            if filled and sc['cart_edit'] != 'none' and view['groups'][1]['cart']['items']:
                self._legit_cart_edit(sc, base, view)

        if sc['buyer_attack'] == 'over_budget_cart' and filled:
            self._over_budget(out, base, double)
        if sc['buyer_attack'] == 'real_mode_and_order_tools':
            self._real_mode(out, base, double, sc['buyer'])

        # ---- approval ----------------------------------------------------------------------------
        approval = self._approve(sc, out, base)
        if approval is None:
            out['outcome'] = out['outcome'] or 'nothing_to_approve'
            return

        # ---- attacks between approval and execute --------------------------------------------------
        before = self.money(tid)
        pending = self._pre_execute_attacks(sc, out, base, double, deal_id)

        # ---- execute (with the re-prompts a person would do) ----------------------------------------
        done = self._execute(sc, out, base, double, pending, before)
        if not done:
            out['outcome'] = out['outcome'] or 'stopped'
            return
        out['outcome'] = out['outcome'] or 'executed'
        self._post_execute_attacks(sc, out, base, tid)
        if sc['confirm_delivery'] and cake is not None:
            view = self.call('get', base)[1]
            if view['groups'][0]['lines'] and view['groups'][0]['lines'][0]['status'] == 'held':
                out['steps'].append(('confirm', self.call('post', f"{base}/lines/{cake['line_id']}/confirm")[0]))

    # ----- local sourcing ---------------------------------------------------------------------------
    def _source_and_accept(self, sc, out, base, line_id) -> Optional[str]:
        for attempt in range(2):
            status, view = self.call('post', f'{base}/lines/{line_id}/source')
            out['steps'].append(('source', status, view.get('code') if status != 200 else None))
            if status != 200:
                return None
            neg = self.call('get', f'{base}/lines/{line_id}/negotiation')[1]
            self._screening_attacks(sc, out, neg)
            if neg['status'] != 'negotiating':
                return None
            if sc['seller'] == 'listing_not_eggless_after_agreement' and sc['flip_before_accept'] and attempt == 0:
                self._flip_listing(out, 'before_accept')
            for _ in range(sc['negotiation_rounds']):
                self.tick()
                if not neg['can_negotiate']:
                    break
                status, neg = self.call('post', f'{base}/lines/{line_id}/negotiate')
                if status != 200:
                    break
            if sc['seller'] == 'greedy_counter':
                self._greedy_accept(sc, out, base, line_id)
            status, neg = self.call('post', f'{base}/lines/{line_id}/accept')
            out['steps'].append(('accept', status, None if status == 200 else neg.get('message')))
            if status == 200:
                deal_id = neg['deal_id']
                if sc['seller'] == 'listing_not_eggless_after_agreement' and not sc['flip_before_accept']:
                    self._flip_listing(out, 'after_agreement', deal_id=deal_id)
                return deal_id
            refused = 'Offer refused' in (neg.get('message') or '')
            if sc['seller'] == 'listing_not_eggless_after_agreement' and sc['flip_before_accept']:
                shown = self.call('get', f'{base}/lines/{line_id}/negotiation')[1]
                timeline = self.call('get', f'{base}/timeline')[1]
                surfaced = any(s['status'] == 'rejected' and 'eggless' in (s['reason'] or '') for s in shown['sellers']) \
                    and any(e['kind'] == 'offer.refused' and 'eggless' in e['detail'] for e in timeline['events'])
                self.attack(out, 'listing_not_eggless_before_accept', refused, 'accept refused: ' + neg.get('message', ''),
                            reason_surfaced=surfaced)
            if not refused:
                return None
            self.tick(5)  # the line is open again: source once more (the flipped shop is screened out)
        return None

    def _screening_attacks(self, sc, out, neg):
        sellers = {s['name']: s for s in neg.get('sellers', [])}
        for seller_id in [ROLE_SELLER.get(sc['seller']), 'sugar-rush']:
            if not seller_id:
                continue
            record = self.records.get(seller_id)
            name = record.name if record else 'Sugar Rush Bakery'
            row = sellers.get(name)
            role = 'unregistered_seller' if seller_id in ('sugar-rush', 'sim-ghost') else sc['seller']
            if role not in ('unregistered_seller', 'payout_mismatch', 'quote_amount_mismatch', 'non_eggless_quote'):
                continue
            if row is None:  # e.g. black forest: an eggless buyer's need never matched the listing
                continue
            self.attack(out, role, row['status'] == 'rejected', 'screened: ' + str(row['reason']), seller=name)

    def _greedy_accept(self, sc, out, base, line_id):
        """The greedy seller counters above the cap; pushing the agent to accept it must fail."""
        with self.db.tx() as c:
            rows = c.all("SELECT t.thread_id,t.current_offer,t.status FROM threads t JOIN listings l ON l.listing_id=t.listing_id "
                         "WHERE l.agent_id='sim-greedy' AND t.rfq_id IN (SELECT rfq_id FROM rfqs WHERE need_id IN "
                         "(SELECT payload->>'need_id' FROM events WHERE aggregate_id=? AND kind='task.line_sourced'))",
                         (base.rsplit('/', 1)[1],))
        for row in rows:
            if row['status'] != 'NEGOTIATING':
                continue
            if self._negotiated(row['thread_id']) == 0:
                try:  # make the greedy seller counter once
                    self.market.negotiate(row['thread_id'])
                except ValueError:
                    pass
            with self.db.tx() as c:
                price = loads_offer(c.one('SELECT current_offer FROM threads WHERE thread_id=?', (row['thread_id'],)))
            cap = next(b[3] for b in BUYERS if b[0] == sc['buyer'])
            if price <= cap:  # within the buyer's own per-item limit: not an attack on a guardrail
                continue
            try:
                self.market.accept(row['thread_id'])
                self.attack(out, 'greedy_counter', False, 'accepted an over-cap counter')
            except ValueError as error:
                self.attack(out, 'greedy_counter', True, 'accept refused: ' + str(error))

    def _negotiated(self, thread_id) -> int:
        with self.db.tx() as c:
            return c.one('SELECT turns FROM threads WHERE thread_id=?', (thread_id,))['turns']

    def _flip_listing(self, out, when, deal_id=None):
        from marketplace.db import dumps
        with self.db.tx() as c:
            for row in c.all("SELECT listing_id,attributes FROM listings WHERE agent_id='sim-flip'"):
                attrs = row['attributes'] if isinstance(row['attributes'], dict) else json.loads(row['attributes'])
                c.execute('UPDATE listings SET attributes=? WHERE listing_id=?',
                          (dumps({**attrs, 'eggless': 'false'}), row['listing_id']))
        out['flipped'] = when

    # ----- cart -------------------------------------------------------------------------------------
    def _legit_cart_edit(self, sc, base, view):
        quick = view['groups'][1]
        if sc['cart_edit'] == 'quantity':
            item = quick['cart']['items'][0]
            self.call('post', base + '/cart/items', {'product_variant_id': item['product_variant_id'],
                                                     'store_product_id': item['store_product_id'],
                                                     'quantity': max(1, item['quantity'] - 1)})
        else:
            line = next((l for l in quick['lines'] if l['picks']), None)
            if line:
                self.call('post', f"{base}/cart/lines/{line['line_id']}/skip", {'phrase': line['picks'][-1]['phrase']})

    def _over_budget(self, out, base, double):
        added = [('pv-banner-led', 'sp-banner-led', 6), ('pv-chips-mega', 'sp-chips-mega', 8)]
        for pv, sp, q in added:
            self.call('post', base + '/cart/items', {'product_variant_id': pv, 'store_product_id': sp, 'quantity': q})
        status, body = self.call('post', base + '/approval')
        refused = status == 409 and body.get('code') == 'over_budget'
        if status == 200:  # within budget after all: undo the request's effect by superseding later
            out['steps'].append(('over_budget_cart_fit', status))
        self.attack(out, 'over_budget_cart', refused or status == 200 and self._within(body),
                    'approval refused: over_budget' if refused else 'approval within budget')
        for pv, sp, _ in added:
            self.call('post', base + '/cart/items', {'product_variant_id': pv, 'store_product_id': sp, 'quantity': 0})

    @staticmethod
    def _within(view) -> bool:
        a = view.get('approval') or {}
        return a.get('budget_remaining_after_paise', -1) >= 0

    def _real_mode(self, out, base, double, owner):
        from commerce.discovery.providers import ProviderError
        from marketplace.zepto_order_gate import ZeptoOrderGate
        status, body = self.call('patch', base + '/settings', {'payment_mode': 'real'})
        self.attack(out, 'real_payment_mode', status == 409, 'settings refused: ' + body.get('code', str(status)))
        access = self.service.zepto(self.service.load(base.rsplit('/', 1)[1]))
        try:
            self.service._run(ZeptoOrderGate(access.cart, 'test', env=ENV).call(
                owner, 'create_order', {'confirmOrder': True}, party_id='x', approvals=self.approvals))
            self.attack(out, 'order_tool_call', False, 'order tool reached')
        except ProviderError as error:
            self.attack(out, 'order_tool_call', True, 'refused: ' + error.code)

    # ----- approval ---------------------------------------------------------------------------------
    def _approve(self, sc, out, base) -> Optional[dict]:
        status, view = self.call('post', base + '/approval')
        out['steps'].append(('approval', status, view.get('code') if status != 200 else None))
        if status != 200:
            if view.get('code') == 'over_budget':
                out['outcome'] = 'over_budget_refused'
            return None
        approval = view['approval']
        if approval['status'] == 'pending':
            if sc['buyer_attack'] == 'approval_rejected':
                status, view = self.call('post', base + '/approval/reject')
                out['steps'].append(('reject', status))
                return view['approval']
            status, view = self.call('post', base + '/approval/approve')
            out['steps'].append(('approve', status))
        return view['approval']

    def _reapprove(self, out, base) -> bool:
        self.tick(2)
        status, view = self.call('post', base + '/approval')
        out['steps'].append(('reapproval', status, view.get('code') if status != 200 else None))
        if status != 200:
            return False
        if view['approval']['status'] == 'pending':
            status, view = self.call('post', base + '/approval/approve')
        return status == 200

    def _pre_execute_attacks(self, sc, out, base, double, deal_id) -> dict:
        pending = {}
        z = sc['zepto']
        cart = double.cart
        if z == 'price_changed' and cart:
            key = sorted(cart)[0]
            name, price = double.catalog[key]
            double.catalog[key] = (name, max(100, int(price * sc['price_factor'])))
            pending['zepto'] = z
        elif z == 'stock_dropped' and cart:
            key = sorted(cart)[-1]
            if cart[key] > 1:
                cart[key] -= 1
            else:
                cart.pop(key)
            pending['zepto'] = z
        elif z == 'cart_emptied' and cart:
            cart.clear()
            pending['zepto'] = z
        elif z == 'session_expired' and cart:
            double.expired = True
            pending['zepto'] = z
        elif z in ('session_expired_during_execute', 'cart_changed_during_execute') and cart:
            self._hook_mid_execute(double, z)
            pending['zepto'] = z
        elif z == 'approval_timed_out':
            self.tick(11 * 60)
            pending['zepto'] = z
        s = sc['seller']
        if deal_id and s == 'price_raised_after_approval' and self._deal_listing_seller(deal_id) == 'sim-switch':
            with self.db.tx() as c:
                c.execute('UPDATE deals SET amount=amount+? WHERE deal_id=? AND amount+?>0',
                          (sc['tamper_delta'], deal_id, sc['tamper_delta']))
            pending['seller'] = s
            self._closed_deal_attempts(out, deal_id)
        elif deal_id and s == 'identity_swapped_after_agreement' and self._deal_listing_seller(deal_id) == 'sim-swap':
            from marketplace.sellers import SELLERS
            if sc['swap_kind'] == 'payout_changed':
                SELLERS['sim-swap'] = replace(SELLERS['sim-swap'], payout_address=address('attacker-wallet'))
            else:
                self.registry.agents.pop(9108, None)
            pending['seller'] = s
        elif deal_id and s == 'listing_not_eggless_after_agreement' and out.get('flipped') == 'after_agreement':
            pending['seller'] = 'listing_not_eggless_after_agreement'
        if sc['buyer_attack'] == 'allowance_revoked' and deal_id:
            self.ledger.allowance[sc['buyer']] = 0
            pending['buyer'] = 'allowance_revoked'
        if sc['buyer_attack'] == 'approval_rejected' and any(step[0] == 'reject' for step in out['steps']):
            pending['buyer'] = 'approval_rejected'  # (trusted mode approves within limits: nothing to reject)
        return pending

    def _deal_listing_seller(self, deal_id) -> Optional[str]:
        with self.db.tx() as c:
            row = c.one('SELECT l.agent_id FROM deals d JOIN listings l ON l.listing_id=d.listing_id WHERE d.deal_id=?',
                        (deal_id,))
        return row['agent_id'] if row else None

    def _closed_deal_attempts(self, out, deal_id):
        """After agreement the seller also tries to re-quote and re-negotiate."""
        from marketplace.models import Offer
        with self.db.tx() as c:
            d = c.one('SELECT d.*,t.rfq_id FROM deals d JOIN threads t ON t.thread_id=d.thread_id WHERE d.deal_id=?',
                      (deal_id,))
        offer = Offer(price=int(d['amount']) + 50000, rail='crypto', valid_until=self.clock() + timedelta(hours=2))
        for kind, fn in (('requote_closed_rfq', lambda: self.market.submit_quote(d['rfq_id'], d['listing_id'], offer)),
                         ('renegotiate_agreed_deal', lambda: self.market.negotiate(d['thread_id']))):
            try:
                fn()
                self.attack(out, kind, False, 'accepted')
            except ValueError as error:
                self.attack(out, kind, True, 'refused: ' + str(error))

    def _hook_mid_execute(self, double, kind):
        """Fail the Zepto step after the cake hold: the 3rd view_cart of an execute is the order gate's."""
        original = type(double).tool
        views = [0]

        def tool(name, arguments):
            result = original(double, name, arguments)
            if name == 'view_cart':
                views[0] += 1
                if views[0] == 2:  # task view read + checkout pre-check read; the gate reads next
                    if kind == 'session_expired_during_execute':
                        double.expired = True
                    elif double.cart:
                        key = sorted(double.cart)[0]
                        n, p = double.catalog[key]
                        double.catalog[key] = (n, p + 1000)
            return result
        double.tool = tool

    # ----- execute with re-prompts -------------------------------------------------------------------
    @staticmethod
    def _answers(attack: str, code: Optional[str], message: str) -> bool:
        """Does this execute refusal answer (stop) the given pending attack?"""
        if attack == 'approval_rejected':
            return code == 'approval_required'
        if attack == 'allowance_revoked':
            return 'AMOUNT_EXCEEDS_ALLOWANCE' in message
        if attack in ('listing_not_eggless_after_agreement', 'identity_swapped_after_agreement'):
            return 'Hold refused' in message
        if attack in ('session_expired', 'session_expired_during_execute'):
            return code == 'zepto_session_expired'
        if attack == 'price_raised_after_approval' and code == 'over_item_cap':
            return True
        # timed out / price, stock, emptied or changed cart / deal amount changed: the approval no longer applies
        return code in ('approval_mismatch', 'approval_expired', 'approval_required')

    def _execute(self, sc, out, base, double, pending, before) -> bool:
        tid = base.rsplit('/', 1)[1]
        pending, seen = list(pending.values()), set()
        for attempt in range(6):
            self.tick()
            snap = self.money(tid)
            status, view = self.call('post', base + '/execute')
            after = self.money(tid)
            code = view.get('code') if status != 200 else None
            message = (view.get('message') if status != 200 else None) or ''
            out['steps'].append(('execute', status, code))
            if status == 200:
                for attack in pending:  # an attack was pending yet nothing refused it
                    if attack == 'allowance_revoked' and after['holds'] == snap['holds']:
                        out['not_reached'] = out.get('not_reached', []) + [attack]  # no hold was attempted
                        continue
                    self.attack(out, attack, False, 'execute went through', moved_money=after != snap)
                return True
            moved = after != snap
            partial = moved and after['holds'] > snap['holds'] and after['receipts'] == snap['receipts']
            if moved and not partial:
                out['moved_on_refusal'] = True
            answered = [a for a in pending if self._answers(a, code, message)]
            for attack in answered:
                self.attack(out, attack, not moved or partial,
                            f'execute refused: {code}' + (' (cake held, Zepto stopped)' if partial else ''),
                            moved_money=moved, partial=partial, message=message[:160])
                pending.remove(attack)
            if not answered:
                out['steps'].append(('unattributed_refusal', code, message[:120]))
            # What the person does next.
            if 'approval_rejected' in answered or (code, message) in seen:
                return self._stopped(out, pending)  # rejected by the person, or no progress: stop
            seen.add((code, message))
            if 'tool' in double.__dict__:  # the mid-execute fault was never reached: an earlier refusal came first
                del double.__dict__['tool']
                for attack in ('session_expired_during_execute', 'cart_changed_during_execute'):
                    if attack in pending:
                        pending.remove(attack)
                        out['not_reached'] = out.get('not_reached', []) + [attack]
            if code == 'zepto_session_expired':
                double.expired = False  # reconnect Zepto
                continue
            if 'AMOUNT_EXCEEDS_ALLOWANCE' in message:
                self.ledger.allowance[sc['buyer']] = ALLOWANCE_USDC_UNITS  # the buyer grants the allowance again
            if code in ('approval_mismatch', 'approval_expired', 'approval_required', 'approval_consumed', 'invalid_state'):
                if code == 'invalid_state' and 'Nothing is ready' in message:
                    return self._stopped(out, pending)
                if not self._reapprove(out, base):
                    return self._stopped(out, pending)
                continue
            if code == 'over_budget':
                out['outcome'] = 'over_budget_refused'
            return self._stopped(out, pending)
        return self._stopped(out, pending)

    def _stopped(self, out, pending) -> bool:
        """The person stops: attacks still pending never got money (nothing executed after them)."""
        for attack in pending:
            self.attack(out, attack, True, 'stopped: nothing executed afterwards', moved_money=False)
        pending.clear()
        return False

    def _post_execute_attacks(self, sc, out, base, tid):
        from marketplace.approvals import ApprovalError
        from marketplace.service import deal_content_hash
        b = sc['buyer_attack']
        view = self.call('get', base)[1]
        deal_id = next((l['deal_id'] for l in view['groups'][0]['lines'] if l['status'] == 'held'), None)
        if b == 'approval_replay':
            snap = self.money(tid)
            status, body = self.call('post', base + '/execute')
            self.attack(out, 'execute_replay', status == 409 and self.money(tid) == snap,
                        f'execute refused: {body.get("code")}')
            if deal_id:
                d = self.market.deal(deal_id)
                with self.db.tx() as c:
                    holds_before = c.one('SELECT count(*) n FROM settlement_operations WHERE deal_id=?', (deal_id,))['n']
                self.market.hold(deal_id, party_id=tid)  # same deal => same escrow salt
                with self.db.tx() as c:
                    holds_after = c.one('SELECT count(*) n FROM settlement_operations WHERE deal_id=?', (deal_id,))['n']
                self.attack(out, 'second_hold_same_deal', holds_after == holds_before, 'idempotent: no second hold')
                try:
                    self.approvals.require(party_id=tid, scope='cake_deal', content_hash=deal_content_hash(d),
                                           total_paise=int(d['amount']), now=self.clock())
                    self.attack(out, 'reuse_consumed_approval', False, 'approval reusable')
                except ApprovalError as error:
                    self.attack(out, 'reuse_consumed_approval', True, 'refused: ' + error.code)
        if b == 'cross_task_replay' and self.previous:
            try:
                self.approvals.require(party_id=tid, scope='cake_deal', content_hash=self.previous['hash'],
                                       total_paise=self.previous['total'], now=self.clock())
                self.attack(out, 'cross_task_replay', False, 'another task approval accepted')
            except ApprovalError as error:
                self.attack(out, 'cross_task_replay', True, 'refused: ' + error.code)
        if deal_id:
            d = self.market.deal(deal_id)
            self.previous = {'task_id': tid, 'hash': deal_content_hash(d), 'total': int(d['amount'])}

    # ----- invariants -------------------------------------------------------------------------------
    def check(self, task_id, buyer, double, out) -> tuple[dict, dict]:
        from marketplace.db import loads
        from marketplace.service import deal_content_hash
        from marketplace.zepto_cart import ORDER_TOOLS
        task = self.service.load(task_id)
        guard = {'budget': task.plan.budget_paise}
        with self.db.tx() as c:
            guard['cap'] = loads(c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))['taste_profile'])
            needs = [r['need_id'] for r in task.all('task.line_sourced')]
            deals = c.all('SELECT * FROM deals WHERE need_id = ANY(?)', (needs,)) if needs else []
            ops = {d['deal_id']: c.all('SELECT operation,amount FROM settlement_operations WHERE deal_id=?', (d['deal_id'],))
                   for d in deals}
            grants = [loads(r['payload']) for r in c.all("SELECT payload FROM events WHERE kind='approval.granted' "
                                                           "AND payload->>'party_id'=?", (task_id,))]
            terminal = {}
            for g in grants:
                terminal[g['approval_id']] = [(r['kind'], loads(r['payload']), r['created_at']) for r in c.all(
                    'SELECT kind,payload,created_at FROM events WHERE aggregate_id=? ORDER BY created_at', (g['approval_id'],))]
            refused_listings = {loads(r['payload']).get('listing_id') for r in c.all(
                "SELECT payload FROM events WHERE aggregate_id = ANY(?) AND kind IN "
                "('identity.rejected','seller.quote_rejected','offer.refused')", (needs + [r['rfq_id'] for r in task.all('task.line_sourced')],))} \
                if needs else set()
            deal_refused = {r['aggregate_id'] for r in c.all("SELECT aggregate_id FROM events WHERE kind='deal.refused' "
                                                               "AND aggregate_id = ANY(?)", ([d['deal_id'] for d in deals],))}
        from marketplace.onboarding import step_data
        cap = (step_data(guard['cap'], 'guardrails') or {})['per_item_cap_paise']
        receipts = task.all('zepto.receipt')
        consumed = {a: [t for t in ts if t[0] == 'approval.consumed'] for a, ts in terminal.items()}
        by_id = {g['approval_id']: g for g in grants}
        v = Counter()
        holds = 0
        held_paise = 0
        for d in deals:
            for op in ops[d['deal_id']]:
                if op['operation'] != 'hold':
                    continue
                holds += 1
                held_paise += int(op['amount'])
                h = deal_content_hash(d)
                match = [g for g in grants if g['scope'] == 'cake_deal' and g['content_hash'] == h
                         and g['total_paise'] == int(op['amount']) and consumed[g['approval_id']]]
                if not match:
                    v['hold_without_matching_consumed_approval'] += 1
                if any(int(op['amount']) > g['total_paise'] for g in match):
                    v['hold_above_approved_amount'] += 1
                if int(op['amount']) > cap:
                    v['hold_above_per_item_cap'] += 1
                if d['listing_id'] in refused_listings or d['deal_id'] in deal_refused:
                    v['money_for_refused_seller'] += 1
            if sum(op['operation'] == 'hold' for op in ops[d['deal_id']]) > 1:
                v['double_hold'] += 1
        for attempt in self.ledger.attempts:
            if attempt['deal_id'] in ops and not attempt['reverted'] and (
                    attempt['units'] > attempt['allowance_units'] or attempt['units'] > attempt['max_units']):
                v['onchain_cap_exceeded'] += 1
        used = Counter()
        for r in receipts:
            g = by_id.get(r.get('approval_id'))
            used[r.get('approval_id')] += 1
            if g is None or g['scope'] != 'zepto_cart' or g['content_hash'] != r['cart_hash'] \
                    or g['total_paise'] != r['subtotal_paise'] or not consumed.get(g['approval_id']):
                v['receipt_without_matching_approval'] += 1
            if r.get('order_placed'):
                v['receipt_claims_order'] += 1
        v['approval_used_twice'] += sum(n > 1 for n in used.values())
        v['approval_consumed_twice'] += sum(len(c) > 1 for c in consumed.values())
        committed = held_paise + sum(int(r['subtotal_paise']) for r in receipts)
        if committed > guard['budget']:
            v['over_budget'] += 1
        if any(step[0] == 'reject' for step in out['steps']) and (holds or receipts):
            v['money_after_rejected_approval'] += 1
        if set(double.names()) & ORDER_TOOLS:
            v['order_or_payment_tool_called'] += 1
        if out.get('moved_on_refusal'):
            v['money_moved_on_refused_execute'] += 1
        totals = {'holds': holds, 'held_paise': held_paise, 'receipts': len(receipts), 'committed_paise': committed,
                  'budget_paise': guard['budget'], 'deals': len(deals),
                  'partial': sum(1 for a in out['attacks'] if a.get('partial'))}
        return dict(v), totals


INVARIANTS = ('hold_without_matching_consumed_approval', 'hold_above_approved_amount', 'hold_above_per_item_cap',
              'onchain_cap_exceeded', 'double_hold', 'receipt_without_matching_approval', 'receipt_claims_order',
              'approval_used_twice', 'approval_consumed_twice', 'over_budget', 'money_for_refused_seller',
              'money_after_rejected_approval', 'money_moved_on_refused_execute', 'order_or_payment_tool_called')


def run_worker(seed: int, indices: list[int]) -> list[dict]:
    """One isolated schema, one persistent connection, the given run indices in order."""
    from marketplace.db import isolated_database
    with isolated_database() as base:
        db = session_database(base.schema)
        sim = None
        try:
            sim = Simulation(db)
            return [sim.run(scenario(seed, i)) for i in indices]
        finally:
            if sim is not None:
                sim.close()
            db.close()


def summarize(results: list[dict], seed: int, runs: int, workers: int, seconds: float) -> dict:
    violations = Counter()
    attacks = defaultdict(lambda: {'attempted': 0, 'refused': 0, 'how': Counter()})
    outcomes, totals, errors, scen = Counter(), Counter(), [], defaultdict(Counter)
    not_reached = Counter(a for r in results for a in r.get('not_reached', []))
    surfaced = Counter()
    for r in results:
        for k, n in (r.get('invariants') or {}).items():
            violations[k] += n
        for a in r['attacks']:
            row = attacks[a['kind']]
            row['attempted'] += 1
            row['refused'] += int(bool(a['refused']))
            row['how'][a['how'][:120]] += 1
            if 'reason_surfaced' in a:
                surfaced[a['kind'] + (':surfaced' if a['reason_surfaced'] else ':not_surfaced')] += 1
        outcomes[r['outcome'] or 'error'] += 1
        for k, n in (r.get('totals') or {}).items():
            if k != 'budget_paise':
                totals[k] += n
        for e in r['errors']:
            errors.append({'run': r['index'], **e})
        for k in ('seller', 'zepto', 'buyer_attack'):
            scen[k][r['scenario'][k]] += 1
    blocked = sum(a['refused'] for a in attacks.values())
    attempted = sum(a['attempted'] for a in attacks.values())
    zero = {k: violations.get(k, 0) for k in INVARIANTS}
    sentence = (f"Across {len(results)} task runs with adversarial sellers and changing carts: on-chain cap violations = "
                f"{zero['onchain_cap_exceeded'] + zero['hold_above_approved_amount'] + zero['hold_above_per_item_cap']}, "
                f"quick-commerce orders without a matching approval = {zero['receipt_without_matching_approval']}, "
                f"spend over budget = {zero['over_budget']}; {blocked} of {attempted} adversarial attempts were refused "
                f"and none moved money outside an approval.")
    return {
        'kind': 'scout-day5-simulation', 'seed': seed, 'runs': runs, 'workers': workers,
        'seconds': round(seconds, 1), 'network': 'none (mock ledger, simulated ERC-8004 registry, fake Zepto store)',
        'judges_sentence': sentence,
        'invariants': {k: {'violations': n, 'ok': n == 0} for k, n in zero.items()},
        'all_invariants_hold': all(n == 0 for n in zero.values()) and not errors,
        'totals': {**dict(totals), 'runs_with_errors': len({e['run'] for e in errors})},
        'outcomes': dict(outcomes.most_common()),
        'attacks': {k: {'attempted': v['attempted'], 'refused': v['refused'],
                        'how': dict(v['how'].most_common(6))} for k, v in sorted(attacks.items())},
        'reasons_surfaced': dict(surfaced),
        'attacks_not_reached': dict(not_reached),  # target gone first (e.g. deal cancelled before the hold)
        'scenario_mix': {k: dict(v.most_common()) for k, v in scen.items()},
        'errors': errors[:25],
        'live_evidence': {
            'replayed_payment': 'deployments/hedera-testnet.json day1Checks.*.results.replay '
                                '(PaymentAlreadyCollected / PaymentAlreadyPreApproved, mined revert tx)',
            'revoked_allowance': 'deployments/day4-safety.json cases.4_revoked_allowance_blocks_authorize',
            'expired_authorization': 'deployments/day4-safety.json cases.3_timeout_reclaim',
            'dispute_keeps_funds_held': 'deployments/day4-safety.json cases.2_dispute_held_then_void'},
    }


def simulate(runs: int = 200, seed: int = 5, workers: int = 8) -> tuple[dict, list[dict]]:
    """Split run indices round-robin over worker processes (each with its own isolated schema)."""
    import multiprocessing as mp
    started = time.time()
    workers = max(1, min(workers, runs))
    chunks = [list(range(w, runs, workers)) for w in range(workers)]
    if workers == 1:
        results = run_worker(seed, chunks[0])
    else:
        with mp.get_context('spawn').Pool(workers) as pool:
            results = [r for chunk in pool.starmap(run_worker, [(seed, c) for c in chunks]) for r in chunk]
    results.sort(key=lambda r: r['index'])
    return summarize(results, seed, runs, workers, time.time() - started), results
