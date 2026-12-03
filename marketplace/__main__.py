import argparse
import json
from pathlib import Path
from marketplace.db import Database
from marketplace.seed import seed
from marketplace.evaluation import evaluate,demo

parser=argparse.ArgumentParser(description='Agent Negotiation Marketplace backend')
parser.add_argument('command',choices=['init','seed','seed-cakes','evaluate','demo','check-db'])
parser.add_argument('--output',help='Optional JSON report path')
args=parser.parse_args()
if args.command=='evaluate': result=evaluate()
else:
    db=Database()
    if args.command=='init': db.initialize(); result={'initialized':True,'database':'postgresql'}
    elif args.command=='seed': db.initialize(); result=seed(db)
    elif args.command=='seed-cakes':
        from marketplace.sellers.seed import seed_cake_shops
        db.initialize(); result=seed_cake_shops(db)
    elif args.command=='demo': result=demo(db)
    else:
        with db.tx() as c:
            result={'connected':True,'database':'postgresql','sellers':c.one('SELECT count(*) n FROM agents')['n'],'listings':c.one('SELECT count(*) n FROM listings')['n']}
            result['extensions']=c.all("SELECT extname,extversion FROM pg_extension WHERE extname IN ('vector','ltree')")
text=json.dumps(result,indent=2)
if args.output:
    Path(args.output).parent.mkdir(parents=True,exist_ok=True);Path(args.output).write_text(text+'\n')
print(text)
