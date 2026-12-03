import {useState} from 'react';

type Address={id:string;label:string;address:string;city:string};
export default function ProviderDelivery({api,revision,selected,onSelected,providerId}:{
 providerId:string;
 api:(path:string,body?:unknown)=>Promise<any>;revision:number;
 selected?:{label:string;city:string}|null;onSelected:(city:string)=>Promise<void>;
}){
 const label=providerId==='zepto'?'Zepto':'Instamart';
 const [addresses,setAddresses]=useState<Address[]|null>(null),[busy,setBusy]=useState(false),[error,setError]=useState('');
 const hasAddress=!!selected?.city;
 async function load(){setBusy(true);setError('');try{setAddresses(await api('/providers/'+providerId+'/addresses'))}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
 async function choose(address:Address){setBusy(true);setError('');try{
  const result=await api('/providers/'+providerId+'/address',{revision,address_id:address.id});
  await onSelected(result.city);setAddresses(null);
 }catch(e){setError((e as Error).message)}finally{setBusy(false)}}
 return <section className="basket-add" aria-label={label+' delivery'}>
  <div className="basket-section-heading"><h2>{label} delivery</h2><button disabled={busy} onClick={load}>{busy?'Loading…':hasAddress?'Change address':'Choose saved address'}</button></div>
  <p>{hasAddress?`${selected!.label} · ${selected!.city}`:`Choose where ${label} should check availability before searching.`}</p>
  {error&&<p role="alert" className="basket-error">{error}</p>}
  {addresses&&<div>{addresses.length===0?<p>No saved addresses found. Add one in {label} and try again.</p>:addresses.map(a=><div className="basket-candidate" key={a.id}><div><strong>{a.label}</strong><p>{a.address}</p><small>{a.city}</small></div><button disabled={busy} onClick={()=>choose(a)}>Use this address</button></div>)}<button onClick={()=>setAddresses(null)}>Close</button></div>}
  <small>Used for availability checks only. Changing address requires rechecking previous {label} selections.</small>
 </section>;
}
