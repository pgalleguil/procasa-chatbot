"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="local-token"]').content;
const labels = {
  bedrooms: "Dormitorios", bathrooms: "Baños", parking: "Estacionamientos",
  built_m2: "Superficie construida (m²)", total_m2: "Superficie total (m²)"
};
const states = {idle:"Sin ejecución",running:"En ejecución",complete:"Completado",
  incomplete:"Incompleto",failed:"Error",stopped:"Detenido"};
const phases = {starting:"Preparando",discovery:"Buscando páginas",details:"Descargando fichas",
  profiles:"Verificando perfiles",classification:"Clasificando",storage:"Guardando fichas",
  finished:"Ejecución finalizada",stopped:"Detenido"};
const classes = {DUEÑO_SEGURO:"Propietario seguro",DUEÑO_PROBABLE:"Propietario probable",
  CORREDOR_SEGURO:"Corredor seguro",CORREDOR_PROBABLE:"Corredor probable",
  INCIERTO:"Incierto",AD_REMOVED:"Retirado",PENDIENTE:"Sin clasificación"};
const order = ["discovery","details","profiles","classification","storage"];
let lastStatus = "", active = false, starting = false;
const fmt = n => Number(n || 0).toLocaleString("es-CL");
const show = (id, value) => { const el = $(id); if (!el) throw new Error("Elemento de interfaz faltante: "+id); el.textContent = value; };
function node(tag,text,cls) {
  const n=document.createElement(tag); if(text!==undefined)n.textContent=text;
  if(cls)n.className=cls; return n;
}
for(const [key,label] of Object.entries(labels)){
  const lab=node("label",label); $("advanced").append(lab);
  const range=node("div",undefined,"grid two range");
  for(const side of ["min","max"]){
    const input=node("input"); input.id=key+"_"+side; input.type="number"; input.min="0";
    input.step=key.endsWith("_m2")?"any":"1"; input.placeholder=side==="min"?"Mínimo":"Máximo";
    input.setAttribute("aria-label",label+" "+input.placeholder); range.append(input);
  }
  $("advanced").append(range);
}
async function api(path,body) {
  const opts={headers:{"X-Local-Token":token},cache:"no-store"};
  if(body!==undefined){opts.method="POST";opts.headers["Content-Type"]="application/json";opts.body=JSON.stringify(body);}
  const resp=await fetch("/api/"+path,opts);const data=await resp.json();
  if(!resp.ok)throw new Error(data.error||"Error de conexión local.");return data;
}
function bodyFromForm(){
  const detail_filters={};
  for(const k of Object.keys(labels)){
    const vals=[$(k+"_min").value,$(k+"_max").value];
    if(vals.some(Boolean))detail_filters[k]=vals;
  }
  for(const k of ["keywords","exclude"])if($(k).value.trim())detail_filters[k]=$(k).value.trim();
  return {region:$("region").value,communes:$("communes").value.split(",").map(s=>s.trim()).filter(Boolean),
    operation:$("operation").value,property_type:$("property_type").value,currency:$("currency").value,
    price_min:$("price_min").value,price_max:$("price_max").value,detail_filters,
    workers:Number($("workers").value||1),
    dry_run:$("dry").checked,authorized:$("authorized").checked,
    use_ai:$("use_ai").checked,ai_max_calls:Number($("ai_max_calls").value||0),
    ai_max_budget_usd:Number($("ai_max_budget_usd").value||0)};
}
function fill(f){
  if(!f)return;
  for(const k of ["region","operation","property_type","currency","price_min","price_max"])
    if(f[k]!==undefined)$(k).value=f[k]??"";
  $("workers").value="1";
  $("communes").value=(f.communes||[]).join(", ");
  $("dry").checked=f.dry_run!==false;
  $("authorized").checked=false;
  $("use_ai").checked=f.use_ai===true;
  $("ai_max_calls").value=f.ai_max_calls??0;
  $("ai_max_budget_usd").value=f.ai_max_budget_usd??0;
  const d=f.detail_filters||{};
  for(const k of Object.keys(labels)){
    $(k+"_min").value=(d[k]||[])[0]??"";$(k+"_max").value=(d[k]||[])[1]??"";
  }
  $("keywords").value=d.keywords||"";$("exclude").value=d.exclude||"";
}
async function start(body){
  show("error","");
  if(active||starting)return;
  if(!body.authorized){show("error","Confirma que el acceso autorizado está disponible.");return;}
  if(!body.dry_run&&!window.confirm("¿Guardar las fichas verificadas en MongoDB, bajo retención de revisión?"))return;
  starting=true; $("start").disabled=true;
  try {
    const preview=await api("preview",body);
    const text=preview.label+"\n"+preview.urls.join("\n");
    show("scopePreview",text);
    if(!window.confirm("Confirma los filtros exactos que recibirá el motor:\n"+text))return;
    render(await api("start",body));
  } catch(e){show("error",e.message);}
  finally{starting=false;$("start").disabled=active;}
}
$("searchForm").addEventListener("submit",e=>{e.preventDefault();start(bodyFromForm());});
$("stop").addEventListener("click",async()=>{
  if(!window.confirm("¿Detener después de la operación en curso? Los checkpoints ya escritos se conservarán."))return;
  try{render(await api("stop",{}));}catch(e){show("error",e.message);}
});
$("currency").addEventListener("change",()=>{ $("price_min").value="";$("price_max").value="";});
function duration(seconds){
  if(!Number.isFinite(seconds))return "—";const s=Math.max(0,Math.round(seconds));
  const h=Math.floor(s/3600), m=Math.floor((s%3600)/60), r=s%60;
  return (h?h+" h ":"")+(m?m+" min ":"")+r+" s";
}
function render(s){
  active=s.status==="running";
  $("status").className="status "+(s.status||"idle");
  show("status",s.stop_requested&&active?"Detención solicitada":states[s.status]||s.status);
  show("phase",phases[s.stage]||"Sin ejecución");show("batch",s.batch_id||"—");
  $("start").disabled=active||starting;$("stop").disabled=!active||s.stop_requested;
  for(const el of $("searchForm").querySelectorAll("input,select"))el.disabled=active;
  const phase=order.indexOf(s.stage);
  Array.from($("stages").children).forEach((el,i)=>{el.className=i===phase?"active":i<phase?"past":"";});
  let done=null,total=null;
  if(s.stage==="discovery"&&s.scope_total){done=Number(s.scope_page||0);total=s.scope_total;}
  if(s.stage==="details"){done=Number(s.done||0);total=s.total;}
  if(s.stage==="classification"){done=Number(s.classification_done||0);total=s.classification_total;}
  if(s.stage==="storage"){done=Number(s.writes||0);total=s.storage_total;}
  if(s.status==="complete"){done=1;total=1;}
  else if(!active && s.total>0){done=Number(s.done||0);total=s.total;}
  if(total>0&&done!==null){
    const pct=Math.min(100,Math.max(0,100*done/total));
    $("progress").value=pct;show("percent",pct.toFixed(1)+"%");
    show("progressNote",fmt(done)+" / "+fmt(total)+(s.stage==="discovery"?" páginas del alcance "+s.scope_index+" / "+s.scope_count:!active&&s.status!=="complete"?" fichas procesadas antes de finalizar":" de esta etapa"));
  }else if(active){$("progress").removeAttribute("value");show("percent","—");
    show("progressNote",s.stage==="discovery"?"Paginación en curso; total aún no confirmado.":"Etapa en curso; duración variable.");
  }else{$("progress").value=0;show("percent","—");show("progressNote",s.status==="incomplete"?"La ejecución quedó incompleta. Consulta las cifras verificadas.":"Sin una etapa activa.");}
  show("elapsed",s.started?duration(s.elapsed):"—");
  let rate=active&&s.stage==="details"&&s.stage_elapsed>=10&&done>=3?done/s.stage_elapsed:0;
  show("speed",rate?(rate*60).toFixed(1):"—");
  show("eta",rate&&total>done?duration((total-done)/rate):"—");
  for(const key of ["pages","found","done","downloaded","classified","writes","sync_pending","removed","technical_errors","inserted","matched","proxy_requests","deepseek_calls"])show(key,fmt(s[key]));
  show("mongo_status",s.mongo_connected===true?"Conectado":s.mongo_connected===false?"Sin conexión":"Sin verificar");
  show("deepseek_usage","USD "+Number(s.deepseek_actual_cost_usd||0).toFixed(4)+" · "+fmt((s.deepseek_prompt_tokens||0)+(s.deepseek_completion_tokens||0)+(s.deepseek_cached_prompt_tokens||0)+(s.deepseek_cached_completion_tokens||0))+" tokens");
  show("pending",s.pending===undefined?"—":fmt(s.pending));
  if(s.total!==undefined)show("done",fmt(s.done)+" / "+fmt(s.total));
  $("classes").replaceChildren();
  for(const [key,label] of Object.entries(classes)){
    const row=node("div",undefined,"classrow");row.append(node("span",label),node("b",fmt((s.classes||{})[key])));
    $("classes").append(row);
  }
  const warnings=[];
  if(s.blocked)warnings.push("Bloqueo del portal: "+(s.block_reason||"acceso no disponible")+". No reintentar hasta restablecer el acceso autorizado.");
  if(s.status==="incomplete")warnings.push("Lote incompleto. Pendientes: "+fmt(s.pending)+".");
  if(s.status==="failed")warnings.push("El proceso terminó con error. Revisa las dependencias y el reporte local.");
  if(s.dry_run&&s.started)warnings.push("Modo validación: no realiza escrituras en MongoDB.");
  if(s.stop_requested&&active)warnings.push("Esperando el cierre de la operación en curso; se conservan los checkpoints.");
  if(s.status==="stopped")warnings.push("Detenido. Las fichas no persistidas se conservan en los archivos locales.");
  $("warning").hidden=!warnings.length;show("warning",warnings.join(" "));
  if(lastStatus!==s.status&&!active)history();
  lastStatus=s.status;
}
async function history(){
  try{
    const data=await api("history");$("historyRows").replaceChildren();
    if(!data.length){const tr=node("tr");const td=node("td","Aún no hay ejecuciones.");td.colSpan=7;tr.append(td);$("historyRows").append(tr);return;}
    for(const s of data){
      const f=s.filters||{},tr=node("tr");
      for(const t of [s.batch_id||"—",(f.communes||[]).join(", ")+" · "+(f.operation||"")+" "+(f.property_type||""),states[s.status]||s.status,fmt(s.pages),fmt(s.found),fmt(s.writes)])tr.append(node("td",t));
      const cell=node("td");
      if(s.resume_allowed===true){
        const btn=node("button","Reanudar","secondary");btn.disabled=active||starting;
        btn.addEventListener("click",()=>{if(active||starting)return;fill(f);
          if(!window.confirm("¿El acceso autorizado está restablecido y deseas reanudar este lote con los mismos filtros?"))return;
          $("authorized").checked=true;start({...f,authorized:true,resume:true,batch_id:s.batch_id});
        });cell.append(btn);
      }else cell.textContent=s.resume_reason||"—";
      tr.append(cell);$("historyRows").append(tr);
    }
  }catch(e){show("error",e.message);}
}
$("reloadHistory").addEventListener("click",history);
async function poll(){
  try {
    let state;
    try { state=await api("status"); show("connectionError",""); }
    catch(e){show("connectionError","Error de comunicación con la API local: "+e.message);return;}
    try {render(state);}catch(e){show("error","Error de interfaz: "+e.message);}
  } finally {setTimeout(poll,1250);}
}
api("options").then(d=>{show("localPath",d.local_path);const current=$("property_type").value;
  $("use_ai").disabled=!d.deepseek_configured;
  if(!d.deepseek_configured)$("use_ai").title="Configure la API localmente para habilitar esta opción.";
  const names={casa:"Casa",departamento:"Departamento",terreno:"Terreno",parcela:"Parcela",oficina:"Oficina",local:"Local comercial",local_comercial:"Local comercial",estacionamiento:"Estacionamiento"};
  const select=$("property_type");select.replaceChildren();
  for(const k of Object.keys(d.property_types)){const opt=node("option",names[k]||k);opt.value=k;select.append(opt);}if([...select.options].some(o=>o.value===current))select.value=current;
}).catch(e=>show("error",e.message));
history();poll();
