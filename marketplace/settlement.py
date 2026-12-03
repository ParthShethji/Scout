from __future__ import annotations
from typing import Protocol
from marketplace.db import dumps, loads, event

class Settlement(Protocol):
    def hold(self, c, deal, now): ...
    def release(self, c, deal, now): ...
    def refund(self, c, deal, now): ...
    def status(self, c, deal_id): ...

class MockLedger:
    """Persistent test funds; operations share the deal transaction."""
    def status(self,c,deal_id):
        rows=c.all('SELECT operation FROM settlement_operations WHERE deal_id=?',(deal_id,))
        done={r['operation'] for r in rows}
        return 'REFUNDED' if 'refund' in done else 'RELEASED' if 'release' in done else 'HELD' if 'hold' in done else 'NONE'
    def _apply(self,c,deal,operation,now):
        existing=c.one('SELECT * FROM settlement_operations WHERE deal_id=? AND operation=?',(deal['deal_id'],operation))
        if existing:
            if existing['amount']!=deal['amount']: raise ValueError('Idempotency conflict')
            return loads(existing['result'])
        state=self.status(c,deal['deal_id'])
        if (operation=='hold' and state!='NONE') or (operation!='hold' and state!='HELD'):
            raise ValueError('Conflicting settlement operation')
        result={'deal_id':deal['deal_id'],'status':{'hold':'HELD','release':'RELEASED','refund':'REFUNDED'}[operation],'amount':deal['amount'],'currency':deal['currency'],'rail':deal['rail'],'adapter':'MockLedger','test_mode':True}
        c.execute('INSERT INTO settlement_operations VALUES (?,?,?,?,?)',(deal['deal_id'],operation,deal['amount'],dumps(result),now.isoformat()))
        event(c,deal['deal_id'],'settlement.'+operation,result,now)
        return result
    def hold(self,c,deal,now): return self._apply(c,deal,'hold',now)
    def release(self,c,deal,now): return self._apply(c,deal,'release',now)
    def refund(self,c,deal,now): return self._apply(c,deal,'refund',now)
