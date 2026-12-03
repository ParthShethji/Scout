from __future__ import annotations
from collections import Counter
from statistics import median
from typing import Protocol
from marketplace.db import loads
from marketplace.models import PublicListing
from marketplace.providers import MockEmbeddingProvider

class Ranker(Protocol):
    def rank(self, candidates, parsed, profile): ...

class WeightedRanker:
    def __init__(self, embedding=None):
        self.embedding = embedding or MockEmbeddingProvider()
    def rank(self, candidates, parsed, profile):
        if not candidates: return []
        query = self.embedding.embed((parsed['category_path'] or '')+' '+' '.join(parsed['attributes'].values()))
        prices = sorted(row['price'] for row in candidates)
        midpoint = median(prices)
        weights = profile['weights']
        preferences = {**profile['preferences'], **parsed['attributes']}
        ranked = []
        for row in candidates:
            attrs = loads(row['attributes'])
            emb = loads(row['embedding'])
            percentile = sum(p > row['price'] for p in prices) / max(1,len(prices)-1)
            suspicious = row['price'] < midpoint*.35
            price_fit = percentile * (.1 if suspicious else 1)
            completed = row['completed_deals']
            reputation = ((row['avg_rating']/5)*completed + .75*10)/(completed+10)
            reputation *= 1 - row['disputed_deals'] / max(10,completed+10)
            features = {'semantic':max(0,min(1,sum(a*b for a,b in zip(query,emb)))), 'price_fit':price_fit,
                'reputation':max(0,reputation), 'preference_match':sum(attrs.get(k)==v for k,v in preferences.items())/len(preferences) if preferences else .5,
                'responsiveness':60/(60+row['avg_response_secs'])}
            contributions = {k: round(v*weights[k],6) for k,v in features.items()}
            ranked.append(PublicListing(listing_id=row['listing_id'],agent_id=row['agent_id'],owner_id=row['owner_id'],title=row['title'],category=str(row['category']),attributes=attrs,city=row['city'],price=row['price'],stock=row['stock'],accepted_rails=loads(row['accepted_rails']),is_new=completed==0,score=round(sum(contributions.values()),6), features={k:round(v,6) for k,v in features.items()},contributions=contributions,affordability='asking_price').model_dump())
        return sorted(ranked,key=lambda r:(-r['score'],r['listing_id']))

def diverse(rows, k=8):
    selected, counts = [], Counter()
    for row in rows:
        if counts[row['owner_id']]<2:
            selected.append(row); counts[row['owner_id']]+=1
        if len(selected)==k: break
    if selected and not any(r['is_new'] for r in selected):
        for row in rows:
            remaining = selected[:-1]
            if row['is_new'] and sum(r['owner_id']==row['owner_id'] for r in remaining)<2:
                selected=remaining+[row]; break
    return selected

def discover(c, need, parsed, profile, ranker=None):
    limits=need['limits']; cap=limits['max_amount']; target=need.get('search_target') or cap
    category=parsed['category_path']; parent=category.rsplit('.',1)[0] if category else None
    stages=[(category,True,target,'none'),(category,False,target,'location'),(parent,False,target,'parent_category'),(parent,False,min(cap,target*110//100),'budget_10_percent')]
    graph_policy = parsed.get('user_graph')
    if graph_policy:
        stages = [(category, True, target, 'none'), (category, False, target, 'location'),
                  (category, False, min(cap, target*110//100), 'budget_10_percent')]
    candidates=[]; applied=[]
    for path, local, budget, label in stages:
        if label != 'none': applied.append(label)
        sql='SELECT l.*, a.owner_id,a.status,a.completed_deals,a.disputed_deals,a.avg_rating,a.avg_response_secs FROM listings l JOIN agents a ON a.agent_id=l.agent_id WHERE a.status=\'active\' AND l.stock>0 AND l.min_acceptable_price<=?'
        params=[budget]
        if path:
            sql += ' AND l.category = ?::ltree' if graph_policy else ' AND l.category <@ ?::ltree'
            params.append(path)
        sql+=' AND l.ships_to @> ?::jsonb AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(l.accepted_rails) r WHERE r.value IN ('+','.join('?' for _ in limits['allowed_rails'])+'))'
        import json
        params += [json.dumps([need['city']]),*limits['allowed_rails']]
        if local or need.get('local_only'):
            sql+=' AND l.city=?'; params.append(need['city'])
        for key,value in need.get('hard_attributes',{}).items():
            sql+=' AND lower(l.attributes ->> ?) = lower(?)'; params += [key,value]
        if graph_policy:
            sql += ' AND l.price>=?'; params.append(graph_policy['minimum_amount'])
            if graph_policy.get('maximum_amount') is not None:
                sql += ' AND l.price<=?'; params.append(graph_policy['maximum_amount'])
            for brand in graph_policy['excluded_brands']:
                sql += " AND lower(COALESCE(l.attributes->>'brand',''))<>lower(?)"
                params.append(brand)
        candidates=c.all(sql,params)
        if graph_policy and graph_policy.get('product_family'):
            import re
            pattern = r'\b' + re.escape(graph_policy['product_family']) + r'(?:\b|\d)'
            candidates = [r for r in candidates if re.search(pattern, loads(r['attributes']).get('model', ''), re.I)]
        if len(candidates)>=5: break
    ranked=(ranker or WeightedRanker()).rank(candidates,parsed,profile)
    for row in ranked:
        if row['price']>cap: row['affordability']='quote_required'
    return {'shortlist':diverse([r for r in ranked if r['price']<=cap]), 'rfq_candidates':ranked if graph_policy else ranked[:30], 'relaxations':applied, 'eligible_count':len(ranked), 'embedding_mode':'deterministic token-vector mock'}
