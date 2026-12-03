import {useEffect, useState} from 'react';

type Offer={price:number;rail:string;terms:string;delivery_days:number};
type Journey={selection:null|{title:string;agent_id:string;attributes:Record<string,string>};revision:number;test_mode:boolean;authorization:{max_amount:number;expires_at:string};rfq:null|{status:string;deadline:string;received:number;quotes:{listing_id:string;offer:Offer}[]};threads:{thread_id:string;status:string;turns:number;current_offer:Offer;messages:{role:string;text:string}[]}[];deal:null|{state:string;amount:number;human_approval_required:boolean;delivery_deadline:string}};
const money=(n:number)=>new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR'}).format(n/100);
export default function P2PBuying({lineId,product,revision,prepared,api,refresh,onClose}:{lineId:string;product:string;revision:number;prepared:boolean;api:(path:string,body?:unknown)=>Promise<any>;refresh:()=>Promise<void>;onClose:()=>void}){
 const [journey,setJourney]=useState<Journey|null>(null),[cap,setCap]=useState(''),[rail,setRail]=useState('razorpay'),[minutes,setMinutes]=useState('60');
 const [busy,setBusy]=useState(false),[error,setError]=useState('');
 const path='/lines/'+lineId;
 async function load(){setJourney(await api(path+'/buying'));}
 useEffect(()=>{if(prepared)void load().catch(e=>setError(e.message));},[lineId,prepared]);
 useEffect(()=>{if(!journey)return;const timer=setInterval(()=>{void load().catch(e=>setError(e.message));},2000);return()=>clearInterval(timer)},[lineId,!!journey]);
 async function act(fn:()=>Promise<void>){setBusy(true);setError('');try{await fn();await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
 async function authorize(){await act(async()=>{
  if(!/^\d+(\.\d{1,2})?$/.test(cap))throw new Error('Enter a positive amount with up to two decimal places.');
  const [whole,fraction='']=cap.split('.');const max=Number(whole)*100+Number(fraction.padEnd(2,'0'));
  if(!Number.isSafeInteger(max)||max<=0)throw new Error('Enter a valid maximum amount.');
  await api(path+'/p2p-need',{revision,limits:{max_amount:max,allowed_rails:[rail],expires_at:new Date(Date.now()+Number(minutes)*60000).toISOString()}});await load();
 });}
 async function action(action:string,thread_id?:string){await act(async()=>{setJourney(await api(path+'/buying',{revision,action,thread_id}))});}
 return <section className="basket-line" aria-label={'Buying '+product}>
  <div className="basket-section-heading"><h2>Buy from a P2P seller</h2><button onClick={onClose}>Close</button></div>
  <h3>{journey?.selection?.title||product}</h3>{journey?.selection&&<p>Seller: {journey.selection.agent_id} · {Object.entries(journey.selection.attributes).map(([k,v])=>`${k}: ${v}`).join(' · ')}</p>}<p className="basket-warning">Prototype: negotiation and payments are simulated. These actions update the marketplace records.</p>
  {error&&<p role="alert" className="basket-error">{error}</p>}
  {!journey?<form onSubmit={e=>{e.preventDefault();void authorize()}}><p>Authorize this selected item before requesting a quote. Your spending limit stays private.</p><div className="basket-form-row"><label>Maximum spend · INR<input required inputMode="decimal" value={cap} onChange={e=>setCap(e.target.value)}/></label><label>Payment method<select value={rail} onChange={e=>setRail(e.target.value)}><option value="razorpay">Razorpay (test)</option><option value="crypto">Crypto (test)</option></select></label><label>Permission duration<select value={minutes} onChange={e=>setMinutes(e.target.value)}><option value="15">15 minutes</option><option value="60">1 hour</option><option value="1440">24 hours</option></select></label></div><button className="basket-primary" disabled={busy||prepared}>Authorize selected item</button></form>:<>
   <p>Private maximum: {money(journey.authorization.max_amount)} · expires {new Date(journey.authorization.expires_at).toLocaleString()}</p>
   {!journey.rfq?<button className="basket-primary" disabled={busy} onClick={()=>action('request_quotes')}>Request seller quote</button>:<div><h3>Seller quotes · {journey.rfq.status.toLowerCase()}</h3><p>{journey.rfq.received} received. Quotes stay sealed until {new Date(journey.rfq.deadline).toLocaleTimeString()}.</p>{journey.rfq.status==='SEALED'&&<button disabled={busy||Date.parse(journey.rfq.deadline)>Date.now()} onClick={()=>action('open_quotes')}>Open quotes</button>}{journey.rfq.status==='INCOMPLETE'&&<p>No eligible seller quote was available. No deal has been accepted.</p>}</div>}
   {journey.threads.map(t=><div className="basket-group" key={t.thread_id}><h3>Seller offer: {money(t.current_offer.price)}</h3><p>{t.current_offer.terms} · {t.current_offer.delivery_days} days · {t.current_offer.rail}</p><p>Status: {t.status.toLowerCase()} · {t.turns}/6 negotiation turns</p>{t.messages.map((m,i)=><p key={i}><strong>{m.role}:</strong> {m.text}</p>)}{!journey.deal&&<div className="basket-line-actions"><button disabled={busy||t.status!=='NEGOTIATING'} onClick={()=>action('negotiate',t.thread_id)}>Negotiate</button><button disabled={busy||!['NEGOTIATING','EXHAUSTED'].includes(t.status)} onClick={()=>action('accept',t.thread_id)}>Accept deal for {money(t.current_offer.price)}</button></div>}</div>)}
   {journey.deal&&<div className="basket-group"><h3>Deal: {money(journey.deal.amount)} · {journey.deal.state.toLowerCase()}</h3><p>Delivery confirmation deadline: {new Date(journey.deal.delivery_deadline).toLocaleString()}</p>{journey.deal.state==='AGREED'&&<button disabled={busy} onClick={()=>action('hold')}>Approve & hold test funds</button>}{journey.deal.state==='HELD'&&<><button disabled={busy} onClick={()=>action('confirm')}>Confirm delivery & release test funds</button><button disabled={busy} onClick={()=>action('dispute')}>Report a problem</button></>}{journey.deal.state==='DISPUTED'&&<p>Funds remain held pending human review.</p>}</div>}
  </>}
 </section>;
}
