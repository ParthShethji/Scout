"""Instamart contracts use fake HTTP only; no live customer data or orders."""
import asyncio
import json
from urllib.parse import urlparse, parse_qs
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from commerce.discovery.contracts import LineRequest, now
from commerce.discovery.providers import ProviderError, demo_providers
from marketplace.basket_repository import MemoryBasketRepository
from marketplace.basket_api import create_app, RedactOAuthQuery
from marketplace.instamart_connection import InstamartConnections
from marketplace.instamart_provider import InstamartProvider, REVIEWED
from marketplace.zepto_connection import ZeptoConnections


def setup():
    repo = MemoryBasketRepository()
    def oauth(request):
        if request.url.path.endswith('/register'):
            return httpx.Response(201,json={'client_id':'fixture','token_endpoint_auth_method':'none'})
        if request.url.path.endswith('/token'):
            return httpx.Response(200,json={'access_token':'secret','refresh_token':'refresh','token_type':'Bearer','expires_in':3600})
        raise AssertionError('Unexpected OAuth request')
    conn = InstamartConnections(repo,Fernet.generate_key(),'http://localhost:8000/oauth/callback',transport=httpx.MockTransport(oauth))
    calls=[]
    product={'displayName':'Milk','brand':'Example','isPromoted':True,'variations':[
        {'spinId':'spin','skuId':'sku','displayName':'Milk','brandName':'Example','quantityDescription':'500 ml',
         'price':{'offerPrice':27.5},'isInStockAndAvailable':True,'maxQuantity':5},
        {'spinId':'bundle','skuId':'bundle-sku','displayName':'Milk','quantityDescription':'500 ml x 2',
         'price':{'offerPrice':54},'isInStockAndAvailable':True,'maxQuantity':2}]}
    def mcp(request):
        assert str(request.url)=='https://mcp.swiggy.com/im'
        data=json.loads(request.content)
        if data['method']=='initialize': result={'protocolVersion':'2025-06-18'}
        elif data['method']=='notifications/initialized':return httpx.Response(202)
        elif data['method']=='tools/list':result={'tools':REVIEWED}
        else:
            params=data['params'];calls.append(params)
            if params['name']=='get_addresses':
                result={'structuredContent':{'addresses':[{'id':'home','addressTag':'Home','addressLine':'Test road, Bengaluru, Karnataka, India'}], 'pagination':{'hasMore':False}}}
            elif params['name']=='search_products':
                assert params['arguments']['addressId']=='home'
                result={'structuredContent':{'products':[product,product]}}
            else: raise AssertionError('Unreviewed tool called')
        return httpx.Response(200,json={'jsonrpc':'2.0','id':data['id'],'result':result})
    provider=InstamartProvider(conn,transport=httpx.MockTransport(mcp))
    return repo,conn,provider,calls,product


async def login(conn,owner='alice'):
    data=await conn.connect(owner,'browser')
    state=parse_qs(urlparse(data['authorization_url']).query)['state'][0]
    await conn.callback(state,'code','browser',conn.auth_url)


def test_oauth_providers_and_owners_are_isolated():
    repo,conn,provider,calls,_=setup()
    zepto=ZeptoConnections(repo,Fernet.generate_key(),'http://localhost/callback',transport=conn.transport)
    async def execute():
        data=await conn.connect('alice','browser')
        q=parse_qs(urlparse(data['authorization_url']).query)
        assert q['resource']==['https://mcp.swiggy.com/'] and q['scope']==['mcp:tools']
        assert zepto.status('alice')['state']=='disconnected'
        with pytest.raises(ProviderError,match='invalid_oauth_state'):
            await zepto.callback(q['state'][0],'code','browser',zepto.auth_url)
        await conn.callback(q['state'][0],'code','browser',conn.auth_url)
        assert conn.status('bob')['state']=='disconnected'
        assert (await conn.credentials('alice'))[1]=='secret'
        result=await conn.disconnect('alice')
        assert result['remote_revocation_confirmed'] is False
        with pytest.raises(ProviderError):await provider.addresses('alice')
    asyncio.run(execute())


def test_basket_instamart_address_search_groups_refresh_and_disconnect():
    repo,conn,provider,calls,_=setup();asyncio.run(login(conn))
    app=create_app(repository=repo,providers=[provider,*demo_providers()],instamart_connections=conn,auth=lambda:'alice',run_worker=False)
    with TestClient(app) as c:
        def post(path,**body):
            response=c.post('/api/basket'+path,json={'revision':c.get('/api/basket').json()['revision'],**body},headers={'Idempotency-Key':str(len(repo.read('alice')['commands']))})
            assert response.is_success,response.text
            return response.json()
        addresses=c.get('/api/basket/providers/instamart/addresses')
        assert addresses.headers['cache-control']=='no-store'
        assert addresses.json()[0]['city']=='Bengaluru'
        post('/providers/instamart/address',address_id='home')
        ids=post('/lines',lines=[{'text':'milk','location':'Bengaluru','quantity':2,'pack_size':'500','pack_unit':'ml','sources':{'providers':['instamart']}}])['line_ids']
        post('/discovery',line_ids=ids)
        asyncio.run(app.state.basket_service.run_pending('alice'))
        b=c.get('/api/basket').json();line=b['lines'][ids[0]]
        assert line['discovery']=='matched'
        assert len(line['candidates'])==1
        offer=line['candidates'][0]['offer']
        assert offer['unit_price_paise']==2750 and offer['variant_id']=='sku'
        assert 'Sponsored product' in offer['warnings']
        assert offer['group_fee_paise'] is None and offer['delivery_by'] is None
        post('/lines/'+ids[0]+'/selection',allocations=[{'snapshot_id':offer['snapshot_id'],'quantity':2}])
        group=c.get('/api/basket').json()['groups'][0]
        assert group['provider_id']=='instamart'
        result=post('/groups/'+group['group_id']+'/handoff')
        assert result['links']==[]
        post('/providers/instamart/disconnect')
        assert c.get('/api/basket').json()['lines'][ids[0]]['selection']=='stale'
        assert c.get('/api/basket/providers/instamart/addresses').status_code==409
    assert {x['name'] for x in calls}=={'get_addresses','search_products'}


def test_required_address_location_and_private_budget():
    repo,conn,provider,calls,_=setup();asyncio.run(login(conn))
    async def execute():
        request=LineRequest(text='milk',location='Bengaluru',budget_paise=9876543)
        with pytest.raises(ProviderError,match='address_required'):await provider.search('alice',request.public())
        with pytest.raises(ProviderError,match='authentication_required'):await provider.addresses('bob')
        repo.mutate('alice',lambda b:b['provider_connections']['instamart'].update(delivery={'address_id':'home','city':'Bengaluru','version':'v1'}))
        with pytest.raises(ProviderError,match='location_mismatch'):await provider.search('alice',LineRequest(text='milk',location='Mumbai').public())
        offers=await provider.search('alice',request.public())
        assert len(offers)==2 and offers[1].pack_size==1000
        assert '9876543' not in json.dumps(calls)
        repo.mutate('alice',lambda b:b['provider_connections']['instamart']['delivery'].update(version='v2'))
        with pytest.raises(ProviderError,match='context_changed'):await provider.refresh('alice',request.public(),offers[0])
    asyncio.run(execute())


def test_unknown_and_out_of_stock_evidence():
    repo,conn,provider,calls,product=setup();v=product['variations'][0];request=LineRequest(text='milk',location='Bengaluru').public()
    v.pop('maxQuantity');v.pop('isInStockAndAvailable')
    o=provider.normalize(product,v,request,'context')
    assert o.available_quantity is None and o.serviceable is None
    v['isInStockAndAvailable']=False;v['maxQuantity']=10
    assert provider.normalize(product,v,request,'context').available_quantity==0
    v['price']['offerPrice']=27.501
    with pytest.raises(ProviderError,match='invalid_price'):provider.normalize(product,v,request,'context')


def test_unreviewed_tools_blocked_and_schema_drift():
    _,_,provider,_,_=setup()
    class Session:
        async def tools(self):return []
        async def rpc(self,*args):raise AssertionError('No RPC allowed')
    async def execute():
        with pytest.raises(ProviderError,match='schema_incompatible'):await provider.checked(Session())
        with pytest.raises(ProviderError,match='unsupported_capability'):await provider.call(Session(),'checkout',{})
    asyncio.run(execute())


def test_parallel_provider_callbacks_and_instamart_log_redaction():
    import logging
    repo,conn,provider,_,_=setup()
    zepto=ZeptoConnections(repo,Fernet.generate_key(),'http://localhost:8000/oauth/callback',transport=conn.transport)
    app=create_app(repository=repo,providers=[provider],connections=zepto,instamart_connections=conn,auth=lambda:'alice',run_worker=False)
    with TestClient(app) as c:
        states=[]
        for pid in ['zepto','instamart']:
            rev=c.get('/api/basket').json()['revision']
            result=c.post('/api/basket/providers/'+pid+'/connect',json={'revision':rev},headers={'Idempotency-Key':pid}).json()
            states.append(parse_qs(urlparse(result['authorization_url']).query)['state'][0])
        # Both browser cookies and outstanding OAuth states coexist.
        assert 'relay_oauth_session' in c.cookies and 'relay_oauth_session_instamart' in c.cookies
        for state in reversed(states):
            result=c.get('/oauth/callback',params={'state':state,'code':'code'})
            assert result.status_code==200
        assert zepto.status('alice')['state']==conn.status('alice')['state']=='connected_unreviewed'
        assert c.get('/oauth/callback',params={'state':states[0],'code':'code'}).status_code==409
    record=logging.LogRecord('uvicorn.access',logging.INFO,'',0,'%s %s %s %s %s',
        ('127.0.0.1','GET','/api/basket/providers/instamart/callback?code=PRIVATE','1.1',200),None)
    RedactOAuthQuery().filter(record)
    assert 'PRIVATE' not in record.getMessage()


def test_automatic_quick_commerce_includes_both_providers():
    from commerce.discovery.coordinator import Coordinator
    repo,conn,provider,calls,_=setup();asyncio.run(login(conn))
    repo.mutate('alice',lambda b:b['provider_connections']['instamart'].update(delivery={'address_id':'home','city':'Bengaluru','version':'v1'}))
    result=asyncio.run(Coordinator([provider,*demo_providers()]).discover('alice',LineRequest(text='milk',location='Bengaluru')))
    assert result.status=='matched'
    assert {c.offer.provider_id for c in result.candidates}=={'instamart','demo-groceries'}
