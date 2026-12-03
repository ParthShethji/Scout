import {useEffect, useRef, useState} from 'react';
import {ArrowRight, Check, ExternalLink, Layers3, LoaderCircle, Package, Plus, RefreshCw, Search, ShoppingBasket, Trash2} from 'lucide-react';
import './basket.css';
import P2PBuying from './P2PBuying';
import ProviderDelivery from './ProviderDelivery';

type Offer = {snapshot_id:string;provider_id:string;title:string;unit_price_paise:number|null;expires_at:string;warnings:string[]};
type Candidate = {offer:Offer;eligibility:string;checks:Record<string,string>;missing_features:string[]};
type ProductRequest = {text:string;quantity:number;location:string|null;pack_size:string|null;pack_unit:string|null;budget_paise:number|null;sources:{tiers:string[];providers:string[]};[key:string]:unknown};
type Line = {line_id:string;revision:number;request:ProductRequest;archived:boolean;discovery:string;selection:string;handoff:string;candidates:Candidate[];allocations:{snapshot_id:string;quantity:number}[];attempts:{provider_id:string;tier:string;status:string}[];warnings?:string[]};
type Group = {group_id:string;provider_id:string;tier:string;items:{line_id:string}[];ready:boolean;subtotal_paise:number;fee_paise:number|null;known_total_paise:number|null;warnings:string[]};
type Handoff = {handoff_id:string;links:string[];limitation:string|null;execution_status:string};
type Basket = {basket_id:string;revision:number;owner_id:string;budget_paise:number|null;lines:Record<string,Line>;groups:Group[];events:{sequence:number;kind:string}[];handoffs:Record<string,Handoff>;p2p_authorizations?:Record<string,{need_id:string}>};
const money=(value:number|null)=>value===null?'Not confirmed':new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:2}).format(value/100);
const title=(value:string)=>value.replaceAll('_',' ');
const rupeesToPaise=(value:string)=>{
 if(!/^\d+(?:\.\d{1,2})?$/.test(value))throw new Error('Enter an amount with at most two decimal places.');
 const [whole,fraction='']=value.split('.'); const amount=Number(whole)*100+Number(fraction.padEnd(2,'0'));
 if(!Number.isSafeInteger(amount)||amount<=0)throw new Error('Enter a valid positive amount.');return amount;
};

export default function BasketApp(){
 const [buyingLine,setBuyingLine]=useState<string|null>(null);
 const [token,setToken]=useState(''),[draftToken,setDraftToken]=useState(''),[basket,setBasket]=useState<Basket|null>(null);
 const [text,setText]=useState(''),[quantity,setQuantity]=useState('1'),[location,setLocation]=useState('Mumbai'),[source,setSource]=useState('auto');
 const [pack,setPack]=useState(''),[unit,setUnit]=useState('ml'),[budget,setBudget]=useState(''),[basketBudget,setBasketBudget]=useState(''),[natural,setNatural]=useState(false);
 const [busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState(''),[connected,setConnected]=useState(false);
 const [providers,setProviders]=useState<{provider_id:string;state:string;simulation:boolean;can_connect:boolean;delivery?:{label:string;city:string}|null}[]>([]);
 const latestToken=useRef(token);latestToken.current=token;
 async function api(path:string,body?:unknown,credential=token){
  const response=await fetch('/api/basket'+path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer '+credential,'Content-Type':'application/json',...(body===undefined?{}:{'Idempotency-Key':crypto.randomUUID()})},body:body===undefined?undefined:JSON.stringify(body)});
  const data=await response.json();if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'Check the request fields and try again.');return data;
 }
 async function refresh(credential=token){
  const next:Basket=await api('',undefined,credential);
  if(latestToken.current!==credential)return;
  setBasket(previous=>!previous||next.revision>previous.revision||next.revision===previous.revision&&next.events.length>=previous.events.length?next:previous);
  const status=await api('/providers',undefined,credential);if(latestToken.current===credential)setProviders(status);
 }
 useEffect(()=>{
  if(!token)return;let cancelled=false;
  Promise.all([api('',undefined,token),api('/providers',undefined,token)]).then(([b,p])=>{if(!cancelled){setBasket(b);setProviders(p);const cities=[...new Set<string>(p.map((provider:{delivery?:{city?:string}})=>provider.delivery?.city).filter(Boolean))];if(cities.length===1)setLocation(cities[0]);setConnected(true);setError('')}}).catch(e=>{if(!cancelled)setError(e.message)});
  return()=>{cancelled=true};
 },[token]);
 useEffect(()=>{
  if(!token||!connected)return;
  const timer=setInterval(()=>refresh().catch(e=>setError(e.message)),2000);
  return()=>clearInterval(timer);
 },[token,connected]);
 const act=async(fn:()=>Promise<void>)=>{setBusy(true);setError('');setNotice('');try{await fn();await refresh()}catch(e){setError((e as Error).message);await refresh().catch(()=>{})}finally{setBusy(false)}};
 const add=()=>act(async()=>{
  if(!basket)return;
  if(natural){const result=await api('/requests',{revision:basket.revision,text,location:location||null});setNotice(result.interpretation.warnings.join(' '))}
  else{
   const sources=source==='auto'?{}:source==='p2p'?{tiers:['p2p'],providers:['p2p']}:{tiers:['quick_commerce'],providers:[source]};
   await api('/lines',{revision:basket.revision,lines:[{text,quantity:Number(quantity),location:location||null,sources,
    ...(pack?{pack_size:pack,pack_unit:unit}:{}),...(budget?{budget_paise:rupeesToPaise(budget)}:{})}]});
  }setText('');
 });
 const search=(line_ids:string[],mode='search')=>act(async()=>{await api('/discovery',{revision:basket!.revision,line_ids,mode})});
 const select=(line:Line,candidate:Candidate)=>act(async()=>{await api('/lines/'+line.line_id+'/selection',{revision:basket!.revision,allocations:[{snapshot_id:candidate.offer.snapshot_id,quantity:line.request.quantity}]})});
 const archive=(line:Line)=>act(async()=>{await api('/lines/'+line.line_id,{revision:basket!.revision,archive:true})});
 const setLineQuantity=(line:Line,value:number)=>act(async()=>{await api('/lines/'+line.line_id,{revision:basket!.revision,request:{...line.request,quantity:value}})});
 const handoff=(group:Group)=>act(async()=>{const result=await api('/groups/'+group.group_id+'/handoff',{revision:basket!.revision});setNotice(result.limitation?'Selected details saved. This provider has no verified direct handoff link.':'Handoff prepared. Checkout status remains unknown.');});
 const connectProvider=(providerId:string)=>{
  const popup=window.open('about:blank','scout-'+providerId+'-login');
  if(!popup){setError('Allow popups to connect your shopping account, then try again.');return}
  void act(async()=>{try{const result=await api('/providers/'+providerId+'/connect',{revision:basket!.revision});popup.location.href=result.authorization_url;setNotice('Complete provider login in the new tab, then return here to choose your address.')}catch(e){popup.close();throw e}});
 };
 const disconnectProvider=(providerId:string)=>act(async()=>{const result=await api('/providers/'+providerId+'/disconnect',{revision:basket!.revision});setNotice(result.remote_revocation_confirmed?'Shopping account disconnected.':'Disconnected from Scout. Remote revocation could not be confirmed.');});
 const lines=Object.values(basket?.lines||{}).filter(l=>!l.archived),searching=lines.filter(l=>l.discovery==='searching').length;
 const groups=basket?.groups||[],ready=groups.filter(g=>g.ready).length;

 return <div className="basket-app">
  <div className="basket-top"><a className="basket-brand" href="/"><Layers3/>scout<span>.</span></a><span className="basket-top-label">ONE BASKET · INDEPENDENT JOURNEYS</span>{connected&&<button onClick={()=>{setToken('');setBasket(null);setConnected(false);setDraftToken('');setBuyingLine(null)}}>Sign out</button>}</div>
  <div className="basket-content">
   <div className="basket-heading"><div><div className="basket-eyebrow">YOUR PERSONAL SHOPPING SPACE</div><h1>A little of everything.<br/><span>All in one basket.</span></h1><p>Find what you need across platforms. Each item moves at its own pace.</p></div><div className="basket-hero-icon"><ShoppingBasket size={68}/><span>{lines.length}</span></div></div>
   {error&&<div className="basket-error" role="alert">{error}</div>}{notice&&<div className="basket-notice" role="status">{notice}</div>}
   {!connected?<form className="basket-login" onSubmit={e=>{e.preventDefault();setToken(draftToken)}}><h2>Open your basket</h2><p>Use your personal access token to reconnect to your saved items.</p><label>Access token<input type="password" autoComplete="off" value={draftToken} onChange={e=>setDraftToken(e.target.value)} required/></label><button className="basket-primary" type="submit">Connect <ArrowRight size={16}/></button></form>:<>
    <div className="basket-summary"><span><strong>{lines.length}</strong> items</span><span><strong>{ready}</strong> groups ready</span><span className={searching?'basket-pulse':''}><strong>{searching}</strong> searching</span><div>{providers.map(p=><span className="basket-provider" key={p.provider_id}>{title(p.provider_id)} · {p.simulation?'simulated':title(p.state)}{p.can_connect&&<button disabled={busy} onClick={()=>p.state.startsWith('connected')||p.state==='reviewed'?disconnectProvider(p.provider_id):connectProvider(p.provider_id)}>{p.state.startsWith('connected')||p.state==='reviewed'?'Disconnect':'Connect'}</button>}</span>)}</div></div>
    <div className="basket-layout"><section className="basket-items">
     {providers.filter(p=>p.can_connect&&(p.state==='reviewed'||p.state==='connected_unreviewed')).map(p=><ProviderDelivery key={p.provider_id} providerId={p.provider_id} api={api} revision={basket!.revision} selected={p.delivery} onSelected={async city=>{setLocation(city);setNotice('Delivery address saved. New items use '+city+'. Search again to refresh previous selections for this provider.');await refresh()}}/>)}
     {buyingLine&&basket?.lines[buyingLine]&&<P2PBuying key={buyingLine} lineId={buyingLine} product={basket.lines[buyingLine].request.text} revision={basket.revision} prepared={!!basket.p2p_authorizations?.[buyingLine]} api={api} refresh={refresh} onClose={()=>setBuyingLine(null)}/>}
     <form className="basket-add" onSubmit={e=>{e.preventDefault();void add()}}><div className="basket-section-heading"><h2>Add to your basket</h2><label className="basket-checkbox"><input type="checkbox" checked={natural} onChange={e=>setNatural(e.target.checked)}/>Multiple items in one request</label></div>
      <label htmlFor="basket-request">{natural?'What would you like?':'Product'}</label><textarea id="basket-request" value={text} onChange={e=>setText(e.target.value)} placeholder={natural?'Two cartons of milk, bread, and a refurbished iPhone':'e.g. Milk, 500 ml carton'} required/>
      <div className="basket-form-row"><label>Delivery location<input value={location} onChange={e=>setLocation(e.target.value)} placeholder="City or delivery context"/></label>{!natural&&<><label>Packs<input type="number" min="1" max="1000" step="1" value={quantity} onChange={e=>setQuantity(e.target.value)} required/></label><label>Search sources<select value={source} onChange={e=>{setSource(e.target.value);const city=providers.find(p=>p.provider_id===e.target.value)?.delivery?.city;if(city)setLocation(city)}}><option value="auto">Automatic order</option><option value="zepto">Zepto only</option><option value="instamart">Instamart only</option><option value="p2p">P2P only</option></select></label></>}</div>
      {!natural&&<details><summary>Pack size and private budget</summary><div className="basket-form-row"><label>Size per pack<input type="number" min="0.001" step="any" value={pack} onChange={e=>setPack(e.target.value)} placeholder="Optional"/></label><label>Unit<select value={unit} onChange={e=>setUnit(e.target.value)}>{['ml','l','g','kg','unit'].map(u=><option key={u}>{u}</option>)}</select></label><label>Line budget · INR<input inputMode="decimal" value={budget} onChange={e=>setBudget(e.target.value)} placeholder="Optional"/></label></div></details>}
      <div className="basket-add-footer"><small>{natural?'Uncertain interpretation stays visible for review.':'Quick commerce → ecommerce → P2P'}</small><button className="basket-primary" disabled={busy||!text.trim()}><Plus size={16}/>Add item{natural?'s':''}</button></div>
     </form>
     <div className="basket-section-heading"><h2>Your items <small>{lines.length}</small></h2><button disabled={busy||!lines.some(l=>!['matched','searching'].includes(l.discovery))} onClick={()=>search(lines.filter(l=>!['matched','searching'].includes(l.discovery)).map(l=>l.line_id))}><Search size={15}/>Search unresolved</button></div>
     {!lines.length&&<div className="basket-empty"><Package size={38}/><h3>Room for your next find.</h3><p>Add a product above. Your basket stays with you between searches.</p></div>}
     {lines.map(line=><article className="basket-line" key={line.line_id}><div className="basket-line-head"><div className="basket-product-icon"><Package size={22}/></div><div><h3>{line.request.text}</h3><p>{line.request.quantity} pack{line.request.quantity!==1?'s':''}{line.request.pack_size?` · ${line.request.pack_size} ${line.request.pack_unit} each`:''} · {line.request.location||'Location needed'}</p></div><span className={'basket-status '+line.discovery}>{line.discovery==='searching'&&<LoaderCircle size={13} className="spin"/>}{title(line.discovery)}</span></div>
      {line.warnings?.map(w=><p className="basket-warning" key={w}>{w}</p>)}
      <div className="basket-line-actions"><button disabled={busy||line.discovery==='searching'} onClick={()=>search([line.line_id],line.discovery==='matched'?'further':'search')}><Search size={13}/>{line.discovery==='matched'?'Search further':'Search'}</button><button disabled={busy||line.discovery==='searching'} onClick={()=>search([line.line_id],'compare')}>Compare everywhere</button><label>Qty <input aria-label={'Quantity for '+line.request.text} type="number" min="1" max="1000" defaultValue={line.request.quantity} key={line.revision} disabled={busy} onBlur={e=>{const n=Number(e.target.value);if(Number.isInteger(n)&&n>0&&n!==line.request.quantity)void setLineQuantity(line,n)}}/></label>{(basket?.p2p_authorizations?.[line.line_id]||line.allocations.some(a=>line.candidates.some(c=>c.offer.snapshot_id===a.snapshot_id&&c.offer.provider_id==='p2p')))&&<button disabled={busy} onClick={()=>setBuyingLine(line.line_id)}>{basket?.p2p_authorizations?.[line.line_id]?'Continue buying':'Buy selected item'}</button>}<button className="basket-remove" aria-label={'Remove '+line.request.text} disabled={busy} onClick={()=>archive(line)}><Trash2 size={14}/></button></div>
      {!!line.attempts.length&&<div className="basket-coverage">{line.attempts.map((a,i)=><span key={i}>{title(a.provider_id==='none'?a.tier:a.provider_id)}: {title(a.status)}</span>)}</div>}
      <div className="basket-candidates">{line.candidates.map(candidate=>{const selected=line.allocations.some(a=>a.snapshot_id===candidate.offer.snapshot_id);return <div className={'basket-candidate '+(selected?'chosen':'')} key={candidate.offer.snapshot_id}><div><small>{title(candidate.offer.provider_id)} · {candidate.eligibility}</small><h4>{candidate.offer.title}</h4>{candidate.offer.warnings.includes('Sponsored product')&&<small>Sponsored product</small>}<details><summary>Requirements and evidence</summary><ul>{Object.entries(candidate.checks).map(([k,v])=><li key={k}>{title(k)}: {v}</li>)}</ul>{candidate.missing_features.length>0&&<p>Missing preferences: {candidate.missing_features.join(', ')}</p>}{candidate.offer.warnings.map(w=><p key={w}>{w}</p>)}</details></div><div className="basket-candidate-price"><strong>{money(candidate.offer.unit_price_paise)}</strong><small>per pack · fees checked separately</small><button disabled={busy||selected||Date.parse(candidate.offer.expires_at)<=Date.now()} onClick={()=>select(line,candidate)}>{selected?<><Check size={14}/>Selected{line.selection==='stale'?' · stale':''}</>:'Select'}</button></div></div>})}</div>
     </article>)}
    </section><section className="basket-groups"><div className="basket-section-heading"><h2>Platform groups</h2><Layers3 size={18}/></div><p>Selected items travel together where they can. One group never waits for another.</p>
     {!groups.length&&<div className="basket-group-empty">Select an offer to prepare a platform handoff.</div>}
     {groups.map(group=><div className="basket-group" key={group.group_id}><div className="basket-section-heading"><h3>{title(group.provider_id)}</h3><span className={'basket-status '+(group.ready?'matched':'provisional')}>{group.ready?'Ready':'Needs review'}</span></div><ul>{group.items.map((item,i)=><li key={i}>{basket!.lines[item.line_id].request.text}</li>)}</ul><div className="basket-total-row"><span>Items</span><b>{money(group.subtotal_paise)}</b></div><div className="basket-total-row"><span>Group fees</span><b>{money(group.fee_paise)}</b></div><div className="basket-total-row total"><span>Known total</span><b>{money(group.known_total_paise)}</b></div>{group.warnings.map(w=><p className="basket-warning" key={w}>{w}</p>)}<button className="basket-primary" disabled={busy} onClick={()=>handoff(group)}><RefreshCw size={14}/>Recheck & prepare handoff</button><small>Prices and availability are checked again. This does not place an order.</small></div>)}
     <form className="basket-budget" onSubmit={e=>{e.preventDefault();void act(async()=>{await api('/budget',{revision:basket!.revision,budget_paise:basketBudget?rupeesToPaise(basketBudget):null})})}}><label>Private basket budget · INR<input inputMode="decimal" placeholder={basket?.budget_paise?String(basket.budget_paise/100):'Optional'} value={basketBudget} onChange={e=>setBasketBudget(e.target.value)}/></label><button disabled={busy}>Save budget</button><small>Estimates do not reserve funds.</small></form>
     {Object.values(basket?.handoffs||{}).map(h=><div className="basket-handoff" key={h.handoff_id}><Check size={17}/><strong>Handoff saved</strong><p>{h.limitation?'Selected details saved; a direct link is not available.':'Your selected group is ready to continue.'} Order status is unknown.</p>{h.links.filter(link=>/^https:\/\//.test(link)).map(link=><a key={link} href={link} target="_blank" rel="noreferrer">Continue on platform <ExternalLink size={13}/></a>)}</div>)}
    </section></div>
   </>}
   <div className="basket-footer"><span><Layers3 size={14}/>Scout · Discovery & handoffs</span><span>Selections stay yours. Purchases require a separate action.</span></div>
  </div>
 </div>;
}
