"""Reference labels from catalog facts, not ranker output. Run only when seed/spec changes."""
import json
from pathlib import Path
from marketplace.seed import generate
root=Path(__file__).resolve().parent.parent
scenarios=json.loads((root/'fixtures/scenarios.json').read_text())
agents,listings=generate(); agents={a['agent_id']:a for a in agents}
labels={}
for scenario in scenarios:
    tiers={'3':[],'2':[],'1':[],'0':[]}; exclusions={}
    for l in listings:
        a=agents[l['agent_id']]; reasons=[]
        if l['category']!=scenario['category']: reasons.append('category')
        if a['status']!='active': reasons.append('status')
        if l['stock']<=0: reasons.append('stock')
        if 'razorpay' not in l['accepted_rails']: reasons.append('rail')
        if scenario['city'] not in l['ships_to']: reasons.append('delivery')
        if scenario.get('local_only') and l['city']!=scenario['city']: reasons.append('local_only')
        if l['min_acceptable_price']>scenario['cap']: reasons.append('hard_cap')
        if reasons: grade=0; exclusions[l['listing_id']]=reasons
        elif l['listing_id']=='l049': grade=1
        elif all(l['attributes'].get(k)==v for k,v in scenario['preferred'].items()): grade=3
        else: grade=2
        tiers[str(grade)].append(l['listing_id'])
    labels[scenario['id']]={'eligible_ids':tiers['3']+tiers['2']+tiers['1'],'ranking_tiers':tiers,'exclusions':exclusions}
(root/'fixtures/labels.json').write_text(json.dumps(labels,indent=2)+'\n')
print('Frozen independent eligibility and graded relevance labels for',len(labels),'scenarios')
