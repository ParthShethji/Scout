from __future__ import annotations
import json
import math
from collections import Counter
from datetime import datetime,timezone,timedelta
from pathlib import Path
from marketplace.db import Database, isolated_database
from marketplace.models import NeedInput,ProfileInput,Offer
from marketplace.seed import seed
from marketplace.service import Marketplace
from marketplace.rfq import compare_quotes
ROOT=Path(__file__).resolve().parent.parent

def evaluate():
    scenarios=json.loads((ROOT/'fixtures/scenarios.json').read_text())
    labels=json.loads((ROOT/'fixtures/labels.json').read_text())
    rows=[]
    with isolated_database() as db:
        seed(db); app=Marketplace(db)
        for scenario in scenarios:
            buyer=app.profile(ProfileInput(preferences=scenario['preferred']))['buyer_id']
            data=NeedInput(buyer_id=buyer,text=scenario['text'],category_path=scenario['category'],attributes=scenario['preferred'],city=scenario['city'],local_only=scenario.get('local_only',False),search_target=scenario['target'],limits={'max_amount':scenario['cap'],'allowed_rails':['razorpay'],'expires_at':datetime.now(timezone.utc)+timedelta(hours=1)})
            need=app.create_need(data); result=app.discovery(need['need_id']); top=result['shortlist'][:5]
            label=labels[scenario['id']]; grades={lid:int(grade) for grade,ids in label['ranking_tiers'].items() for lid in ids}
            # Precision uses returned count for sparse results; coverage is reported separately.
            relevance=[grades[r['listing_id']] for r in top]
            precision=sum(g>=2 for g in relevance)/len(top) if top else None
            dcg=sum((2**g-1)/math.log2(i+2) for i,g in enumerate(relevance))
            # Measure ordering quality inside the actual eligible affordable pool.
            pool=[r for r in result['rfq_candidates'] if r['price']<=scenario['cap']]
            ideal=sorted([grades[r['listing_id']] for r in pool],reverse=True)[:len(top)]
            idcg=sum((2**g-1)/math.log2(i+2) for i,g in enumerate(ideal))
            bad=[r['listing_id'] for r in result['rfq_candidates'] if r['listing_id'] not in label['eligible_ids']]
            rows.append({'scenario':scenario['id'],'precision_at_5':precision,'ndcg_at_5':round(dcg/idcg,4) if idcg else None,'returned':len(top),'coverage_at_5':len(top)/5,'negative_violations':bad,'shortlist':[r['listing_id'] for r in top],'relaxations':result['relaxations']})
    precision=[r['precision_at_5'] for r in rows if r['precision_at_5'] is not None]
    offer=Offer(price=10000,rail='razorpay',valid_until=datetime.now(timezone.utc)+timedelta(hours=1))
    contenders=[({'listing_id':f's{i}'},offer) for i in range(5)]
    wins=Counter(compare_quotes(contenders,trial)[0][0]['listing_id'] for trial in range(1000))
    invariant=all(compare_quotes(contenders,n)==compare_quotes(list(reversed(contenders)),n) for n in range(1000))
    return {'scenarios':rows,'mean_precision_at_5':sum(precision)/len(precision),'empty_scenarios':sum(r['returned']==0 for r in rows),'tie_trials':1000,'tie_wins':dict(wins),'arrival_order_invariant':invariant,'embedding':'deterministic token-vector mock; not pretrained semantic embeddings','labels':'Independent catalog eligibility and graded relevance rules, frozen before tuning'}

def demo(db=None):
    """Real domain operations with a virtual clock, no waiting and no real funds."""
    now=[datetime.now(timezone.utc)]
    db=db or Database(); db.initialize(); seed(db); app=Marketplace(db,clock=lambda:now[0])
    outcomes=[]
    for path in ('release','refund'):
        n=app.create_need(NeedInput(text='Samsung phone',limits={'max_amount':3000000,'allowed_rails':['razorpay'],'expires_at':now[0]+timedelta(hours=1)}))['need_id']
        r=app.start_rfq(n,10); app.mock_quotes(r['rfq_id'])
        assert app.rfq(r['rfq_id'])['quotes']==[]
        now[0]+=timedelta(seconds=11); app.unseal(r['rfq_id'])
        threads=app.threads(r['rfq_id']); assert threads
        app.negotiate(threads[0]['thread_id']); deal_id=app.accept(threads[0]['thread_id'])['deal_id']
        app.hold(deal_id); app.hold(deal_id)
        if path=='release': app.confirm(deal_id); app.confirm(deal_id)
        else: now[0]+=timedelta(days=3); app.expire(); app.expire()
        d=app.deal(deal_id)
        expected='RELEASED' if path=='release' else 'REFUNDED'
        assert d['settlement_status']==expected
        outcomes.append({'path':path,'deal_id':deal_id,'amount':d['amount'],'settlement_status':d['settlement_status'],'test_mode':True})
    return outcomes
