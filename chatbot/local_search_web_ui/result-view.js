(function(root,factory){const api=factory();if(typeof module==="object"&&module.exports)module.exports=api;else root.ProcasaResultView=api;})(globalThis,function(){
"use strict";
const finite=v=>v===null||v===undefined||v===""||!Number.isFinite(Number(v))?null:Number(v);
const fold=v=>String(v??"").normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase().trim();
const time=v=>{const t=Date.parse(v||"");return Number.isFinite(t)?t:null;};
const cmp=(a,b,desc=false)=>a===null?(b===null?0:1):b===null?-1:desc?b-a:a-b;
const tier=r=>r.grupo==="compatible"?0:1;
function selectResults(rows,options={}){
 const {tab="all",sort="recommended",minMatch=0,source="",text=""}=options;
 const words=fold(text).split(/\s+/).filter(Boolean);
 return rows.map((row,index)=>({row,index})).filter(({row})=>{
  if(tab!=="all"&&row.grupo!==tab)return false;
  if(source&&row.source_group!==source)return false;
  const match=finite(row.match_percent);
  if(Number(minMatch)>0&&(match===null||match<Number(minMatch)))return false;
  const hay=fold([row.property_code,row.listing_key,row.title,row.commune,row.sector,row.property_type,row.description,row.features_display,row.attributes_display].filter(Boolean).join(" "));
  return words.every(word=>hay.includes(word));
 }).sort((a,b)=>{
  const safety=tier(a.row)-tier(b.row);if(safety)return safety;
  let order=0;
  if(sort==="match")order=cmp(finite(a.row.match_percent),finite(b.row.match_percent),true);
  if(sort==="price-asc"||sort==="price-desc")order=cmp(finite(a.row.price_clp),finite(b.row.price_clp),sort==="price-desc");
  if(sort==="recent")order=cmp(time(a.row.source_updated_at||a.row.last_verified_at),time(b.row.source_updated_at||b.row.last_verified_at),true);
  return order||a.index-b.index;
 }).map(x=>x.row);
}
function evidence(row){const percent=finite(row.match_percent),total=finite(row.match_total),confirmed=finite(row.match_confirmed);return percent===null||total===null||total<=0||confirmed===null?null:{percent:Math.max(0,Math.min(100,percent)),total,confirmed};}
return {selectResults,evidence,fold};
});
