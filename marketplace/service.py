from __future__ import annotations
import random
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from marketplace.db import dumps, loads, event
from marketplace.models import Limits, NeedInput, Offer, ProfileInput, ParsedNeed
from marketplace.providers import MockNeedParser, MockNegotiator, parser_input
from marketplace.discovery import discover, diverse
from marketplace.rfq import compare_quotes
from marketplace.settlement import settlement_from_env
from marketplace.sellers import SellerDesk
from marketplace.sellers.negotiation import AnchoredBuyerNegotiator


def utcnow(): return datetime.now(timezone.utc)
def dt(value): return datetime.fromisoformat(value.replace('Z','+00:00'))
def uid(): return str(uuid4())

def deal_content_hash(d):
    """SHA-256 binding a cake-deal approval to this exact deal, seller, amount and rail."""
    import hashlib, json
    body={'deal_id':d['deal_id'],'listing_id':d['listing_id'],'amount':int(d['amount']),'currency':d['currency'],'rail':d['rail']}
    return hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def require(row):
    if row is None: raise ValueError('Record not found')
    return row

class Marketplace:
    def __init__(self, db, clock=utcnow, parser=None, negotiator=None, settlement=None, user_graph=None, seller_verifier=None, approvals=None):
        self.db=db; self.clock=clock
        # Optional approval gate (marketplace.approvals): when set, every hold needs a live approval for the exact deal.
        self.approvals=approvals
        self.parser=parser or MockNeedParser(); self.negotiator=negotiator or MockNegotiator(); self.settlement=settlement or settlement_from_env()
        # With no configured buyer model, simulated sellers (Crumbs & Co.) are negotiated with the
        # deterministic anchored buyer policy; an explicitly configured negotiator is used everywhere.
        self.simulated_seller_negotiator=negotiator or AnchoredBuyerNegotiator()
        self.user_graph = user_graph
        # Simulated seller agents: registry verification, menu quotes, seller-side counters.
        self.sellers = SellerDesk(seller_verifier)

    def graph_engine(self):
        if self.user_graph is None:
            from marketplace.user_graph import configured_graph
            self.user_graph = configured_graph(self.db)
        return self.user_graph

    def create_graph_need(self, data):
        data.limits.check(self.clock())
        normalized, meta = self.graph_engine().prepare(data)
        # Single transaction: no partially initialized integrated need can escape.
        need_id = uid()
        with self.db.tx() as c:
            require(c.one('SELECT buyer_id FROM buyer_agents WHERE buyer_id=?', (data.buyer_id,)))
            if normalized.category_path:
                require(c.one('SELECT path FROM categories WHERE path=?', (normalized.category_path,)))
            normalized.limits.check(self.clock())
            parsed = dict(category_path=normalized.category_path,
                          attributes=normalized.attributes, city=normalized.city)
            parsed['user_graph'] = meta
            payload = normalized.model_dump(mode='json')
            payload['_graph_policy'] = {k: meta[k] for k in ('minimum_amount', 'maximum_amount', 'excluded_brands', 'product_family')}
            c.execute('INSERT INTO needs VALUES (?,?,?,?,?)', (need_id, data.buyer_id,
                dumps(payload), dumps(parsed), self.clock().isoformat()))
            event(c, need_id, 'need.created', {'category': normalized.category_path, 'engine': 'user_graph'}, self.clock())
        return {'need_id': need_id, 'category_path': normalized.category_path, 'engine': 'user_graph'}

    def graph_discovery(self, need_id):
        with self.db.tx() as c:
            need, parsed, limits, profile = self._need(c, need_id)
            if parsed['user_graph'].get('basket_selection'):
                saved = require(c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='discovery.completed' ORDER BY created_at DESC,event_id DESC LIMIT 1", (need_id,)))
                result = loads(saved['payload'])
                for candidate in result['rfq_candidates']:
                    current = self._rfq_eligible(c, candidate['listing_id'], need, limits)
                    if (str(current['category']), loads(current['attributes']), current['title'], current['agent_id']) != (
                            candidate['category'], candidate['attributes'], candidate['title'], candidate['agent_id']):
                        raise ValueError('Saved basket listing changed; discover and select again')
                return result
            pool = discover(c, need, parsed, profile)
        result = self.graph_engine().run(need, parsed, profile, pool)
        # Models run outside the transaction. Revalidate current inventory before
        # saving the exact selection that RFQ creation will consume.
        with self.db.tx() as c:
            need, parsed, limits, profile = self._need(c, need_id)
            rows = []
            quotes = c.all("SELECT q.listing_id,q.payload FROM quotes q JOIN rfqs r ON r.rfq_id=q.rfq_id WHERE r.need_id=? AND r.status IN ('OPEN','CLOSED')", (need_id,))
            eligible_prices = {}
            for quote in quotes:
                offer = Offer.model_validate(loads(quote['payload']))
                try: self._valid(c, quote['listing_id'], offer, need, limits)
                except ValueError: continue
                eligible_prices[quote['listing_id']] = min(eligible_prices.get(quote['listing_id'], offer.price), offer.price)
            for row in result['rfq_candidates']:
                try:
                    current = self._rfq_eligible(c, row['listing_id'], need, limits)
                except ValueError:
                    continue
                if row['category'] != str(current['category']) or row['attributes'] != loads(current['attributes']) or row['title'] != current['title'] or row['agent_id'] != current['agent_id']:
                    result['warnings'].append('A listing changed during discovery and was removed; run discovery again to rescore it.')
                    continue
                row['price'] = current['price']
                row['stock'] = current['stock']
                row['affordability'] = 'quote_required' if current['price'] > limits.max_amount else 'asking_price'
                if row['listing_id'] in eligible_prices:
                    row['quote_price'] = eligible_prices[row['listing_id']]
                    row['affordability'] = 'eligible_quote'
                rows.append(row)
            result['rfq_candidates'] = rows
            result['shortlist'] = diverse([r for r in rows if r['affordability'] != 'quote_required'])
            if result['status'] != 'validation_failed':
                result['status'] = ('no_match' if not rows else 'low_confidence'
                                    if all(r['match']['confidence'] < .5 for r in rows) else 'ready')
            result['discovery_id'] = event(c, need_id, 'discovery.completed', result, self.clock())
        return result
    def profile(self, profile: ProfileInput):
        buyer_id=uid()
        with self.db.tx() as c:
            c.execute('INSERT INTO buyer_agents VALUES (?,?,?)',(buyer_id,profile.name,dumps(profile.model_dump())))
        return {'buyer_id':buyer_id}
    def _need(self,c,need_id,active=True):
        row=require(c.one('SELECT * FROM needs WHERE need_id=?',(need_id,)))
        need=loads(row['payload']); parsed=loads(row['parsed']); limits=Limits.model_validate(need['limits'])
        need['_need_id'] = need_id
        if active: limits.check(self.clock())
        profile=loads(require(c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?',(row['buyer_id'],)))['taste_profile'])
        return need,parsed,limits,profile
    def create_need(self, data: NeedInput):
        data.limits.check(self.clock())
        if data.category_path:
            parsed=ParsedNeed(category_path=data.category_path,attributes=data.attributes,city=data.city)
        else:
            parsed=self.parser.parse(parser_input(data.text),data.city)
            parsed.attributes.update(data.attributes)
        need_id=uid()
        with self.db.tx() as c:
            require(c.one('SELECT buyer_id FROM buyer_agents WHERE buyer_id=?',(data.buyer_id,)))
            require(c.one('SELECT path FROM categories WHERE path=?',(parsed.category_path,)))
            c.execute('INSERT INTO needs VALUES (?,?,?,?,?)',(need_id,data.buyer_id,dumps(data.model_dump(mode='json')),dumps(parsed.model_dump()),self.clock().isoformat()))
            event(c,need_id,'need.created',{'category':parsed.category_path},self.clock())
        return {'need_id':need_id, 'parsed':parsed.model_dump()}
    def discovery(self,need_id):
        with self.db.tx() as c:
            _, parsed, _, _ = self._need(c, need_id)
        if 'user_graph' in parsed:
            return self.graph_discovery(need_id)
        with self.db.tx() as c:
            need,parsed,limits,profile=self._need(c,need_id)
            result=discover(c,need,parsed,profile)
            result['rfq_candidates'],result['rejected_sellers']=self.sellers.screen(result['rfq_candidates'],profile,c)
            quotes=c.all("SELECT q.listing_id,q.payload FROM quotes q JOIN rfqs r ON r.rfq_id=q.rfq_id WHERE r.need_id=? AND r.status IN ('OPEN','CLOSED')",(need_id,))
            eligible_prices={}
            for quote in quotes:
                offer=Offer.model_validate(loads(quote['payload']))
                try: self._valid(c,quote['listing_id'],offer,need,limits)
                except ValueError: continue
                eligible_prices[quote['listing_id']]=min(eligible_prices.get(quote['listing_id'],offer.price),offer.price)
            affordable=[]
            for row in result['rfq_candidates']:
                if row['listing_id'] in eligible_prices:
                    row['quote_price']=eligible_prices[row['listing_id']]
                    row['affordability']='eligible_quote'
                if row['affordability']!='quote_required': affordable.append(row)
            result['shortlist']=diverse(affordable)
            return result
    def start_rfq(self,need_id,deadline_seconds=15,min_quotes=3,seed=42,discovery_id=None):
        with self.db.tx() as c:
            need,parsed,limits,profile=self._need(c,need_id)
            if c.one("SELECT rfq_id FROM rfqs WHERE need_id=? AND status IN ('SEALED','OPEN')",(need_id,)): raise ValueError('An RFQ is already active')
            if c.one('SELECT deal_id FROM deals WHERE need_id=?',(need_id,)): raise ValueError('Need already has a deal')
            if 'user_graph' in parsed:
                if discovery_id:
                    snapshot = c.one("SELECT payload FROM events WHERE event_id=? AND aggregate_id=? AND kind='discovery.completed'", (discovery_id, need_id))
                else:
                    snapshot = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='discovery.completed' ORDER BY created_at DESC,event_id DESC LIMIT 1", (need_id,))
                if snapshot is None: raise ValueError('Run discovery before creating an integrated RFQ')
                candidates = []
                for row in loads(snapshot['payload'])['rfq_candidates']:
                    try: current = self._rfq_eligible(c, row['listing_id'], need, limits)
                    except ValueError: continue
                    if row['category'] != str(current['category']) or row['attributes'] != loads(current['attributes']) or row['title'] != current['title'] or row['agent_id'] != current['agent_id']: continue
                    candidates.append(row)
            else:
                if discovery_id: raise ValueError('Discovery ID requires an integrated need')
                candidates,_=self.sellers.screen(discover(c,need,parsed,profile)['rfq_candidates'],profile,c)
            if not candidates: raise ValueError('No qualified sellers')
            deadline=min(self.clock()+timedelta(seconds=deadline_seconds),limits.expires_at)
            rfq_id=uid()
            c.execute('INSERT INTO rfqs VALUES (?,?,?,?,?,?)',(rfq_id,need_id,deadline.isoformat(),'SEALED',min_quotes,seed))
            for row in candidates:
                c.execute('INSERT INTO rfq_candidates VALUES (?,?)',(rfq_id,row['listing_id']))
            if 'user_graph' in parsed:
                event(c, rfq_id, 'rfq.selection', {'version': 2, 'categories': {r['listing_id']: r['category'] for r in candidates}}, self.clock())
            event(c,rfq_id,'rfq.sealed',{'sellers':len(candidates),'deadline':deadline.isoformat()},self.clock())
        return self.rfq(rfq_id)
    def _eligible(self,c,listing_id,need):
        row=require(c.one('SELECT l.*,a.status FROM listings l JOIN agents a ON a.agent_id=l.agent_id WHERE l.listing_id=?',(listing_id,)))
        if row['status']!='active' or row['stock']<=0 or need['city'] not in loads(row['ships_to']): raise ValueError('Seller is no longer eligible')
        if need.get('local_only') and row['city']!=need['city']: raise ValueError('Local delivery required')
        if any(str(loads(row['attributes']).get(k,'')).casefold()!=v.casefold() for k,v in need.get('hard_attributes',{}).items()): raise ValueError('Hard attribute mismatch')
        policy = need.get('_graph_policy')
        if policy:
            if need['category_path'] and str(row['category']) != need['category_path']: raise ValueError('Fixed category mismatch')
            if loads(row['attributes']).get('brand', '').casefold() in [b.casefold() for b in policy['excluded_brands']]: raise ValueError('Excluded brand')
            if policy.get('product_family'):
                import re
                if not re.search(r'\b' + re.escape(policy['product_family']) + r'(?:\b|\d)', loads(row['attributes']).get('model', ''), re.I):
                    raise ValueError('Product family mismatch')
            if need.get('_need_id'):
                selections = c.all("SELECT e.payload FROM events e JOIN rfqs r ON e.aggregate_id=r.rfq_id WHERE r.need_id=? AND e.kind='rfq.selection'", (need['_need_id'],))
                for selection in selections:
                    category = loads(selection['payload'])['categories'].get(listing_id)
                    if category is not None and str(row['category']) != category: raise ValueError('Saved selection category changed')
        return row

    def _rfq_eligible(self, c, listing_id, need, limits):
        row = self._eligible(c, listing_id, need)
        if row['min_acceptable_price'] > limits.max_amount: raise ValueError('No affordable quote possible')
        if not set(loads(row['accepted_rails'])) & set(limits.allowed_rails): raise ValueError('No permitted rail')
        if row['price'] < need.get('_graph_policy', {}).get('minimum_amount', 0): raise ValueError('Below minimum price')
        maximum = need.get('_graph_policy', {}).get('maximum_amount')
        if maximum is not None and row['price'] > maximum: raise ValueError('Above maximum price filter')
        return row
    def _valid(self,c,listing_id,offer,need,limits,check_cap=True):
        row=self._eligible(c,listing_id,need)
        limits.check(self.clock(), offer.price if check_cap else None, offer.rail)
        if offer.currency!=limits.currency or offer.rail not in loads(row['accepted_rails']): raise ValueError('Offer rail or currency mismatch')
        if offer.valid_until<=self.clock(): raise ValueError('Offer expired')
        if offer.price<row['min_acceptable_price']: raise ValueError('Seller declined offer')
        if offer.price < need.get('_graph_policy', {}).get('minimum_amount', 0): raise ValueError('Offer below minimum price')
        maximum = need.get('_graph_policy', {}).get('maximum_amount')
        if maximum is not None and offer.price > maximum: raise ValueError('Offer above maximum price filter')
        return row
    def submit_quote(self,rfq_id,listing_id,offer,asked_at=None):
        # ``asked_at`` (internal: mock_quotes only) is when Scout asked its own in-process seller agents; their answer
        # counts as given then, however long the model and database took to write it. External quotes use the clock.
        with self.db.tx() as c:
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(rfq_id,)))
            need,_,limits,_=self._need(c,rfq['need_id'])
            if rfq['status']!='SEALED' or (asked_at or self.clock())>=dt(rfq['deadline']): raise ValueError('Quote deadline passed')
            require(c.one('SELECT listing_id FROM rfq_candidates WHERE rfq_id=? AND listing_id=?',(rfq_id,listing_id)))
            self._valid(c,listing_id,offer,need,limits,check_cap=False)
            if offer.valid_until<=dt(rfq['deadline']): raise ValueError('Quote must remain valid after unsealing')
            if c.one('SELECT quote_id FROM quotes WHERE rfq_id=? AND listing_id=?',(rfq_id,listing_id)): raise ValueError('Quote already submitted')
            c.execute('INSERT INTO quotes VALUES (?,?,?,?,?)',(uid(),rfq_id,listing_id,dumps(offer.model_dump(mode='json')),self.clock().isoformat()))
        return {'submitted':True}
    def mock_quotes(self,rfq_id):
        # Mock seller price policy runs in code and never sends private floors to a model.
        asked_at=self.clock()  # every in-process seller is asked now; a slow answer is still an answer to this ask
        with self.db.tx() as c:
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(rfq_id,)))
            if rfq['status']!='SEALED' or asked_at>=dt(rfq['deadline']): raise ValueError('Quote deadline passed')
            need,_,limits,profile=self._need(c,rfq['need_id'])
            rows=c.all('SELECT l.* FROM rfq_candidates r JOIN listings l ON r.listing_id=l.listing_id WHERE r.rfq_id=? AND NOT EXISTS (SELECT 1 FROM quotes q WHERE q.rfq_id=r.rfq_id AND q.listing_id=r.listing_id)',(rfq_id,))
        random.Random(rfq['seed']).shuffle(rows)
        for row in rows:
            rail=next(r for r in loads(row['accepted_rails']) if r in limits.allowed_rails)
            offer=Offer(price=max(row['min_acceptable_price'],row['price']*92//100,need.get('_graph_policy',{}).get('minimum_amount',0)),rail=rail,valid_until=dt(rfq['deadline'])+timedelta(minutes=30))
            if (seller:=self.sellers.record(row['agent_id'])) is not None:
                with self.db.tx() as c: offer,reasons=self.sellers.offer_for(seller,need,profile,row,rail,dt(rfq['deadline'])+timedelta(minutes=30),self.clock(),c=c)
                if offer is None:
                    with self.db.tx() as c: event(c,rfq_id,'seller.quote_rejected',{'listing_id':row['listing_id'],'reasons':reasons},self.clock())
                    continue
            self.submit_quote(rfq_id,row['listing_id'],offer,asked_at=asked_at)
        return self.rfq(rfq_id)
    def rfq(self,rfq_id):
        with self.db.tx() as c:
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(rfq_id,)))
            rows=c.all('SELECT * FROM quotes WHERE rfq_id=?',(rfq_id,))
            result={'rfq_id':rfq_id,'need_id':rfq['need_id'],'status':rfq['status'],'deadline':rfq['deadline'],'received':len(rows),'minimum':rfq['min_quotes'],'quotes':[]}
            # Explicit unseal is required even if the deadline has elapsed.
            if rfq['status']!='SEALED':
                random.Random(rfq['seed']).shuffle(rows)
                for row in rows:
                    result['quotes'].append({'listing_id':row['listing_id'],'offer':loads(row['payload'])})
            return result
    def unseal(self,rfq_id):
        with self.db.tx() as c:
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(rfq_id,)))
            need,_,limits,_=self._need(c,rfq['need_id'])
            if self.clock()<dt(rfq['deadline']): raise ValueError('RFQ remains sealed until its deadline')
            if rfq['status']!='SEALED': return {'status':rfq['status']}
            rows=c.all('SELECT * FROM quotes WHERE rfq_id=?',(rfq_id,)); eligible=[]
            random.Random(rfq['seed']).shuffle(rows)
            for row in rows:
                offer=Offer.model_validate(loads(row['payload']))
                try: self._valid(c,row['listing_id'],offer,need,limits)
                except ValueError: continue
                eligible.append((row,offer))
            status='OPEN' if len(eligible)>=rfq['min_quotes'] else 'INCOMPLETE'
            c.execute('UPDATE rfqs SET status=? WHERE rfq_id=?',(status,rfq_id))
            # Stable sorting preserves seeded random order for equivalent quotes.
            eligible=compare_quotes(eligible,rfq['seed'])
            if status=='OPEN':
                for row,offer in eligible[:3]:
                    thread_id=uid()
                    c.execute('INSERT INTO threads VALUES (?,?,?,?,?,?)',(thread_id,rfq_id,row['listing_id'],'NEGOTIATING',0,dumps(offer.model_dump(mode='json'))))
                    self._message(c,thread_id,'seller','Sealed quote opened.',offer,True)
            event(c,rfq_id,'rfq.unsealed',{'eligible_quotes':len(eligible),'status':status},self.clock())
        return self.rfq(rfq_id)
    def _message(self,c,thread_id,role,text,offer=None,acceptable=None):
        if len(text)>1000: raise ValueError('Message exceeds thread limit')
        last=c.one('SELECT max(created_at) ts FROM messages WHERE thread_id=?',(thread_id,))['ts']
        timestamp=max(self.clock(),dt(last)+timedelta(microseconds=1)) if last else self.clock()
        c.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,?)',(uid(),thread_id,role,text,dumps(offer.model_dump(mode='json')) if offer else None,int(acceptable) if acceptable is not None else None,timestamp.isoformat()))
    def threads(self,rfq_id):
        with self.db.tx() as c:
            rows=c.all('SELECT * FROM threads WHERE rfq_id=? ORDER BY thread_id',(rfq_id,))
            for row in rows:
                row['current_offer']=loads(row['current_offer'])
                row['messages']=c.all('SELECT role,text,offer,acceptable,created_at FROM messages WHERE thread_id=? ORDER BY created_at,message_id',(row['thread_id'],))
                for msg in row['messages']: msg['offer']=loads(msg['offer'])
            return rows
    def negotiate(self,thread_id,buyer=None):
        """``buyer`` overrides the buyer negotiator for this one turn (the task flow passes a per-buyer
        GrokBuyerNegotiator carrying that buyer's private ceiling).

        The buyer and seller models run with no transaction (and so no schema lock) held: one short tx reads the
        thread, the models run, and a second tx writes the turn only if the thread is unchanged since the read."""
        with self.db.tx() as c:
            t=require(c.one('SELECT * FROM threads WHERE thread_id=?',(thread_id,)))
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(t['rfq_id'],)))
            need,_,limits,_=self._need(c,rfq['need_id'])
            if t['status']!='NEGOTIATING' or t['turns']>=6: raise ValueError('Thread is closed or exhausted')
            self._consume_policy_check(c,thread_id)
            current=Offer.model_validate(loads(t['current_offer']))
            row=self._valid(c,t['listing_id'],current,need,limits)
            history=c.all('SELECT role,text,offer FROM messages WHERE thread_id=? ORDER BY created_at,message_id',(thread_id,))
            for msg in history: msg['offer']=loads(msg['offer'])
            buyer=buyer or (self.simulated_seller_negotiator if self.sellers.record(row['agent_id']) is not None else self.negotiator)
        proposal=buyer.propose(history,current)  # model call: no lock held
        # A buyer that walks away (its private ceiling is below the ask) sends no counter at all.
        walked=bool(getattr(buyer,'walked_away',False))
        acceptable=not walked
        if acceptable:
            # Enforce buyer limits before any proposed action is sent.
            with self.db.tx() as c:
                try: self._valid(c,t['listing_id'],proposal.offer,need,limits)
                except ValueError: acceptable=False
        taking=acceptable and bool(getattr(proposal,'accept',False)) and proposal.offer.price==current.price
        # A buyer that takes the current ask needs no seller reply: the deal closes at that ask below.
        reply=self.sellers.respond(row,history,current,proposal.offer) if acceptable and not taking else None  # model call: no lock
        with self.db.tx() as c:
            fresh=require(c.one('SELECT status,turns,current_offer FROM threads WHERE thread_id=?',(thread_id,)))
            if (fresh['status'],fresh['turns'],loads(fresh['current_offer']))!=(t['status'],t['turns'],loads(t['current_offer'])):
                raise ValueError('Thread changed during this turn; try again')
            if acceptable:  # limits re-checked under the write transaction (they may have changed meanwhile)
                need,_,limits,_=self._need(c,rfq['need_id'])
                try: self._valid(c,t['listing_id'],proposal.offer,need,limits)
                except ValueError: acceptable,reply=False,None
            if walked:
                self._message(c,thread_id,'buyer',proposal.text,None,None)  # no counter: nothing to accept or block
            else:
                self._message(c,thread_id,'buyer',proposal.text if acceptable else 'Proposed counter blocked by policy.',proposal.offer if acceptable else None,acceptable)
            if walked:
                pass
            elif taking:
                pass  # the buyer took the ask: no counter; accepted below once this turn is written
            elif reply is not None:
                current=reply.offer
                self._message(c,thread_id,'seller',reply.text,current,True)
            elif acceptable:
                current=proposal.offer
                self._message(c,thread_id,'seller','Accepted this counteroffer.',current,True)
            else:
                self._message(c,thread_id,'seller','Current quote remains available.',current,True)
            turns=t['turns']+1
            c.execute('UPDATE threads SET turns=?,current_offer=?,status=? WHERE thread_id=?',(turns,dumps(current.model_dump(mode='json')),'EXHAUSTED' if turns>=6 or walked else 'NEGOTIATING',thread_id))
            event(c,thread_id,'negotiation.turn',{'turn':turns,'acceptable':acceptable,**({'walked_away':True} if walked else {}),**({'seller_action':reply.action,'price':current.price} if reply else {})},self.clock())
        if taking and acceptable:
            deal=self.accept(thread_id)
            if deal and deal.get('deal_id'):
                return {'thread_id':thread_id,'acceptable':True,'turns':turns,'accepted':True,'deal_id':deal['deal_id']}
        return {'thread_id':thread_id,'acceptable':acceptable,'turns':turns}
    def _consume_policy_check(self,c,thread_id):
        count=c.one("SELECT count(*) n FROM events WHERE aggregate_id=? AND kind='policy.probe'",(thread_id,))['n']
        if count>=6: raise ValueError('Reservation tool call limit reached')
        event(c,thread_id,'policy.probe',{'call':count+1},self.clock())
    def is_acceptable(self,thread_id,offer):
        with self.db.tx() as c:
            t=require(c.one('SELECT * FROM threads WHERE thread_id=?',(thread_id,)))
            if t['status']!='NEGOTIATING': return False
            self._consume_policy_check(c,thread_id)
            rfq=require(c.one('SELECT need_id FROM rfqs WHERE rfq_id=?',(t['rfq_id'],)))
            try:
                need,_,limits,_=self._need(c,rfq['need_id']); self._valid(c,t['listing_id'],offer,need,limits)
                return True
            except ValueError: return False
    def accept(self,thread_id):
        refused=None
        with self.db.tx() as c:
            t=require(c.one('SELECT * FROM threads WHERE thread_id=?',(thread_id,)))
            old=c.one('SELECT deal_id FROM deals WHERE thread_id=?',(thread_id,))
            if old: return old
            if t['status'] not in ('NEGOTIATING','EXHAUSTED'): raise ValueError('Thread cannot accept')
            rfq=require(c.one('SELECT * FROM rfqs WHERE rfq_id=?',(t['rfq_id'],)))
            need,_,limits,profile=self._need(c,rfq['need_id'])
            if c.one('SELECT deal_id FROM deals WHERE need_id=?',(rfq['need_id'],)): raise ValueError('A winner already exists')
            offer=Offer.model_validate(loads(t['current_offer']))
            # Hard rules (dietary, seller verification) refuse the offer outright; they are never a ranking signal.
            refused=self._deal_screen(c,t['listing_id'],profile,offer.terms)
            if refused:
                self._refuse_offer(c,t,rfq,refused)
            else:
                self._valid(c,t['listing_id'],offer,need,limits)
                deal_id=uid()
                c.execute('UPDATE listings SET stock=stock-1 WHERE listing_id=? AND stock>0',(t['listing_id'],))
                c.execute('INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?)',(deal_id,rfq['need_id'],thread_id,t['listing_id'],'AGREED',offer.price,offer.rail,offer.currency,(self.clock()+timedelta(days=offer.delivery_days)).isoformat(),0))
                c.execute("UPDATE threads SET status='LOST' WHERE rfq_id=?",(t['rfq_id'],))
                c.execute("UPDATE threads SET status='AGREED' WHERE thread_id=?",(thread_id,))
                c.execute("UPDATE rfqs SET status='CLOSED' WHERE rfq_id=?",(t['rfq_id'],))
                event(c,deal_id,'deal.agreed',{'listing_id':t['listing_id']},self.clock())
                from marketplace.user_memory import reserve_purchase
                reserve_purchase(c, c.one('SELECT * FROM deals WHERE deal_id=?', (deal_id,)), self.clock())
        if refused: raise ValueError('Offer refused: '+'; '.join(refused))  # after commit: the refusal is recorded
        return {'deal_id':deal_id}
    def _deal_screen(self,c,listing_id,profile,terms=''):
        """Reasons to refuse committing to (accept) or paying (hold) this seller now: the buyer's hard
        dietary rules against the current listing and agreed terms, and the seller re-verified
        against the agent registry."""
        from marketplace.sellers.registry import offer_violations
        row=require(c.one('SELECT * FROM listings WHERE listing_id=?',(listing_id,)))
        reasons=offer_violations(profile,row,terms)
        record=self.sellers.record(row['agent_id'])
        if record is not None:
            check=self.sellers.verify(record,c)
        else:  # any other seller (a business's listing) is verified against the agents registry too
            from types import SimpleNamespace
            from marketplace.sellers.verification import registry_verifier
            check=registry_verifier(c,SimpleNamespace(seller_id=row['agent_id']))
        if not check.verified:
            reasons+=['seller failed verification: '+r for r in check.reasons] or ['seller failed verification']
        return reasons
    def _refuse_offer(self,c,t,rfq,reasons):
        self._message(c,t['thread_id'],'system',('Offer refused: '+'; '.join(reasons)+'. Nothing was agreed or paid.')[:1000])
        c.execute("UPDATE threads SET status='LOST' WHERE thread_id=?",(t['thread_id'],))
        if not c.one("SELECT thread_id FROM threads WHERE rfq_id=? AND status IN ('NEGOTIATING','EXHAUSTED')",(t['rfq_id'],)):
            c.execute("UPDATE rfqs SET status='INCOMPLETE' WHERE rfq_id=?",(t['rfq_id'],))  # the line can be sourced again
        event(c,rfq['need_id'],'offer.refused',{'listing_id':t['listing_id'],'thread_id':t['thread_id'],'reasons':reasons},self.clock())
    def deal(self,deal_id):
        with self.db.tx() as c:
            row=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
            row['settlement_status']=self.settlement.status(c,deal_id)
            _,_,limits,_=self._need(c,row['need_id'],active=False)
            row['human_approval_required']=row['amount']>limits.approval_threshold and not row['approved']
            row['events']=c.all('SELECT kind,payload,created_at FROM events WHERE aggregate_id=? ORDER BY created_at,event_id',(deal_id,))
            for e in row['events']: e['payload']=loads(e['payload'])
            # Test mode unless a settlement event says the funds were real.
            row['test_mode']=not any(e['kind'].startswith('settlement.') and e['payload'].get('test_mode') is False for e in row['events'])
            return row
    def hold(self,deal_id,human_approved=False,party_id=None):
        refused=None
        with self.db.tx() as c:
            d=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
            if self.settlement.status(c,deal_id)=='HELD': return {'status':'HELD'}
            if d['state']=='AGREED':
                # Re-checked before any approval is used or money moves: a seller whose registry status
                # or listing (e.g. no longer eggless) changed since agreement is refused and the
                # deal is cancelled, so the line can be sourced again.
                thread=require(c.one('SELECT current_offer FROM threads WHERE thread_id=?',(d['thread_id'],)))
                _,_,_,profile=self._need(c,d['need_id'],active=False)
                refused=self._deal_screen(c,d['listing_id'],profile,loads(thread['current_offer']).get('terms',''))
                if refused:
                    c.execute("UPDATE deals SET state='TIMEOUT' WHERE deal_id=?",(deal_id,))
                    c.execute('UPDATE listings SET stock=stock+1 WHERE listing_id=?',(d['listing_id'],))
                    event(c,deal_id,'deal.refused',{'listing_id':d['listing_id'],'reasons':refused},self.clock())
                    self._message(c,d['thread_id'],'system',('Payment stopped: '+'; '.join(refused)+'. The deal was cancelled and nothing was paid.')[:1000])
        if refused: raise ValueError('Hold refused: '+'; '.join(refused)+'. Nothing was paid.')
        with self.db.tx() as c:  # cheap refusals before an approval is used (rechecked inside the hold)
            if d['state']!='AGREED': raise ValueError('Deal is not ready for hold')
            _,_,limits,_=self._need(c,d['need_id']); limits.check(self.clock(),d['amount'],d['rail'])
            if self.clock()>=dt(d['delivery_deadline']): raise ValueError('Deal timed out')
        approval=None
        if self.approvals is not None:
            if not party_id: raise ValueError('A party is required to approve this hold')
            # Raises ApprovalRequired/Mismatch/Expired/Consumed; consumed before money moves (fail closed).
            approval=self.approvals.require(party_id=party_id,scope='cake_deal',content_hash=deal_content_hash(d),total_paise=int(d['amount']),now=self.clock())
            self.approvals.consume(approval.approval_id,now=self.clock())
            human_approved=human_approved or approval.approved_by=='human'
        try:
            with self.db.tx() as c:
                d=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
                if self.settlement.status(c,deal_id)=='HELD': return {'status':'HELD'}
                if d['state']!='AGREED': raise ValueError('Deal is not ready for hold')
                _,_,limits,_=self._need(c,d['need_id']); limits.check(self.clock(),d['amount'],d['rail'])
                if self.clock()>=dt(d['delivery_deadline']): raise ValueError('Deal timed out')
                if d['amount']>limits.approval_threshold and not human_approved: raise ValueError('Human approval required before hold')
                result=self.settlement.hold(c,d,self.clock())
                c.execute("UPDATE deals SET state='HELD',approved=? WHERE deal_id=?",(int(human_approved),deal_id))
        except Exception:
            # Nothing was held (the hold transaction rolled back), so the used approval is void:
            # the buyer must approve again before a retry.
            if approval is not None: self.approvals.void(approval.approval_id,now=self.clock(),reason='payment_failed')
            raise
        return result
    def confirm(self,deal_id):
        with self.db.tx() as c:
            d=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
            if d['state']=='RELEASED': return {'status':'RELEASED'}
            if d['state']!='HELD': raise ValueError('Only held, undisputed deals can be confirmed')
            if self.clock()>=dt(d['delivery_deadline']): raise ValueError('Delivery confirmation deadline passed')
            c.execute("UPDATE deals SET state='CONFIRMED' WHERE deal_id=?",(deal_id,))
            event(c,deal_id,'deal.confirmed',{},self.clock())
            result=self.settlement.release(c,d,self.clock())
            c.execute("UPDATE deals SET state='RELEASED' WHERE deal_id=?",(deal_id,))
            from marketplace.user_memory import enqueue_purchase
            enqueue_purchase(c, d, self.clock())
        return result
    def dispute(self,deal_id):
        with self.db.tx() as c:
            d=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
            if d['state']=='DISPUTED': return {'status':'DISPUTED'}
            if d['state']!='HELD' or self.clock()>=dt(d['delivery_deadline']): raise ValueError('Deal cannot be disputed')
            c.execute("UPDATE deals SET state='DISPUTED' WHERE deal_id=?",(deal_id,))
            event(c,deal_id,'deal.disputed',{},self.clock())
        return {'status':'DISPUTED'}
    def resolve(self,deal_id,action):
        with self.db.tx() as c:
            d=require(c.one('SELECT * FROM deals WHERE deal_id=?',(deal_id,)))
            if d['state']!='DISPUTED': raise ValueError('Deal is not disputed')
            if action=='release':
                result=self.settlement.release(c,d,self.clock()); state='RELEASED'
            elif action=='refund':
                result=self.settlement.refund(c,d,self.clock()); state='TIMEOUT'
                c.execute('UPDATE listings SET stock=stock+1 WHERE listing_id=?',(d['listing_id'],))
            else: raise ValueError('Unsupported resolution')
            c.execute('UPDATE deals SET state=? WHERE deal_id=?',(state,deal_id))
            event(c,deal_id,'dispute.resolved',{'action':action},self.clock())
        return result
    def expire(self):
        count=0
        with self.db.tx() as c:
            pending=c.all("SELECT d.*,n.payload need_payload FROM deals d JOIN needs n ON n.need_id=d.need_id WHERE d.state IN ('AGREED','HELD')")
            rows=[d for d in pending if dt(d['delivery_deadline'])<=self.clock() or (d['state']=='AGREED' and dt(loads(d['need_payload'])['limits']['expires_at'])<=self.clock())]
            for d in rows:
                if d['state']=='HELD': self.settlement.refund(c,d,self.clock())
                c.execute("UPDATE deals SET state='TIMEOUT' WHERE deal_id=?",(d['deal_id'],))
                c.execute('UPDATE listings SET stock=stock+1 WHERE listing_id=?',(d['listing_id'],))
                event(c,d['deal_id'],'deal.timeout',{},self.clock()); count+=1
            threads=c.all("SELECT t.thread_id,t.current_offer,n.payload FROM threads t JOIN rfqs r ON r.rfq_id=t.rfq_id JOIN needs n ON n.need_id=r.need_id WHERE t.status IN ('NEGOTIATING','EXHAUSTED')")
            for t in threads:
                if min(dt(loads(t['payload'])['limits']['expires_at']),dt(loads(t['current_offer'])['valid_until']))<=self.clock():
                    c.execute("UPDATE threads SET status='TIMEOUT' WHERE thread_id=?",(t['thread_id'],))
        return {'expired_deals':count}
