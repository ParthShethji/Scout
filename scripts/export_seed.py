"""Export deterministic seed SQL client-side; never reads server-side files."""
from pathlib import Path
from psycopg.sql import Literal
from marketplace.seed import generate
from marketplace.models import ProfileInput
from marketplace.db import dumps

root=Path(__file__).resolve().parent.parent
out=root/'.data'/'seed-sql';out.mkdir(parents=True,exist_ok=True)
agents,listings=generate()
def values(row):
    return '('+','.join(Literal(dumps(v) if isinstance(v,(dict,list)) else v).as_string() for v in row)+')'
prefix='SET search_path TO marketplace, public, extensions;\n'
base=prefix+'INSERT INTO categories VALUES '+','.join(values([x]) for x in sorted(set(l['category'] for l in listings)))+' ON CONFLICT DO NOTHING;\n'
base+='INSERT INTO agents VALUES '+','.join(values(a.values()) for a in agents)+' ON CONFLICT DO NOTHING;\n'
base+='INSERT INTO buyer_agents VALUES '+values(['buyer-demo','Demo buyer',ProfileInput().model_dump()])+' ON CONFLICT DO NOTHING;\n'
(out/'00.sql').write_text(base)
for i in range(0,len(listings),50):
    (out/f'{i//50+1:02}.sql').write_text(prefix+'INSERT INTO listings VALUES '+','.join(values(r.values()) for r in listings[i:i+50])+' ON CONFLICT DO NOTHING;\n')
print('Exported 7 seed batches')
