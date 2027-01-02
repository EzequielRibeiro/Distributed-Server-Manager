(()=>{"use strict";const $=id=>document.getElementById(id),q=new URLSearchParams(location.search),iid=q.get("instance")||q.get("instance_id")||"";let overview=null,permissions=new Set(),filePath=".",contentItems=[],contentSearchResults=[],contentSearchFallback=null,contentInstallLock=null,serverSettingsSurfaceCommandId=null,contentRefreshBusy=false,contentUploadActive=false,contentUploadCancelled=false,contentUploadXhr=null,contentUploadTransferId=null,contentScanTimer=null,contentStateById=new Map();const api="/api/customer/instance/workspace";
function customerHeaders(body=false){const headers={Accept:"application/json","X-Capivara-Auth-Area":"customer"};if(body)headers["Content-Type"]="application/json";return headers}
async function request(path,options={}){const headers={...customerHeaders(!!options.body),...(options.headers||{})};const r=await fetch(path,{...options,headers,credentials:"same-origin",cache:options.cache||"no-store"});if(r.status===401){location.href="/customer-login.html";throw new Error("Sessão encerrada")};const data=await r.json().catch(()=>({}));if(!r.ok)throw new Error(data.message||data.error||`HTTP ${r.status}`);return data}
function contentIconUrl(url){return `${api}/content/icon?${new URLSearchParams({instance_id:iid,url:String(url||"")})}`}
function toast(text){const n=$("toast");n.textContent=text;n.classList.add("show");clearTimeout(toast.t);toast.t=setTimeout(()=>n.classList.remove("show"),3500)}
function knownNumber(v){if(v===null||v===undefined||v==="")return null;const n=Number(v);return Number.isFinite(n)?n:null}
function fmtBytes(v){const n=knownNumber(v);if(n===null||n<0)return "—";if(n===0)return "0 B";const u=["B","KB","MB","GB","TB"],i=Math.min(u.length-1,Math.floor(Math.log(n)/Math.log(1024)));return `${(n/1024**i).toLocaleString("pt-BR",{maximumFractionDigits:1})} ${u[i]}`}
function setProgress(node,value){const n=knownNumber(value);if(n===null){node.removeAttribute("value");return}node.value=Math.max(0,Math.min(100,n))}
function can(p){return permissions.has(p)}function setView(name){document.querySelectorAll("[data-view]").forEach(b=>b.classList.toggle("active",b.dataset.view===name));document.querySelectorAll(".view").forEach(v=>v.classList.toggle("active",v.id===`view-${name}`));setContentStreamActive(name==="content");if(name==="console")loadConsole();if(name==="startup")loadStartup();if(name==="settings")loadServerSettings();if(name==="version")loadMinecraftUpdate();if(name==="files")loadFiles();if(name==="content")loadContent();if(name==="backups")loadBackups();if(name==="team")loadTeam();if(name==="upgrade")loadUpgrade()}
function metricValues(values){return values.map(knownNumber).filter(v=>v!==null)}function metricStats(values){const points=metricValues(values);if(!points.length)return null;return{current:points[points.length-1],average:points.reduce((a,b)=>a+b,0)/points.length,peak:Math.max(...points)}}function fmtPercent(v){const n=knownNumber(v);return n===null?"—":`${n.toLocaleString("pt-BR",{maximumFractionDigits:1})}%`}function fmtMs(v){const n=knownNumber(v);if(n===null)return"—";if(n>0&&n<1)return"< 1 ms";return`${n.toLocaleString("pt-BR",{minimumFractionDigits:n<10?1:0,maximumFractionDigits:n<10?1:0})} ms`}function fmtPlayers(v){const n=knownNumber(v);return n===null?"—":Math.round(n).toLocaleString("pt-BR")}function fmtRate(v){const n=knownNumber(v);return n===null?"—":`${fmtBytes(n)}/s`}function sampleTime(v){if(!v)return"—";const d=new Date(v);return Number.isNaN(d.getTime())?"—":d.toLocaleTimeString("pt-BR",{hour:"2-digit",minute:"2-digit"})}function setStats(id,items){const node=$(id);if(!node)return;node.replaceChildren(...items.map(([label,value])=>{const item=document.createElement("span");item.className="telemetry-stat";item.innerHTML=`<small>${label}</small><strong>${value}</strong>`;return item}))}function networkRate(samples,key){return samples.map((sample,index)=>{if(index===0)return null;const previous=samples[index-1],current=knownNumber(sample[key]),before=knownNumber(previous[key]);if(current===null||before===null)return null;const now=new Date(sample.sampled_at).getTime(),then=new Date(previous.sampled_at).getTime(),seconds=(now-then)/1000;if(!Number.isFinite(seconds)||seconds<=0)return null;const delta=current-before;return delta<0?null:delta/seconds})}function draw(canvas,{samples,series,formatter=v=>String(v),minimum=0,suggestedMax=null,emptyMessage="Sem amostras disponíveis"}){const ratio=Math.max(1,window.devicePixelRatio||1),cssW=Math.max(320,canvas.clientWidth),cssH=Math.max(220,canvas.clientHeight),w=canvas.width=Math.round(cssW*ratio),h=canvas.height=Math.round(cssH*ratio),ctx=canvas.getContext("2d"),left=58*ratio,right=14*ratio,top=18*ratio,bottom=32*ratio,plotW=w-left-right,plotH=h-top-bottom;ctx.clearRect(0,0,w,h);const all=series.flatMap(s=>metricValues(s.values));if(!all.length){ctx.fillStyle="#92a0b6";ctx.font=`${12*ratio}px system-ui`;ctx.textAlign="center";ctx.fillText(emptyMessage,w/2,h/2);return}const dataMin=Math.min(...all),dataMax=Math.max(...all),min=Math.min(minimum,dataMin),max=Math.max(suggestedMax??min+1,dataMax,min+1),range=max-min||1;ctx.font=`${10*ratio}px system-ui`;ctx.lineWidth=1*ratio;for(let step=0;step<=4;step++){const y=top+(plotH*step/4),value=max-(range*step/4);ctx.strokeStyle="rgba(146,160,182,.14)";ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(w-right,y);ctx.stroke();ctx.fillStyle="#7f8da3";ctx.textAlign="right";ctx.textBaseline="middle";ctx.fillText(formatter(value),left-8*ratio,y)}const count=Math.max(1,samples.length-1),indices=[0,Math.floor(count/2),count];indices.forEach(i=>{const x=left+(plotW*i/count);ctx.strokeStyle="rgba(146,160,182,.08)";ctx.beginPath();ctx.moveTo(x,top);ctx.lineTo(x,h-bottom);ctx.stroke();ctx.fillStyle="#7f8da3";ctx.textAlign=i===0?"left":i===count?"right":"center";ctx.textBaseline="top";ctx.fillText(sampleTime(samples[i]?.sampled_at),x,h-bottom+9*ratio)});series.forEach(s=>{ctx.strokeStyle=s.color;ctx.lineWidth=(s.width||2)*ratio;ctx.setLineDash((s.dash||[]).map(v=>v*ratio));ctx.beginPath();let started=false,lastPoint=null;s.values.forEach((raw,i)=>{const value=knownNumber(raw);if(value===null){started=false;return}const x=left+(plotW*i/count),y=top+plotH-((value-min)/range)*plotH;lastPoint={x,y};if(!started){ctx.moveTo(x,y);started=true}else ctx.lineTo(x,y)});ctx.stroke();ctx.setLineDash([]);if(lastPoint){ctx.fillStyle=s.color;ctx.beginPath();ctx.arc(lastPoint.x,lastPoint.y,3.5*ratio,0,Math.PI*2);ctx.fill();ctx.strokeStyle="#0e131b";ctx.lineWidth=1.5*ratio;ctx.stroke()}});ctx.strokeStyle="rgba(146,160,182,.24)";ctx.lineWidth=ratio;ctx.strokeRect(left,top,plotW,plotH)}
async function retryProvision(){const button=$("provision-retry");if(!button)throw new Error("A ação de retry não está disponível nesta página.");if(!confirm("Tentar instalar novamente este servidor?"))return;button.disabled=true;const originalText=button.textContent;button.textContent="Reiniciando instalação…";try{const result=await request("/api/instance/provision/retry",{method:"POST",body:JSON.stringify({instance_id:iid})});toast("Nova tentativa de instalação iniciada.");await loadOverview();return result}finally{button.disabled=false;button.textContent=originalText}}
let latencySelection, latencyRequest, overviewRequest = 0, appliedOverview = 0;

function updateClientLatency(snapshot) {
  const node = $("client-latency");
  const probe = window.CapivaraClientLatency;
  if (!node || !probe) return;
  const {instance = {}, client_latency_probe_url: url} = snapshot;
  const key = JSON.stringify([instance.id, instance.runtime_id, url]);
  if (key !== latencySelection) {
    latencyRequest?.abort();
    latencyRequest = null;
    latencySelection = key;
    node.textContent = url ? "Medindo via HTTPS…" : "Indisponível";
  }
  if (!url || latencyRequest) return;

  const request = new AbortController();
  latencyRequest = request;
  void probe.measure(url, request.signal).catch(() => null).then(result => {
    if (request.signal.aborted || latencySelection !== key) return;
    node.textContent = result
      ? `${fmtMs(result.value_ms)} medidos via HTTPS às ${probe.timestamp(result)}`
      : "Indisponível";
  }).finally(() => {
    if (latencyRequest === request) latencyRequest = null;
  });
}

window.addEventListener("pagehide", () => {
  latencyRequest?.abort();
  latencyRequest = null;
});

async function loadOverview(){
  const generation = ++overviewRequest;
  const snapshot = await request(`${api}?instance_id=${encodeURIComponent(iid)}`);
  if (generation < appliedOverview) return;
  appliedOverview = generation;
  overview = snapshot;
  updateClientLatency(snapshot);
window.CapivaraCustomerInstanceOverview=overview;window.CapivaraInstanceDayz?.configure?.(overview);window.CapivaraInstanceDelete?.render?.(overview);const previousFileRead=can("files.read");permissions=new Set(overview.permissions||[]);if(previousFileRead&&!can("files.read"))invalidateFilePages();const inst=overview.instance||{},t=overview.telemetry||{},loc=overview.location||{},storage=overview.storage||{},runtimeState=String(overview.runtime?.state||inst.status||"unknown").toLowerCase(),running=["running","online"].includes(runtimeState),stopped=["stopped","offline"].includes(runtimeState),startable=stopped||runtimeState==="failed",busy=["starting","stopping","restarting"].includes(runtimeState);$("title").textContent=inst.name||iid;$("game").textContent=String(inst.game_id||"").toUpperCase();$("state").textContent=runtimeState;$("state").className=`state ${running?"ok":runtimeState==="failed"?"warn":""}`;$("health").textContent=overview.runtime?.health||t.health||"—";const playersOnline=t.players_online==null?"—":t.players_online,playersMax=t.players_max??overview.policy?.player_limit??"—";$("players").textContent=`${playersOnline} / ${playersMax}`;$("latency").textContent=t.latency_ms!=null?fmtMs(t.latency_ms):running?"Sem dados":"—";$("location").textContent=[loc.city,loc.region_name,loc.country_code||loc.region_country_code].filter(Boolean).join(" · ")||"—";const portsBox=$("ports");if(portsBox?.dataset.connectionEnhanced!=="1")portsBox?.replaceChildren(...(overview.ports||[]).map(p=>{const d=document.createElement("div");d.className="row";d.innerHTML=`<span>${p.name||p.protocol}</span><strong>${p.port}/${p.protocol||"udp"}</strong>`;return d}));const knownStorage=knownNumber(storage.used_bytes),storageLimit=knownNumber(storage.limit_bytes);
  $("storage-label").textContent=`${knownStorage===null?"Uso da instância indisponível":fmtBytes(knownStorage)} / ${fmtBytes(storageLimit)}`;
  setProgress($("storage-bar"),storage.percent);
  $("storage-bar").title="";
  if(knownStorage===null&&String(inst.game_id||"").toLowerCase()==="dayz"&&can("files.read")){
    // Non-blocking fallback: the Agent's file manager may know the visible
    // DayZ usage even when private-root inventory telemetry is unavailable.
    const snapshot=overview;
    void cachedFileUsage().then(usage=>{
      if(overview!==snapshot)return;
      const visible=knownNumber(usage?.usage_bytes??usage?.used_bytes);
      if(visible===null||visible<=0)return;
      const minimum=visible;
      $("storage-label").textContent=`Pelo menos ${fmtBytes(minimum)} / ${fmtBytes(storageLimit)}`;
      setProgress($("storage-bar"),storageLimit>0?minimum/storageLimit*100:null);
      $("storage-bar").title="Mínimo mensurado no Agent pelos arquivos acessíveis da instância; inventário completo ainda indisponível";
      if(knownNumber(storage.instance_used_bytes)===null){
        const breakdownNode=$("storage-breakdown");
        if(breakdownNode)breakdownNode.textContent=`Arquivos acessíveis da instância (mínimo): ${fmtBytes(visible)} · Uso total da instância indisponível.`;
      }
    }).catch(()=>{});
  }
  const storageTelemetry=overview.telemetry||{};const breakdown=$("storage-breakdown"),customerStorage=$("customer-storage-label");if(breakdown){breakdown.textContent=storage.accounting_status==="ok"?`Instância: ${fmtBytes(storage.instance_used_bytes)} · Staging: ${fmtBytes(storageTelemetry.managed_staging_bytes)} · Recuperação temporária: ${fmtBytes(storageTelemetry.temporary_recovery_bytes)} · Total físico: ${fmtBytes(storageTelemetry.storage_used_bytes)} · Backups existentes: ${fmtBytes(storage.backup_used_bytes)} (${storage.backup_files??0} arquivos; ${storage.manifest_only_files??0} apenas com manifesto; ${storage.invalid_files??0} inválidos). Backups ficam fora da cota.`:"Inventário de backups indisponível."}if(customerStorage){const c=overview.customer_storage;customerStorage.textContent=!c?"":c.status==="ok"?`Cliente (todas as instâncias): ${fmtBytes(c.total_used_bytes)} · Instâncias ${fmtBytes(c.instance_used_bytes)} · Backups ${fmtBytes(c.backup_used_bytes)}.`:"Consumo consolidado do cliente indisponível até todos os Agents reportarem.";};const pr=overview.provision,persistedStatus=String(inst.persisted_status||"").toLowerCase(),retryablePersisted=["failed","pending_steam_auth"].includes(persistedStatus)&&!running,runtimeFailed=runtimeState==="failed",retryAllowed=can("instance.provision.retry"),showProvision=!!pr||(retryablePersisted&&retryAllowed);$("provision").classList.toggle("hidden",!showProvision);const retryActions=$("provision-failed-actions");if(retryActions)retryActions.classList.add("hidden");if(pr){const provisionStatus=String(pr.status||"").toLowerCase();const progress=Math.min(100,Number(pr.progress||0));const building=["queued","delivered","running","provisioning","installing"].includes(provisionStatus);const retryable=provisionStatus==="failed"||provisionStatus==="pending_steam_auth";const historicalFailedWhileRunning=running&&provisionStatus==="failed";$("provision").classList.toggle("building",building);$("provision").classList.toggle("error",(retryable&&!historicalFailedWhileRunning)||runtimeFailed);$("provision-builder")?.classList.toggle("hidden",!building);$("provision-bar")?.classList.toggle("hidden",building||historicalFailedWhileRunning);const currentVerified=pr.current_runtime_diagnosis==="running_verified_installation_history_unresolved"&&running;$("provision-text").textContent=historicalFailedWhileRunning?(String(inst.game_id||"").toLowerCase()==="minecraft"?"Servidor online. A última tentativa de atualização falhou e permanece no histórico; não é necessário reinstalar a instância.":"Servidor online. A última tentativa de instalação falhou e permanece no histórico; não é necessário reinstalar a instância."):currentVerified?"Servidor em execução e NeoForge verificado. O registro de instalação em 99% é histórico e aguarda validação; nenhuma reinstalação foi realizada.":building?`${pr.message||pr.stage||"Preparando instalação"} · Construindo servidor…`:`${pr.message||pr.stage||"Instalação"} · ${progress}%`;if(!building)$("provision-bar").value=progress;if(retryActions&&(retryable||retryablePersisted)&&retryAllowed&&!historicalFailedWhileRunning)retryActions.classList.remove("hidden")}else if(retryablePersisted&&retryAllowed){$("provision-text").textContent="A instância falhou ao iniciar. É possível reconstruir a instalação com a seleção atual.";$("provision-builder")?.classList.add("hidden");$("provision-bar")?.classList.remove("hidden");$("provision-bar").value=100;$("provision").classList.add("error");if(retryActions)retryActions.classList.remove("hidden")};$("console-command-wrap").classList.toggle("hidden",!(can("console.execute")&&overview?.console?.supported));const startupFields=overview?.runtime_capabilities?.startup_parameters||{},settingFields=overview?.runtime_capabilities?.server_settings?.fields||{};$("startup-tab")?.classList.toggle("hidden",!can("startup.read")||!Object.keys(startupFields).length);$("settings-tab")?.classList.toggle("hidden",!can("settings.read")||!Object.keys(settingFields).length);$("minecraft-version-tab")?.classList.toggle("hidden",String(inst.game_id||"").toLowerCase()!=="minecraft"||!can("instance.update"));const contentProviders=overview?.runtime_capabilities?.providers||{},runtimeContentSupported=Object.values(contentProviders).some(values=>Array.isArray(values)&&values.length);$("content-tab").classList.toggle("hidden",!can("content.read")||(!(overview.content_sections||[]).length&&!runtimeContentSupported));$("team-tab").classList.toggle("hidden",!can("team.read"));$("upgrade-tab").classList.toggle("hidden",!can("contract.read"));const provisionBlocksControls=!!pr&&["queued","delivered","running","provisioning","installing"].includes(String(pr.status||"").toLowerCase());$("start").disabled=!can("instance.start")||provisionBlocksControls||!startable||busy;$("stop").disabled=!can("instance.stop")||provisionBlocksControls||!running||busy;$("restart").disabled=!can("instance.restart")||provisionBlocksControls||!running||busy;void loadLogPolicyPanel();await loadTelemetry()}
async function loadTelemetry(){const d=await request(`${api}/telemetry?instance_id=${encodeURIComponent(iid)}&limit=120`),s=d.samples||[],cpu=s.map(x=>x.cpu_percent),memory=s.map(x=>x.memory_bytes),players=s.map(x=>x.players_online),latency=s.map(x=>x.latency_ms),rx=networkRate(s,"network_rx_bytes"),tx=networkRate(s,"network_tx_bytes"),cpuStats=metricStats(cpu),memoryStats=metricStats(memory),playersStats=metricStats(players),latencyStats=metricStats(latency),rxStats=metricStats(rx),txStats=metricStats(tx);const windowNode=$("telemetry-window");if(windowNode)windowNode.textContent=s.length?`${s.length} amostras · ${sampleTime(s[0]?.sampled_at)}–${sampleTime(s[s.length-1]?.sampled_at)}`:"Sem histórico disponível";setStats("cpu-stats",[["Atual",fmtPercent(cpuStats?.current)],["Média",fmtPercent(cpuStats?.average)],["Pico",fmtPercent(cpuStats?.peak)]]);setStats("memory-stats",[["Atual",fmtBytes(memoryStats?.current)],["Média",fmtBytes(memoryStats?.average)],["Pico",fmtBytes(memoryStats?.peak)]]);const networkPeak=rxStats||txStats?Math.max(rxStats?.peak??-Infinity,txStats?.peak??-Infinity):null;setStats("network-stats",[["Recebendo",fmtRate(rxStats?.current)],["Enviando",fmtRate(txStats?.current)],["Pico",fmtRate(networkPeak)]]);setStats("players-stats",[["Agora",fmtPlayers(playersStats?.current)],["Média",fmtPlayers(playersStats?.average)],["Pico",fmtPlayers(playersStats?.peak)]]);if(latencyStats)setStats("latency-stats",[["Atual",fmtMs(latencyStats.current)],["Média",fmtMs(latencyStats.average)],["Pico",fmtMs(latencyStats.peak)]]);else setStats("latency-stats",[["Status","Indisponível"],["Fonte","Sem medição recebida"],["Amostras",String(s.length)]]);draw($("cpu-chart"),{samples:s,series:[{values:cpu,color:"#6f9cff"}],formatter:fmtPercent,minimum:0,suggestedMax:100});draw($("memory-chart"),{samples:s,series:[{values:memory,color:"#9b8cff"}],formatter:fmtBytes,minimum:0});draw($("network-chart"),{samples:s,series:[{values:rx,color:"#4fd19b"},{values:tx,color:"#6f9cff"}],formatter:fmtRate,minimum:0});draw($("players-chart"),{samples:s,series:[{values:players,color:"#ffcb66"}],formatter:fmtPlayers,minimum:0});draw($("latency-chart"),{samples:s,series:[{values:latency,color:"#ff8f70"}],formatter:fmtMs,minimum:0,emptyMessage:"Sem amostras de latência"})}
async function control(action){if(!can(`instance.${action}`))throw new Error("Você não possui permissão para controlar esta instância.");const registered=overview?.instance||{},server=String(registered.node_id||q.get("server")||"").trim(),game=String(registered.game_id||q.get("game")||"").trim();if(!server||!game||!iid)throw new Error("Identidade incompleta da instância. Reabra o servidor pela lista do cliente.");const result=await request(`/api/instance/${action}`,{method:"POST",body:JSON.stringify({server,game,instance:iid})});if(result?.ok===false)throw new Error(result.message||result.error||"Controller não confirmou a operação.");toast(`Comando ${action} concluído pelo Agent.`);await loadOverview();return result}
async function loadConsole(){if(!can("console.read")){$("console-output").textContent="Você não possui permissão para visualizar o console.";return}if(window.CapivaraConsoleLive?.refresh){await window.CapivaraConsoleLive.refresh();window.CapivaraConsoleLive.ensure?.();return}const d=await request(`${api}/console?instance_id=${encodeURIComponent(iid)}&limit=400`);$("console-output").textContent=(d.lines||[]).map(x=>x.line||"").join("\n")||"Nenhuma saída disponível.";$("console-output").scrollTop=$("console-output").scrollHeight}
async function waitConsoleCommand(commandId){for(let attempt=0;attempt<120;attempt++){await new Promise(resolve=>setTimeout(resolve,750));const state=await request(`${api}/console/status?instance_id=${encodeURIComponent(iid)}&command_id=${encodeURIComponent(commandId)}`);if(state.status==="completed")return state;if(state.status==="failed")throw new Error(state.last_error||state.result?.error||"O servidor rejeitou o comando.")}return null}
async function sendConsole(){if(!can("console.execute"))return;const input=$("console-command"),button=$("console-send"),cmd=input.value.trim();if(!cmd||button.disabled)return;button.disabled=true;input.disabled=true;try{const queued=await request(`${api}/console`,{method:"POST",body:JSON.stringify({instance_id:iid,command:cmd})});input.value="";toast("Comando enfileirado; aguardando execução…");const state=await waitConsoleCommand(queued.command_id);if(state){toast("Comando executado pelo servidor de jogo.");await loadConsole()}else toast("Comando enviado; o Agent ainda está processando.")}catch(error){toast(`Falha no comando: ${error.message}`)}finally{button.disabled=false;input.disabled=false;input.focus()}}
async function loadStartup(){if(!can("startup.read"))return;const d=await request(`${api}/startup?instance_id=${encodeURIComponent(iid)}`),box=$("startup-fields");box.replaceChildren();Object.entries(d.declaration||{}).forEach(([key,spec])=>{const label=document.createElement("label");label.textContent=spec.label||key;let input;if(spec.type==="select"){input=document.createElement("select");(spec.allowed||[]).forEach(v=>input.append(new Option(v,v)))}else if(spec.type==="boolean"){input=document.createElement("select");input.append(new Option("Sim","true"),new Option("Não","false"))}else{input=document.createElement("input");input.type=spec.type==="integer"?"number":"text"}input.dataset.key=key;input.value=String((d.values||{})[key]??spec.default??"");input.disabled=!can("startup.write");if(spec.max_length)input.maxLength=Number(spec.max_length);label.append(input);if(spec.description){const help=document.createElement("small");help.className="muted";help.textContent=spec.description;label.append(help)}box.append(label) });$("startup-save").disabled=!can("startup.write");const apply=$("startup-apply-battleye");if(apply){const isDayz=String(overview?.instance?.game_id||"").toLowerCase()==="dayz";const stopped=["stopped","offline"].includes(String(overview?.runtime?.state||overview?.instance?.status||"").toLowerCase());apply.classList.toggle("hidden",!isDayz);apply.disabled=!isDayz||!stopped||!can("startup.write")||!can("instance.restart");apply.title=stopped?"Aplica a preferência já salva ao RuntimeSpec; não inicia o servidor.":"Pare a instância antes de aplicar esta configuração."}}
async function saveStartup(){const values={};document.querySelectorAll("#startup-fields [data-key]").forEach(n=>{let v=n.value;if(v==="true"||v==="false")v=v==="true";else if(n.type==="number")v=Number(v);if(n.dataset.key==="battleye_directory"&&!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}(?:\/[A-Za-z0-9][A-Za-z0-9_-]{0,63}){0,2}$/.test(v))throw new Error("O diretório BattlEye deve ser relativo à instância, com até 3 segmentos válidos.");values[n.dataset.key]=v});await request(`${api}/startup`,{method:"PATCH",body:JSON.stringify({instance_id:iid,values})});toast("Preferência salva no Controller. Aplicação pelo Agent exige rematerialização controlada; nenhum restart foi iniciado.")}
async function applyBattleyeDirectory(){if(!can("startup.write")||!can("instance.restart"))throw new Error("Acesso insuficiente.");const state=String(overview?.runtime?.state||overview?.instance?.status||"").toLowerCase();if(!["stopped","offline"].includes(state))throw new Error("Pare o DayZ antes de aplicar a configuração BattlEye.");if(!confirm("Aplicar ao servidor parado a preferência BattlEye já salva? O servidor não será iniciado."))return;const button=$("startup-apply-battleye");button.disabled=true;try{const result=await request("/api/customer/instance/dayz",{method:"POST",body:JSON.stringify({instance_id:iid,action:"apply_battleye_directory"})});toast("Aplicação BattlEye enfileirada. O DayZ permanecerá parado.");return result}finally{await loadOverview();await loadStartup()}}
async function waitAgentCommandStatus(url,commandId,{intervalMs=1000,maxWaitMs=600000,fastForMs=0}={}){if(!commandId)throw new Error("O Controller não retornou o identificador do comando.");const started=Date.now();while(Date.now()-started<maxWaitMs){await new Promise(resolve=>setTimeout(resolve,Date.now()-started<fastForMs?Math.min(intervalMs,400):intervalMs));const state=await request(`${url}${url.includes("?")?"&":"?"}instance_id=${encodeURIComponent(iid)}&command_id=${encodeURIComponent(commandId)}`);if(state.status==="completed")return state;if(state.status==="failed")throw new Error(state.last_error||"O Agent não conseguiu concluir o comando.")}throw new Error(`A operação continua sem confirmação após ${Math.round(maxWaitMs/60000)} minutos (comando ${commandId}). Não repita operações de escrita antes de verificar seu estado.`)}
async function waitServerSettingsSurface(commandId){const state=await waitAgentCommandStatus(`${api}/server-settings/status`,commandId);return state.result||{}}
const dayzSettingConstraints={thirdPersonView:{allowed:[0,1,2]},verifySignatures:{allowed:[0,1,2]},vonCodecQuality:{min:0,max:30},guaranteedUpdates:{fixed:1},loginQueueConcurrentPlayers:{min:1},loginQueueMaxPlayers:{min:1},instanceId:{min:1}};
function constrainedSetting(field){if(field.path!=="serverDZ.cfg")return field;const constraint=dayzSettingConstraints[field.key];if(!constraint)return field;return {...field,...constraint,editable:constraint.fixed===undefined?field.editable:false}}
function renderServerSettings(surface,meta){const box=$("settings-fields"),fields=Array.isArray(surface?.fields)?surface.fields:[];box.replaceChildren();if(!fields.length){const empty=document.createElement("div");empty.className="muted settings-empty";empty.textContent="Nenhum parâmetro de configuração foi encontrado no runtime desta instância.";box.append(empty);$("settings-save").disabled=true;return}let source=null;fields.forEach(rawField=>{const field=constrainedSetting(rawField);if(field.path!==source){source=field.path;const heading=document.createElement("div");heading.className="settings-source-heading";const title=document.createElement("strong"),detail=document.createElement("small");title.textContent=source==="@launcher"?"Launcher / processo":source;detail.className="muted";detail.textContent=source==="@launcher"?"Parâmetros declarados pelo runtime.":"Valores lidos diretamente do arquivo consumido pelo servidor.";heading.append(title,detail);box.append(heading)}const label=document.createElement("label"),caption=document.createElement("span");caption.textContent=field.label||field.key;if(field.managed)caption.textContent+=" · gerenciado pelo Capivara";label.append(caption);let input;if(Array.isArray(field.allowed)&&field.allowed.length){input=document.createElement("select");field.allowed.forEach(v=>input.append(new Option(String(v),String(v))))}else if(field.type==="boolean"){input=document.createElement("select");input.append(new Option("Sim","true"),new Option("Não","false"))}else if(field.type==="string_list"){input=document.createElement("textarea");input.rows=Math.max(3,Math.min(8,Array.isArray(field.value)?field.value.length+1:3))}else{input=document.createElement("input");input.type=field.secret?"password":["integer","number"].includes(field.type)?"number":"text";if(field.type==="number")input.step=field.step!==undefined?String(field.step):"any";if(field.min!==undefined)input.min=String(field.min);let maximum=field.max;if(field.logical_id==="max_players"&&meta.resource_limits?.player_limit!=null)maximum=maximum==null?meta.resource_limits.player_limit:Math.min(Number(maximum),Number(meta.resource_limits.player_limit));if(maximum!==undefined&&maximum!==null)input.max=String(maximum);if(field.max_length)input.maxLength=Number(field.max_length)}if(field.type==="integer"&&input.type==="number")input.step="1";input.dataset.settingId=field.id;input.dataset.settingType=field.type||"string";input.dataset.secret=field.secret?"true":"false";if(field.secret){input.value="";input.placeholder=field.has_value?"Valor definido — deixe em branco para manter":"Digite o valor"}else if(field.type==="boolean")input.value=field.value===true?"true":"false";else if(field.type==="string_list")input.value=Array.isArray(field.value)?field.value.join("\n"):"";else input.value=field.value==null?"":String(field.value);input.dataset.initialValue=JSON.stringify(field.type==="string_list"?(Array.isArray(field.value)?field.value:[]):field.value??"");input.disabled=!can("settings.write")||field.editable===false;const help=document.createElement("small");help.className="muted";const origin=[field.section?`seção ${field.section}`:null,field.path&&field.path!=="@launcher"?field.path:null,field.description||null].filter(Boolean);if(field.requires_argument)origin.push(`Ativa ${field.requires_argument} quando necessário`);help.textContent=field.managed?"Controlado automaticamente pelo Capivara; somente leitura.":origin.join(" · ");label.append(input,help);if(field.secret&&field.editable!==false){const action=document.createElement("button");action.type="button";action.className=field.has_value?"btn danger":"btn";action.textContent=field.has_value?"Remover senha":"Informar senha";action.dataset.removeSecret=field.id;if(!field.has_value)input.disabled=true;action.onclick=()=>{if(field.has_value){if(action.dataset.confirmed==="true"){delete action.dataset.confirmed;action.textContent="Remover senha";input.disabled=false;input.placeholder="Valor definido — deixe em branco para manter";help.textContent=origin.join(" · ");return}if(confirm(`Remover ${field.label||field.key}? A alteração pode exigir reinicialização do servidor.`)){action.dataset.confirmed="true";action.textContent="Cancelar remoção";input.value="";input.disabled=true;input.placeholder="Senha será removida ao salvar";help.textContent="Remoção selecionada. Clique em Salvar configuração para aplicar."}}else{input.disabled=false;input.focus();action.disabled=true;action.textContent="Informe a senha no campo acima"}};label.append(action)}box.append(label)});$("settings-save").disabled=!can("settings.write")||!fields.some(field=>field.editable!==false)}
async function loadServerSettings(){if(!can("settings.read"))return;const box=$("settings-fields");box.textContent="Lendo a configuração real no Agent…";$("settings-save").disabled=true;try{const meta=await request(`${api}/server-settings?instance_id=${encodeURIComponent(iid)}`),queued=await request(`${api}/server-settings/refresh`,{method:"POST",body:JSON.stringify({instance_id:iid})});serverSettingsSurfaceCommandId=queued.command_id;const surface=await waitServerSettingsSurface(serverSettingsSurfaceCommandId);renderServerSettings(surface,meta);const note=$("settings-note");if(note)note.textContent=surface.restart_required!==false?"Os valores são lidos dos arquivos reais da instância. Alterações são persistidas pelo Controller e aplicadas pelo Agent; podem exigir restart.":"Os valores são lidos dos arquivos reais da instância e reconciliados automaticamente pelo Agent."}catch(error){box.textContent=`Não foi possível ler a configuração no Agent: ${error.message}`;const note=$("settings-note");if(note)note.textContent="A configuração não foi carregada para evitar editar valores desatualizados."}}
async function saveServerSettings(){if(!serverSettingsSurfaceCommandId)throw new Error("Recarregue a configuração antes de salvar.");const values={},secret_actions={};document.querySelectorAll("#settings-fields [data-remove-secret][data-confirmed=\"true\"]").forEach(n=>secret_actions[n.dataset.removeSecret]="remove");document.querySelectorAll("#settings-fields [data-setting-id]").forEach(n=>{if(n.disabled)return;if(n.type==="number"&&(!n.checkValidity()||n.value.trim()===""||!Number.isFinite(Number(n.value))))throw new Error(`Valor inválido para ${n.closest("label")?.querySelector("span")?.textContent||"parâmetro"}.`);if(n.dataset.secret==="true"&&n.value==="")return;let v=n.value;if(n.dataset.settingType==="boolean")v=v==="true";else if(["integer","number"].includes(n.dataset.settingType))v=Number(v);else if(n.dataset.settingType==="string_list")v=v.split(/\r?\n/).map(x=>x.trim()).filter(x=>x.length);if(JSON.stringify(v)===n.dataset.initialValue)return;values[n.dataset.settingId]=v});const result=await request(`${api}/server-settings`,{method:"PATCH",body:JSON.stringify({instance_id:iid,surface_command_id:serverSettingsSurfaceCommandId,values,secret_actions})});toast(result.changed===false?"Configuração já estava atualizada.":"Configuração persistida e enviada ao Agent.");const note=$("settings-note");if(note)note.textContent="Configuração enviada ao Agent. Confirmando os valores aplicados…";if(Object.keys(secret_actions).length){await new Promise(resolve=>setTimeout(resolve,1200));await loadServerSettings()}}
let fileUsagePending=null,fileUsageSnapshot=null,fileUsageCachedAt=0,fileUsageGeneration=0;
function invalidateFileUsage(){fileUsageSnapshot=null;fileUsageCachedAt=0;fileUsageGeneration++;fileUsagePending=null}
function cachedFileUsage(){if(fileUsagePending)return fileUsagePending;if(fileUsageSnapshot&&Date.now()-fileUsageCachedAt<90000)return Promise.resolve(fileUsageSnapshot);const generation=fileUsageGeneration;const pending=fileCommand("usage",".").then(usage=>{if(generation!==fileUsageGeneration)return cachedFileUsage();fileUsageSnapshot=usage;fileUsageCachedAt=Date.now();return usage}).finally(()=>{if(fileUsagePending===pending)fileUsagePending=null});fileUsagePending=pending;return pending}
let filePageRanges={};
function fileRangeFilters(){const result={};for(const [id,key] of [["file-date-from","modified_from"],["file-date-to","modified_before"]]){const value=$(id).value;if(!value)continue;const seconds=Date.parse(value+"T00:00:00Z")/1000+(key==="modified_before"?86400:0);if(!Number.isSafeInteger(seconds)||seconds<0)throw Error("Data UTC inválida.");result[key]=seconds}for(const [id,key] of [["file-size-min","min_bytes"],["file-size-max","max_bytes"]]){const value=$(id).value;if(value==="")continue;const bytes=Number(value)*1048576;if(!Number.isSafeInteger(bytes)||bytes<0)throw Error("Tamanho inválido.");result[key]=bytes}if(result.modified_from!==undefined&&result.modified_before!==undefined&&result.modified_from>=result.modified_before)throw Error("Intervalo de datas inválido.");if(result.min_bytes!==undefined&&result.max_bytes!==undefined&&result.min_bytes>result.max_bytes)throw Error("Intervalo de tamanhos inválido.");return result}
const pendingFileLists=new Map(),filePageCache=new Map();
let filePagePath=null,filePageOffset=0,filePageGeneration=0,filePageSnapshot=null,filePageFilters={query:"",extension:"",sort:"name",kind:"all"};
const FILE_PAGE_SIZE=100,FILE_CACHE_TTL_MS=15000,FILE_CACHE_MAX=8;
let fileCacheEpoch=0,fileMutationsPending=0;
function invalidateFilePages(){fileCacheEpoch++;filePageCache.clear();pendingFileLists.clear()}
async function fileCommand(action,path=filePath,target_path=null,payload={}){
 const mutation=["write_text","upload","mkdir","delete","rename","move","extract"].includes(action);
 const listKey=JSON.stringify([iid,path,payload]),epoch=fileCacheEpoch;
 if(action==="list"){
  if(!can("files.read"))throw new Error("Sem permissão para listar arquivos.");
  const cached=filePageCache.get(listKey);
  if(!fileMutationsPending&&cached&&Date.now()-cached.at<FILE_CACHE_TTL_MS)return cached.result;
  filePageCache.delete(listKey);
  if(pendingFileLists.has(listKey))return pendingFileLists.get(listKey);
 }
 const run=async()=>{const d=await request(`${api}/files`,{method:"POST",body:JSON.stringify({instance_id:iid,action,path,target_path,payload})});const state=await waitAgentCommandStatus(`${api}/files/status`,d.command_id,{fastForMs:["list","read_text"].includes(action)?1600:0});return state.result||state};
 if(action!=="list"){
  if(mutation){fileMutationsPending++;invalidateFilePages();invalidateFileUsage()}
  try{const result=await run();if(["write_text","upload","mkdir","delete","rename","move","extract"].includes(action))invalidateFileUsage();return result}
  finally{if(mutation){fileMutationsPending--;invalidateFilePages();invalidateFileUsage()}}
 }
 const promise=run().then(result=>{
  if(epoch===fileCacheEpoch&&!fileMutationsPending&&can("files.read")&&result.pagination?.version===1&&result.pagination?.snapshot){
   filePageCache.set(listKey,{at:Date.now(),result});
   while(filePageCache.size>FILE_CACHE_MAX)filePageCache.delete(filePageCache.keys().next().value);
  }
  return result
 }).finally(()=>{if(pendingFileLists.get(listKey)===promise)pendingFileLists.delete(listKey)});
 pendingFileLists.set(listKey,promise);return promise
}
function saveDownloadedInstanceFile(result){const encoded=result?.content_base64,name=String(result?.name||"arquivo").replace(/[\\/\r\n]/g,"_");if(typeof encoded!=="string")throw new Error("O Agent não retornou o conteúdo do arquivo.");const binary=atob(encoded),parts=[];for(let offset=0;offset<binary.length;offset+=65536){const slice=binary.slice(offset,offset+65536),bytes=new Uint8Array(slice.length);for(let i=0;i<slice.length;i++)bytes[i]=slice.charCodeAt(i);parts.push(bytes)}const blob=new Blob(parts,{type:"application/octet-stream"}),url=URL.createObjectURL(blob),link=document.createElement("a");link.href=url;link.download=name;document.body.appendChild(link);try{link.click()}finally{link.remove();setTimeout(()=>URL.revokeObjectURL(url),60000)}}
async function downloadInstanceFile(path){const result=await fileCommand("download",path);saveDownloadedInstanceFile(result);toast("Download iniciado.")}
async function loadFiles(){if(!can("files.read"))return;const requestedPath=filePath;if(filePagePath!==requestedPath){filePagePath=requestedPath;filePageOffset=0;filePageSnapshot=null}const generation=++filePageGeneration;const label=$("file-page-label"),prev=$("file-page-prev"),next=$("file-page-next");if(label)label.textContent="Carregando arquivos…";if(prev)prev.disabled=true;if(next)next.disabled=true;$("file-body").replaceChildren();$("file-path").textContent=requestedPath==="."?"/":`/${requestedPath}`;$("file-up").disabled=requestedPath===".";let result;try{result=await fileCommand("list",requestedPath,null,{list_version:1,offset:filePageOffset,limit:FILE_PAGE_SIZE,filters:filePageFilters,...(Object.keys(filePageRanges).length?{range_filters:filePageRanges}:{}),snapshot:filePageSnapshot})}catch(error){if(filePath===requestedPath&&generation===filePageGeneration){$("file-body").replaceChildren();const tr=document.createElement("tr"),td=document.createElement("td");td.colSpan=3;td.textContent=`Falha ao listar arquivos: ${error.message}`;tr.append(td);$("file-body").append(tr);toast(`Não foi possível abrir /${requestedPath}: ${error.message}`);if(label)label.textContent="Falha ao carregar";return false}return;}if(filePath!==requestedPath||generation!==filePageGeneration)return;let entries=result.entries||result.files||[];let page=result.pagination;if(!page){const total=entries.length;const offset=Math.min(filePageOffset,total?Math.floor((total-1)/FILE_PAGE_SIZE)*FILE_PAGE_SIZE:0);entries=entries.slice(offset,offset+FILE_PAGE_SIZE);page={offset,total,previous_offset:offset?Math.max(0,offset-FILE_PAGE_SIZE):null,next_offset:offset+FILE_PAGE_SIZE<total?offset+FILE_PAGE_SIZE:null}}filePageOffset=page.offset;filePageSnapshot=page.snapshot??null;const filterWarning=$("file-filter-warning");if(filterWarning)filterWarning.textContent=Object.keys(filePageRanges).length&&page.ranges_applied!==true?"Agent sem suporte a intervalos: datas e tamanhos não foram filtrados.":!page.filters_applied&&(filePageFilters.query||filePageFilters.extension||filePageFilters.sort!=="name"||filePageFilters.kind!=="all")?"Agent sem suporte a filtros: listagem sem filtros.":page.snapshot_changed?"Diretório alterado: listagem reiniciada na primeira página.":"";if(label)label.textContent=page.total?`${page.offset+1}–${page.offset+entries.length} de ${page.total}`:"Pasta vazia";if(prev){prev.disabled=page.previous_offset==null;prev.onclick=()=>{filePageOffset=page.previous_offset;loadFiles()}}if(next){next.disabled=page.next_offset==null;next.onclick=()=>{filePageOffset=page.next_offset;loadFiles()}}$("file-path").textContent=filePath==="."?"/":`/${filePath}`;$("file-up").disabled=filePath===".";const body=$("file-body");body.replaceChildren();entries.forEach(item=>{const tr=document.createElement("tr"),name=document.createElement("td"),size=document.createElement("td"),actions=document.createElement("td"),itemPath=filePath==="."?item.name:`${filePath}/${item.name}`;name.textContent=item.name;size.textContent=item.directory?"—":fmtBytes(item.size);const open=document.createElement("button");open.className="btn";open.textContent=item.directory?"Abrir":"Visualizar";open.onclick=async()=>{if(item.directory){const previous=filePath;filePath=itemPath;if(await loadFiles()===false&&filePath===itemPath){filePath=previous;await loadFiles()}}else if(can("files.read")){const r=await fileCommand("read_text",itemPath);$("file-editor-path").textContent=itemPath;$("file-editor").value=r.content||"";$("file-editor-wrap").classList.remove("hidden")}};actions.append(open);if(!item.directory&&can("files.download")){const download=document.createElement("button");download.className="btn";download.textContent="Baixar";download.title="Baixar arquivo (limite de 16 MB)";download.onclick=async()=>{download.disabled=true;try{await downloadInstanceFile(itemPath)}catch(error){toast(`Não foi possível baixar ${item.name}: ${error.message}`)}finally{download.disabled=false}};actions.append(download)}if(!item.directory&&can("files.extract")&&/\\.(zip|tar|tar\\.gz|tgz)$/i.test(item.name)){const extract=document.createElement("button");extract.className="btn";extract.textContent="Descompactar";extract.onclick=async()=>{if(!confirm(`Descompactar ${item.name} nesta pasta? O conteúdo será validado pelo YARA-X antes de ser aplicado.`))return;try{const result=await fileCommand("extract",itemPath,filePath);toast(result.security_state==="clean"?"Arquivo descompactado e validado pelo YARA-X.":"Arquivo descompactado.");await loadFiles()}catch(error){toast(`Não foi possível descompactar: ${error.message}`)}};actions.append(extract)}if(can("files.delete")){const del=document.createElement("button");del.className="btn danger";del.textContent="Excluir";del.onclick=async()=>{if(confirm(`Excluir ${item.name}?`)){await fileCommand("delete",itemPath);loadFiles()}};actions.append(del)}tr.append(name,size,actions);body.append(tr)});const paintUsage=usage=>{if(filePath!==requestedPath)return;const usageLimit=usage.limit_bytes??overview?.storage?.limit_bytes,usageBytes=usage.usage_bytes??usage.used_bytes;$("files-storage-label").textContent=`${fmtBytes(usageBytes)} / ${fmtBytes(usageLimit)}`;let pct=knownNumber(usage.percent);const used=knownNumber(usageBytes),limit=knownNumber(usageLimit);if(pct===null&&used!==null&&limit!==null&&limit>0)pct=used/limit*100;setProgress($("files-storage-bar"),pct)};if(fileUsageSnapshot)paintUsage(fileUsageSnapshot);else{$("files-storage-label").textContent="Calculando uso do armazenamento…";setProgress($("files-storage-bar"),null)}void cachedFileUsage().then(paintUsage).catch(error=>{if(filePath===requestedPath)toast(`Não foi possível atualizar o consumo de disco: ${error.message}`)});return true}
async function saveFile(){await fileCommand("write_text",$("file-editor-path").textContent,null,{content:$("file-editor").value});toast("Arquivo salvo.");$("file-editor-wrap").classList.add("hidden")}
async function mkdir(){const name=String(prompt("Nome do novo diretório:")||"").trim();if(name){const target=filePath==="."?name:`${filePath}/${name}`;await fileCommand("mkdir",target);loadFiles()}}
async function upload(){const f=$("file-upload").files[0];if(!f)return;const b64=await new Promise((res,rej)=>{const r=new FileReader;r.onload=()=>res(String(r.result).split(",")[1]);r.onerror=rej;r.readAsDataURL(f)});await fileCommand("upload",filePath==="."?f.name:`${filePath}/${f.name}`,null,{content_base64:b64});toast("Upload concluído.");loadFiles()}
const contentSectionTypes={mods:"mod",plugins:"plugin",modpacks:"modpack",datapacks:"datapack",workshop:"workshop"};
const contentSectionCapabilities={mods:"mods",plugins:"plugins",modpacks:"modpacks",datapacks:"datapacks",workshop:"workshop"};
const contentLabels={mod:"Mod",plugin:"Plugin",modpack:"Modpack",datapack:"Datapack",workshop:"Workshop"};
function contentName(item){const m=item.metadata||{};return m.display_name||m.steam_workshop?.title||m.minecraft_provider?.title||item.content_id||"Conteúdo"}
function securityLabel(value){return {clean:"Limpo",unscanned:"Não escaneado",suspicious:"Suspeito",blocked:"Bloqueado",scan_failed:"Falha no scan"}[String(value||"")]||String(value||"desconhecido")}
const contentDrafts=new Map();
function contentDraftKey(item,field){return JSON.stringify([String(item.content_id),field])}
function bindContentDraft(item,field,input){const key=contentDraftKey(item,field);if(contentDrafts.has(key))input.value=contentDrafts.get(key).value;input.dataset.contentDraft="1";const remember=()=>contentDrafts.set(key,{value:input.value});input.addEventListener("input",remember);input.addEventListener("change",remember)}
function saveContentDraft(item,action,extra,fields){const captured=fields.map(field=>{const key=contentDraftKey(item,field);return [key,contentDrafts.get(key)]});return mutateContent(item,action,extra,()=>{for(const [key,entry] of captured)if(contentDrafts.get(key)===entry)contentDrafts.delete(key)})}
function contentDraftFocused(){const active=document.activeElement;return !!(active?.dataset?.contentDraft==="1"&&$("content-installed")?.contains(active))}
function refreshContentSecurityDuringEdit(){const box=$("content-installed");if(!box)return;const current=new Map(contentItems.map(item=>[String(item.content_id),item]));for(const card of box.querySelectorAll("[data-managed-content-id]")){const item=current.get(card.dataset.managedContentId);if(!item)continue;const security=card.querySelector("[data-live-content-security]"),reconcile=card.querySelector("[data-live-content-reconcile]"),scanning=contentIsScanning(item);card.classList.toggle("content-item-scanning",scanning);if(security){security.className=`content-badge ${scanning?"security-scanning":`security-${item.effective_security_state||item.security_state||"unscanned"}`}`;security.textContent=scanning?"Verificando segurança…":(contentRejectionLabel(item)||securityLabel(item.effective_security_state||item.security_state))}if(reconcile)reconcile.textContent=contentReconcileState(item)}}
function contentRejectionLabel(item){const state=contentSecurityState(item),r=item?.reconciliation;if(!r?.aligned||!["blocked","suspicious"].includes(state)||r.status!=="security_blocked"||(r.security_state&&r.security_state!==state))return null;const reason=String(r.last_error||"");if(reason==="YARA-X matched content")return "Detecção por regra YARA-X";if(["content scan target is a symbolic link","content scan target is not a regular file or directory","content scan tree contains a symbolic link","content scan tree cannot be inspected","content scan tree contains a non-regular file","content scan tree exceeds safety limits","unsafe managed scan root","unsafe directory in managed scan tree","cross-device managed scan entry","content scan tree contains an unapproved symbolic link","unsafe file name in managed scan list","managed alias or physical payload is unavailable"].includes(reason))return "Rejeição estrutural";return null}
function contentSecurityState(item){return String(item?.effective_security_state||item?.security_state||"unscanned").trim().toLowerCase()}
function contentReconcileState(item){return String(item?.reconciliation?.status||"pending").trim().toLowerCase()}
function contentIsScanning(item){const security=contentSecurityState(item),status=contentReconcileState(item);if(["failed","rollback_failed","rolled_back","security_blocked","security_scan_failed"].includes(status))return false;return security==="unscanned"||["pending","security_scanning","security_scan_pending"].includes(status)}
function contentNeedsLiveWatch(){return contentItems.some(item=>contentIsScanning(item)||contentBundlePending(item))}
function clearContentScanWatch(){if(contentScanTimer){clearTimeout(contentScanTimer);contentScanTimer=null}}
function notifyContentStateTransition(previous,next,item){if(!previous||previous===next)return;const [security,status]=next.split("|");if(security==="blocked"||security==="suspicious"||status==="security_blocked")toast(`${contentName(item)}: ${contentRejectionLabel(item)||"bloqueio de segurança sem classificação disponível"}.`);else if(security==="scan_failed"||status==="security_scan_failed")toast(`Falha ao verificar a segurança de ${contentName(item)}.`)}
function syncContentInstallLock(){const busy=!!contentInstallLock,search=$("content-search"),results=$("content-results");if(search)search.disabled=busy||!can("content.read");for(const id of ["content-upload-button","content-upload-url-button","content-type","content-query","content-provider","content-upload-id","content-upload-type","content-upload-file","content-upload-url","content-upload-cf-project","content-upload-cf-file","content-upload-loader-version"]){const control=$(id);if(!control)continue;if(busy){if(!control.disabled){control.disabled=true;control.dataset.installLockDisabled="1"}}else if(control.dataset.installLockDisabled==="1"){control.disabled=false;delete control.dataset.installLockDisabled}}const managed=$("content-installed");if(managed)managed.querySelectorAll(".content-item .actions button").forEach(button=>{if(button.textContent!=="Ver conteúdo"&&button.textContent!=="Ocultar conteúdo"){button.disabled=busy;button.title=busy?"Aguarde o resultado da instalação em andamento.":""}});if(results){results.querySelectorAll("button").forEach(button=>{button.disabled=busy||!can("content.install");button.title=busy?"Aguarde o resultado da instalação em andamento.":""});results.querySelectorAll(".content-result").forEach(row=>{row.classList.toggle("content-result-installing",busy&&row.dataset.contentId===contentInstallLock.contentId);row.querySelector(".content-install-status")?.classList.toggle("content-install-animating",busy&&row.dataset.contentId===contentInstallLock.contentId)})}}
function contentBundlePending(item){const summary=item?.bundle_summary,states=summary?.reconciliation_statuses||{};if(summary?.convergence_status==="pending")return true;if(summary?.convergence_status==="ready"||summary?.convergence_status==="failed")return false;const total=Number(summary?.child_count||0);const complete=Number(states.applied||0)+Number(states.failed||0)+Number(states.error||0)+Number(states.security_blocked||0)+Number(states.security_scan_failed||0);return total>complete}
function serverpackEvidenceLabel(summary){
 if(!summary||typeof summary!=="object")return "";
 if(summary.health_gate==="ready")return "Saúde operacional confirmada para a revisão instalada";
 if(summary.health_gate!=="blocked")return "";
 const physical={verified:"manifesto físico conferido",unverified:"manifesto físico divergente",stale:"observação física expirada",missing:"manifesto físico não atestado"}[summary.current_physical_observation]||"manifesto físico não atestado";
 const boot={observed:"inicialização observada (consultiva)",stale:"observação de inicialização expirada",missing:"inicialização não atestada"}[summary.current_boot_witness]||"inicialização não atestada";
 const policy={health_promotion_disabled:"promoção de saúde desabilitada",activation_hold_active:"hold operacional ativo"}[summary.health_reason]||"";
 return "Liberação bloqueada · "+physical+" · "+boot+(policy?" · "+policy:"");
}
function contentBundleFailed(item){if(item?.bundle_summary?.manifest_alignment==="drift"||item?.bundle_summary?.convergence_status==="failed")return true;const states=item?.bundle_summary?.reconciliation_statuses||{};return ["failed","error","security_blocked","security_scan_failed"].some(state=>Number(states[state]||0)>0)}
function checkContentInstallCompletion(items){if(!contentInstallLock||contentInstallLock.stage!=="processing")return;const match=(items||[]).find(item=>String(item.content_id||"")===contentInstallLock.contentId);if(!match)return;const status=contentReconcileState(match),security=contentSecurityState(match);const failed=["failed","error","security_blocked","security_scan_failed"].includes(status)||["blocked","suspicious","scan_failed"].includes(security)||contentBundleFailed(match);const blockedBoot=String(match.content_type||"")==="modpack"&&match.bundle_summary?.health_gate==="blocked";const succeeded=status==="applied"&&!contentBundlePending(match)&&!failed&&!blockedBoot;if(blockedBoot&&status==="applied"&&!failed){const feedback=$("content-results")?.querySelector?.(".content-install-status.content-install-animating");if(feedback)feedback.textContent="Arquivos aplicados. Liberação bloqueada até a atestação atual de inicialização e saúde do servidor.";return}if(succeeded||failed){const feedback=$("content-results")?.querySelector?.(".content-install-status.content-install-animating");contentInstallLock=null;syncContentInstallLock();if(feedback)feedback.textContent=succeeded?"Instalação concluída.":"Instalação não concluída. Verifique Conteúdo gerenciado e tente novamente."}}
function restoreContentInstallLock(items){if(contentInstallLock)return;const pending=(items||[]).find(item=>String(item.content_type||"")==="modpack"&&String(item.desired_state||"installed")==="installed"&&(["pending","security_scanning","security_scan_pending","installing","applying","processing"].includes(contentReconcileState(item))||(contentReconcileState(item)==="applied"&&contentBundlePending(item))));if(pending)contentInstallLock={contentId:String(pending.content_id),stage:"processing"}}
function applyContentItems(items,{render=true}={}){const next=Array.isArray(items)?items:[];const nextStates=new Map();next.forEach(item=>{const id=String(item.content_id||"");if(!id)return;const state=`${contentSecurityState(item)}|${contentReconcileState(item)}`;notifyContentStateTransition(contentStateById.get(id),state,item);nextStates.set(id,state)});contentItems=next;contentStateById=nextStates;checkContentInstallCompletion(next);restoreContentInstallLock(next);if(render&&contentViewActive()){if(contentDraftFocused())refreshContentSecurityDuringEdit();else renderInstalledContent();}syncContentInstallLock();scheduleContentScanWatch()}
function scheduleContentScanWatch(delay=2500){clearContentScanWatch();if(!contentViewActive()||!contentNeedsLiveWatch())return;contentScanTimer=setTimeout(async()=>{contentScanTimer=null;if(!contentViewActive()||!contentNeedsLiveWatch())return;try{await refreshInstalledContent()}catch(error){console.warn("Capivara content scan refresh failed",error)}finally{if(contentViewActive()&&contentNeedsLiveWatch())scheduleContentScanWatch(2500)}},Math.max(1000,delay))}
function providerOptions(type){return [...new Set((overview?.runtime_capabilities?.providers?.[type]||[]).map(String))]}
function effectiveContentSections(){const capabilities=overview?.runtime_capabilities||{};return [...new Set((overview?.content_sections||[]).map(String))].filter(section=>{const capability=contentSectionCapabilities[section];return Boolean(capability&&capabilities[capability]===true)})}
function searchableContentSections(sections=effectiveContentSections()){return sections.filter(section=>{const type=contentSectionTypes[section];return Boolean(type&&providerOptions(type).length)})}
function selectedContentType(){return $("content-type")?.value||""}
function refreshProviderOptions(){const select=$("content-provider"),type=selectedContentType();if(!select)return;select.replaceChildren();const providers=providerOptions(type),provider=type!=="workshop"&&providers.includes("modrinth")?"auto":providers[0]||"";if(provider)select.append(new Option(provider,provider));select.value=provider;const input=$("content-query");if(input)input.placeholder=type==="workshop"?"PublishedFileId ou URL oficial":"Buscar por nome do conteúdo";const search=$("content-search");if(search)search.disabled=!provider||!can("content.read")}
function contentViewActive(){return document.visibilityState==="visible"&&!!$("view-content")?.classList.contains("active")}
let contentStream=null,contentStreamHealthy=false,contentFallbackTimer=null;
function clearContentFallback(){if(contentFallbackTimer){clearTimeout(contentFallbackTimer);contentFallbackTimer=null}}
function scheduleContentFallback(delay=15000){clearContentFallback();contentFallbackTimer=setTimeout(async()=>{if(contentStreamHealthy||!contentViewActive())return;try{await refreshInstalledContent()}catch(error){console.warn("Capivara content fallback refresh failed",error)}finally{if(!contentStreamHealthy&&contentViewActive())scheduleContentFallback(15000)}},Math.max(1000,delay))}
function closeContentStream(){if(contentStream){contentStream.close();contentStream=null}contentStreamHealthy=false;clearContentFallback();clearContentScanWatch()}
function connectContentStream(){if(!iid||!can("content.read")||!contentViewActive()||contentStream)return;if(!("EventSource"in window)){scheduleContentFallback(1000);return}const url=`${api}/content/stream?instance_id=${encodeURIComponent(iid)}`;const source=new EventSource(url,{withCredentials:true});contentStream=source;source.addEventListener("ready",()=>{contentStreamHealthy=true;clearContentFallback()});source.addEventListener("content-state",event=>{try{const data=JSON.parse(event.data||"{}");applyContentItems(data.content);contentStreamHealthy=true;clearContentFallback()}catch(error){console.warn("Capivara content stream payload failed",error)}});source.onerror=()=>{contentStreamHealthy=false;if(contentViewActive())scheduleContentFallback(15000)}}
function setContentStreamActive(active){if(active&&document.visibilityState==="visible")connectContentStream();else closeContentStream()}
async function refreshInstalledContent(){if(!iid||contentRefreshBusy||!contentViewActive()||!can("content.read"))return;contentRefreshBusy=true;try{const data=await request(`${api}/content?instance_id=${encodeURIComponent(iid)}&_ts=${Date.now()}`,{cache:"no-store"});applyContentItems(data.content)}finally{contentRefreshBusy=false}}
async function loadContent(){if(!can("content.read"))return;const data=await request(`${api}/content?instance_id=${encodeURIComponent(iid)}`);applyContentItems(data.content,{render:false});renderContent();connectContentStream();scheduleContentScanWatch(1000)}
async function searchContent(){if(contentInstallLock){toast("Aguarde a conclusão da instalação atual.");return}const type=selectedContentType(),provider=$("content-provider")?.value||"",query=$("content-query")?.value.trim()||"";if(!type||!provider||!query){toast("Informe o conteúdo que deseja procurar.");return}const box=$("content-results");if(box)box.textContent="Buscando conteúdo compatível...";const params=new URLSearchParams({instance_id:iid,provider,content_type:type,q:query,limit:"20"});try{const data=await request(`${api}/content/search?${params}`);contentSearchResults=Array.isArray(data.results)?data.results:[];contentSearchFallback=data.fallback||null;renderSearchResults()}catch(error){contentSearchResults=[];contentSearchFallback=null;if(box){box.replaceChildren();const message=document.createElement("div");message.className="content-search-error";message.textContent=error.message||"Não foi possível consultar o provedor de conteúdo.";box.append(message)}throw error}}
function renderSearchResults(){const box=$("content-results");if(!box)return;box.replaceChildren();const partial=contentSearchFallback?.degraded===true;const note=partial?document.createElement("p"):null;if(note){note.className="content-search-error";note.textContent="Busca parcial: um dos catálogos está indisponível. Os resultados podem estar incompletos."}if(!contentSearchResults.length){if(contentInstallLock){const wait=document.createElement("p");wait.className="content-install-wait content-install-animating";wait.setAttribute("role","status");wait.setAttribute("aria-live","polite");wait.textContent="Instalação em andamento. Aguarde a confirmação do Agent; outras instalações estão temporariamente bloqueadas.";box.append(wait);return}box.textContent=contentSearchFallback?.automatic?"Nenhum conteúdo compatível com a versão e o loader atuais foi encontrado. Você também pode enviar um arquivo.":"Nenhum conteúdo compatível encontrado.";if(note)box.append(note);return}if(note)box.append(note);contentSearchResults.forEach(item=>{const row=document.createElement("article"),main=document.createElement("div"),body=document.createElement("div"),head=document.createElement("div"),title=document.createElement("strong"),origin=document.createElement("span"),author=document.createElement("small"),description=document.createElement("p"),meta=document.createElement("div"),typeBadge=document.createElement("span"),downloads=document.createElement("small"),button=document.createElement("button");row.className="content-result";row.dataset.contentId=String(item.content_id);main.className="content-result-main";body.className="content-result-body";head.className="content-result-heading";title.textContent=item.name||item.slug||item.project_id;origin.className="content-origin";origin.textContent=item.provider==="modrinth"?"Modrinth":item.provider==="curseforge"?"CurseForge":item.provider==="steam-workshop"?"Steam Workshop":String(item.provider||"Catálogo");head.append(title,origin);if(item.author){author.className="content-result-author";author.textContent=`por ${item.author}`}description.className="content-result-description";description.textContent=String(item.description||"").trim();typeBadge.className="content-badge";typeBadge.textContent=contentLabels[item.content_type]||item.content_type;meta.className="content-result-meta";meta.append(typeBadge);if(Number(item.downloads||0)){downloads.textContent=`↓ ${Number(item.downloads).toLocaleString("pt-BR")} downloads`;meta.append(downloads)}body.append(head);if(item.author)body.append(author);if(description.textContent)body.append(description);body.append(meta);if(item.icon_url){const icon=document.createElement("img");icon.className="content-result-icon";icon.src=contentIconUrl(item.icon_url);icon.alt="";icon.loading="lazy";icon.onerror=()=>icon.remove();main.append(icon)}main.append(body);button.className="btn primary";button.textContent="Instalar";button.disabled=!can("content.install");const feedback=document.createElement("small");feedback.className="content-install-status";feedback.setAttribute("role","status");feedback.setAttribute("aria-live","polite");button.onclick=()=>installDiscoveredContent(item,button,feedback);row.append(main,feedback,button);box.append(row)});syncContentInstallLock()}
async function installDiscoveredContent(item,button=null,feedback=null){
 if(contentUploadActive){toast("Aguarde o envio de conteúdo em andamento.");return}
 if(button?.disabled||contentInstallLock)return;
 contentInstallLock={contentId:String(item.content_id),stage:"submitting"};syncContentInstallLock();
 const originalLabel=button?.textContent||"Instalar";
 let accepted=false;
 if(button){button.disabled=true;button.textContent="Verificando…";button.setAttribute("aria-busy","true")}
 if(feedback){feedback.textContent="Validando compatibilidade e dependências…";feedback.classList.remove("content-search-error")}
 try{
  if(item.content_type==="modpack"&&["curseforge","modrinth"].includes(item.provider)){
   const query={instance_id:iid,provider:item.provider,project_id:item.project_ref,version_id:""};
   const data=await request(api+"/content/modpack/discover",{method:"POST",body:JSON.stringify(query)});
   const source=data.source||{};
   if(item.provider==="curseforge"){
    if(source.mode==="manual_required"){
     const fields=$("content-upload-serverpack-fields");
     $("content-upload-type").value="modpack";
     $("content-upload-id").value=item.name||item.content_id;
     $("content-upload-cf-project").value=source.project_id||"";
     $("content-upload-cf-file").value=source.serverpack_file_id||"";
     fields?.classList.remove("hidden");
     const link=document.createElement("a");
     link.href=source.official_page;
     link.target="_blank";link.rel="noopener noreferrer";
     link.textContent="Baixar Server Pack oficial para envio manual: "+(item.name||"modpack");
     const results=$("content-results");
     if(results)results.prepend(link);
     if(feedback)feedback.textContent=source.reason||"Download externo não autorizado. Envie o ZIP oficial manualmente.";
     if(!feedback)toast(source.reason||"Download externo não autorizado. Envie o ZIP oficial manualmente.");
     return;
    }
    if(source.mode==="serverpack_auto"){
     if(!confirm("Server Pack oficial encontrado: "+source.file_name+" ("+fmtBytes(source.size_bytes)+").\n\nDeseja baixar pelo CDN autorizado do CurseForge, validar o ZIP e preparar a importação? Faça backup e PARE a instância antes de confirmar."))return;
     // Infer the loader from the verified installer inside the official ZIP.
     // A manually entered version remains optional and is cross-checked when provided.
     const build=($("content-upload-loader-version")?.value||"").trim();
     contentUploadActive=true;
     setManagedUploadUi(true,0,"Baixando Server Pack do CDN oficial…");
     const saved=await request(api+"/content/modpack/serverpack/download",{method:"POST",body:JSON.stringify({...query,serverpack_file_id:source.serverpack_file_id})});
     const transfer=saved.transfer;
     if(!transfer?.transfer_id)throw new Error("O Controller não confirmou a transferência oficial.");
     contentUploadTransferId=transfer.transfer_id;
     setManagedUploadUi(true,100,"Download verificado; aguardando inspeção do Agent…");
     let current=null;
     for(let n=0;n<600;n++){
      await new Promise(resolve=>setTimeout(resolve,1000));
      current=(await request(api+"/content/upload/status?transfer_id="+encodeURIComponent(transfer.transfer_id))).transfer;
      if(current?.status==="completed")break;
      if(current?.status==="failed"||current?.status==="cancelled")throw new Error(current.last_error||"O Agent rejeitou o ZIP oficial.");
     }
     if(current?.status!=="completed")throw new Error("Aguardando conclusão da transferência pelo Agent; verifique o status antes de solicitar novamente.");
     const sourceFields={curseforge_project_id:source.project_id,curseforge_file_id:source.serverpack_file_id,loader_version:build};
     const metadata=await previewOfficialServerpack(transfer,item.content_id,"modpack",source.file_name,item.name||item.content_id,sourceFields);
     if(!confirm("Confirme que possui um backup válido antes de aplicar este pacote."))return;
     const done=await request(api+"/content/upload/finalize",{method:"POST",body:JSON.stringify({instance_id:iid,transfer_id:transfer.transfer_id,confirm_risk:true,content_id:item.content_id,content_type:"modpack",metadata})});
     accepted=true;contentInstallLock.stage="processing";
     if(feedback)feedback.textContent="Solicitação aceita. O Server Pack foi registrado para instalação; acompanhe o processamento.";
     toast(done.manifest_diff?"Server Pack registrado: "+bundleDiffText(done.manifest_diff):"Server Pack enviado para validação.");
     try{await loadContent()}catch(error){if(feedback)feedback.textContent="Solicitação aceita, mas não foi possível atualizar o painel. Atualize a página para acompanhar.";toast("Solicitação aceita. Atualize a página para acompanhar.");}
     return;
    }
    if(!confirm((source.reason||"Nenhum Server Pack oficial disponível.")+"\nDeseja tentar a instalação padrão de mods, respeitando possíveis restrições do CurseForge?")){if(feedback)feedback.textContent=source.reason||"Nenhum Server Pack oficial disponível.";return;}
   }else if(source.mode!=="managed_modrinth"){
    if(feedback)feedback.textContent=source.reason||"Nenhum arquivo .mrpack verificável disponível para este runtime.";
    if(!feedback)toast(source.reason||"Nenhum arquivo .mrpack verificável disponível para este runtime.");
    return;
   }
  }
  const artifact=item.provider==="steam-workshop"?{published_file_id:item.project_ref}:{project_id:item.project_ref};
  if(!confirm("Instalar este conteúdo? Confirme que possui um backup válido antes de prosseguir."))return;
  await request(api+"/content",{method:"POST",body:JSON.stringify({instance_id:iid,action:"install",confirm_risk:true,content_id:item.content_id,content_type:item.content_type,provider:item.provider,artifact,metadata:{display_name:item.name||item.slug||item.content_id}})});
  accepted=true;contentInstallLock.stage="processing";
  if(feedback)feedback.textContent="Solicitação aceita. Acompanhe o resultado em Conteúdo gerenciado.";
  toast("Instalação solicitada; acompanhe o processamento.");
  try{await loadContent()}catch(error){if(feedback)feedback.textContent="Solicitação aceita, mas não foi possível atualizar o painel. Atualize a página para acompanhar.";toast("Solicitação aceita. Atualize a página para acompanhar.");}
 }catch(error){if(feedback){feedback.classList.add("content-search-error");feedback.textContent="Não foi possível solicitar a instalação: "+String(error.message||"Falha desconhecida")};if(!feedback)toast(error.message||"Não foi possível solicitar a instalação.");}
 finally{
  if(button){button.removeAttribute("aria-busy");button.disabled=accepted||!can("content.install");button.textContent=accepted?"Solicitado":originalLabel}
  if(!accepted)contentInstallLock=null;syncContentInstallLock();
  contentUploadActive=false;contentUploadTransferId=null;setManagedUploadUi(false,0,"")
 }
}
async function mutateContent(item,action,extra={},onAccepted=null){if(contentInstallLock){toast("Aguarde a conclusão da instalação atual.");return false}if(!confirm("Confirme que possui um backup válido antes de alterar este conteúdo."))return false;try{await request(`${api}/content`,{method:"POST",body:JSON.stringify({instance_id:iid,content_id:item.content_id,action,...extra,confirm_risk:true})});onAccepted?.();toast(`Conteúdo: ${action} solicitado.`);await loadContent();return true}catch(error){toast(error.message||"Não foi possível concluir a operação de conteúdo.");return false}}
async function updateManagedContent(item){if(item.update?.preview_required!==true)return mutateContent(item,"update");try{const preview=await request(`${api}/content`,{method:"POST",body:JSON.stringify({instance_id:iid,content_id:item.content_id,action:"preview-update"})});if(!preview.changed){toast("O modpack já está na revisão mais recente compatível.");return false}const target=preview.target||{},message=[`Nova revisão disponível para ${contentName(item)}.`,target.provider_version_id?`Revisão: ${target.provider_version_id}`:null,target.minecraft_version?`Minecraft: ${target.minecraft_version}`:null,target.loader_id?`Loader: ${target.loader_id} ${target.loader_version||""}`:null,bundleDiffText(preview.manifest_diff),"A atualização será aplicada como uma revisão única do modpack e poderá ser revertida."].filter(Boolean).join("\n");if(!confirm(message))return false;return mutateContent(item,"update")}catch(error){toast(error.message||"Não foi possível analisar a atualização do modpack.");return false}}
function bundleDiffText(diff){const d=diff||{};return [`+${(d.added||[]).length} adicionados`,`−${(d.removed||[]).length} removidos`,`${(d.updated||[]).length} atualizados`,`${(d.unchanged||[]).length} inalterados`].join(" · ")}
function renderBundleDetails(panel,bundle){panel.replaceChildren();const header=document.createElement("div"),state=document.createElement("strong"),meta=document.createElement("small"),diff=document.createElement("div"),members=document.createElement("div"),history=document.createElement("small");state.textContent=bundle.bundle_state==="customized"?"Personalizado":"Gerenciado";meta.textContent=[`revisão ${bundle.current_revision||"—"}`,bundle.minecraft_version?`Minecraft ${bundle.minecraft_version}`:null,bundle.loader_id?[bundle.loader_id,bundle.loader_version].filter(Boolean).join(" "):null].filter(Boolean).join(" · ");header.append(state,meta);diff.className="muted";diff.textContent=bundle.previous_revision?`Diff da revisão anterior: ${bundleDiffText(bundle.diff_from_previous)}`:"Primeira revisão do bundle.";members.className="content-results";(bundle.members||[]).forEach(member=>{const row=document.createElement("div"),name=document.createElement("strong"),detail=document.createElement("small");row.className="row";name.textContent=member.content_id;detail.textContent=[contentLabels[member.content_type]||member.content_type,member.provider,member.version,member.activation_state,member.state==="customized"?"personalizado":"gerenciado"].filter(Boolean).join(" · ");row.append(name,detail);members.append(row)});if(!(bundle.members||[]).length)members.textContent="Nenhum componente declarado.";const revisions=(bundle.revisions||[]).map(r=>`r${r.revision}${r.provider_version_id?` · ${r.provider_version_id}`:""}`).join(" | ");history.className="muted";history.textContent=revisions?`Histórico: ${revisions}`:"Sem histórico de revisões.";panel.append(header,diff,members,history);if(bundle.bundle_state==="customized"&&(bundle.customization_reasons||[]).length){const warning=document.createElement("small");warning.className="muted";warning.textContent=`Desvios detectados: ${bundle.customization_reasons.map(v=>`${v.content_id}: ${v.reason}`).join(", ")}`;panel.append(warning)}}
async function toggleBundleDetails(item,card,button){let panel=card.querySelector(".modpack-details");if(panel&&!panel.classList.contains("hidden")){panel.classList.add("hidden");button.textContent="Ver conteúdo";return}if(!panel){panel=document.createElement("div");panel.className="modpack-details";card.append(panel)}panel.classList.remove("hidden");button.disabled=true;button.textContent="Carregando…";try{const params=new URLSearchParams({instance_id:iid,content_id:item.content_id});const data=await request(`${api}/content/bundle?${params}`);renderBundleDetails(panel,data.bundle||{});button.textContent="Ocultar conteúdo"}catch(error){panel.textContent=`Não foi possível carregar o bundle: ${error.message}`;button.textContent="Tentar novamente"}finally{button.disabled=false}}
function renderInstalledContent(){const box=$("content-installed");if(!box)return;box.replaceChildren();const visible=contentItems.filter(item=>String(item.desired_state||"installed")!=="absent");if(!visible.length){box.textContent="Nenhum conteúdo gerenciado instalado.";return}visible.forEach(item=>{const card=document.createElement("article"),head=document.createElement("div"),title=document.createElement("strong"),meta=document.createElement("small"),badges=document.createElement("div"),stateDetails=document.createElement("small"),actions=document.createElement("div"),security=document.createElement("span"),reconcile=document.createElement("span"),allowed=item.actions&&typeof item.actions==="object"?item.actions:{},reconciliation=item.reconciliation||{},status=String(reconciliation.status||"pending"),desiredActivation=String(item.activation_state||"enabled"),appliedVersion=reconciliation.installed_version||null,securityNotice=item.security_notice&&typeof item.security_notice==="object"?item.security_notice:null,lastError=String(reconciliation.last_error||"").trim().slice(0,500);card.className="content-item";card.dataset.managedContentId=String(item.content_id);security.dataset.liveContentSecurity="1";reconcile.dataset.liveContentReconcile="1";title.textContent=contentName(item);meta.textContent=[contentLabels[item.content_type]||item.content_type,item.provider,`versão desejada ${item.version||"latest"}`,appliedVersion?`versão aplicada ${appliedVersion}`:null,item.activation_config?.mode?`runtime ${item.activation_config.mode}`:null,`ordem ${Number(item.activation_order||0)}`].filter(Boolean).join(" · ");head.append(title,meta);const scanning=contentIsScanning(item);card.classList.toggle("content-item-scanning",scanning);security.className=`content-badge ${scanning?"security-scanning":`security-${item.effective_security_state||item.security_state||"unscanned"}`}`;security.textContent=scanning?"Verificando segurança…":(contentRejectionLabel(item)||securityLabel(item.effective_security_state||item.security_state));reconcile.className="content-badge";reconcile.textContent=status;badges.append(security,reconcile);if(item.bundle_summary){const bundle=document.createElement("span");bundle.className="content-badge";const active=Number(item.bundle_summary.installed_child_count??item.bundle_summary.child_count??0),absent=Number(item.bundle_summary.absent_child_count??0);bundle.textContent=`${active} ativos${absent?` · ${absent} removidos`:""}`;badges.append(bundle)}if(item.bundle_summary?.manifest_alignment==="drift"){const divergence=document.createElement("span");divergence.className="content-badge security-blocked";divergence.textContent="Manifesto divergente";badges.append(divergence)}stateDetails.className="muted content-reconciliation-details";stateDetails.textContent=`Desejado: ${desiredActivation==="enabled"?"ativado":"desativado"} · Aplicado: ${status==="applied"?"aplicado":status==="failed"?"falhou":status==="pending"?"pendente":status}`;if(item.content_type==="modpack"){const gate=serverpackEvidenceLabel(item.bundle_summary);if(gate)stateDetails.textContent+=" · "+gate;}if(securityNotice?.message)stateDetails.textContent+=` · Segurança: ${String(securityNotice.message).slice(0,500)}`;else if(lastError&&!scanning)stateDetails.textContent+=` · Erro: ${lastError}`;actions.className="actions";if(item.content_type==="modpack"){const details=document.createElement("button");details.className="btn";details.textContent="Ver conteúdo";details.onclick=()=>toggleBundleDetails(item,card,details);actions.append(details);if(overview?.content_policy?.external_upload_allowed&&can("content.install")){const uploadRevision=document.createElement("button");uploadRevision.className="btn";uploadRevision.textContent="Enviar nova revisão";uploadRevision.onclick=()=>{const id=$("content-upload-id"),type=$("content-upload-type"),file=$("content-upload-file");if(id)id.value=item.content_id;if(type)type.value="modpack";file?.focus();file?.scrollIntoView({behavior:"smooth",block:"center"});toast("Selecione o novo arquivo .zip ou .mrpack para registrar uma nova revisão deste modpack.")};actions.append(uploadRevision);const reuse=document.createElement("button");reuse.className="btn";reuse.textContent="Reutilizar ZIP enviado";reuse.title="Gerar nova prévia com uma transferência já concluída, sem reenviar o arquivo";reuse.onclick=()=>reuseCompletedServerpack(item);reuse.disabled=!!contentInstallLock;actions.append(reuse)}}if(allowed.disable||allowed.enable){const toggle=document.createElement("button"),action=allowed.disable?"disable":"enable";toggle.className="btn";toggle.textContent=action==="disable"?"Desativar":"Ativar";toggle.onclick=()=>mutateContent(item,action);actions.append(toggle)}if(allowed.update){const update=document.createElement("button");update.className="btn";update.textContent="Atualizar";update.onclick=()=>updateManagedContent(item);actions.append(update)}if(allowed.rollback){const rollback=document.createElement("button");rollback.className="btn";rollback.textContent="Reverter";rollback.onclick=()=>{if(confirm(`Reverter ${contentName(item)} para a revisão anterior?`))mutateContent(item,"rollback",{revision:item.update?.rollback_revision})};actions.append(rollback)}if(item.activation_config&&Array.isArray(item.activation_config.modes)&&can("content.install")){const mode=document.createElement("select"),saveMode=document.createElement("button"),activationPayload=()=>({mode:mode.value});item.activation_config.modes.forEach(option=>mode.append(new Option(option.label||option.value,option.value)));mode.value=item.activation_config.mode||item.activation_config.modes[0]?.value||"";mode.className="content-activation-mode";bindContentDraft(item,"mode",mode);actions.append(mode);if(item.activation_config.identifier_required){const identifier=document.createElement("input");identifier.type="text";identifier.maxLength=191;identifier.className="content-activation-identifier";identifier.placeholder=item.activation_config.identifier_label||"Identificador";identifier.value=item.activation_config.identifier||"";bindContentDraft(item,"identifier",identifier);saveMode.onclick=()=>saveContentDraft(item,"configure-activation",{mode:mode.value,identifier:identifier.value.trim()},["mode","identifier"]);actions.append(identifier)}else saveMode.onclick=()=>saveContentDraft(item,"configure-activation",activationPayload(),["mode"]);saveMode.className="btn";saveMode.textContent=item.activation_config.identifier_required?"Salvar ativação":"Salvar modo";actions.append(saveMode)}if(allowed.reorder){const order=document.createElement("input"),save=document.createElement("button");order.type="number";order.min="0";order.max="1000000";order.value=String(item.activation_order||0);order.className="content-order";bindContentDraft(item,"order",order);save.className="btn";save.textContent="Salvar ordem";save.onclick=()=>{if(order.value===""||!order.checkValidity()){toast("Informe uma ordem válida.");return}return saveContentDraft(item,"reorder",{activation_order:Number(order.value)},["order"])};actions.append(order,save)}if(allowed.remove){const remove=document.createElement("button");remove.className="btn danger";remove.textContent="Remover";remove.onclick=()=>{if(confirm(`Remover ${contentName(item)}?`))mutateContent(item,"remove")};actions.append(remove)}card.append(head,badges,stateDetails,actions);box.append(card)})}
function setManagedUploadUi(active,percent=0,message=""){contentUploadActive=active;const button=$("content-upload-button"),urlButton=$("content-upload-url-button"),url=$("content-upload-url"),wrap=$("content-upload-progress-wrap"),bar=$("content-upload-progress"),text=$("content-upload-progress-text"),id=$("content-upload-id"),type=$("content-upload-type"),file=$("content-upload-file");if(button){button.textContent=active?"Cancelar envio":"Enviar";button.classList.toggle("danger",active);button.classList.toggle("primary",!active);button.disabled=!active&&!type?.options?.length}if(urlButton)urlButton.disabled=active;if(url)url.disabled=active;if(id)id.disabled=active;if(type)type.disabled=active;if(file)file.disabled=active;if(wrap)wrap.classList.toggle("hidden",!active&&percent===0&&!message);if(bar)bar.value=Math.max(0,Math.min(100,Number(percent)||0));if(text)text.textContent=message||`${Math.round(Number(percent)||0)}%`}
const contentUploadOutcomeKey="capivara:upload-outcome:"+iid;
const contentUploadInflightKey="capivara:upload-inflight:"+iid;
function saveContentUploadInflight(transferId,filename,phase){
 if(!transferId)return;
 try{sessionStorage.setItem(contentUploadInflightKey,JSON.stringify({transfer_id:transferId,filename:String(filename||"").slice(0,255),phase,at:new Date().toISOString()}))}catch{}
}
function clearContentUploadInflight(transferId){
 try{
  const prior=JSON.parse(sessionStorage.getItem(contentUploadInflightKey)||"null");
  if(!transferId||prior?.transfer_id===transferId)sessionStorage.removeItem(contentUploadInflightKey);
 }catch{}
}
async function reconcileInterruptedContentUpload(){
 let pending=null;
 try{pending=JSON.parse(sessionStorage.getItem(contentUploadInflightKey)||"null")}catch{}
 if(!pending?.transfer_id||contentUploadActive)return;
 const transferId=String(pending.transfer_id);
 try{
  const result=await request(api+"/content/upload/status?transfer_id="+encodeURIComponent(transferId));
  const status=String(result.transfer?.status||"");
  if(status==="staging"&&pending.phase==="queued"){
   showContentUploadOutcome("pending","Transferência ainda em preparação no Controller. Aguarde e atualize para consultar o resultado.",transferId);
  }else if(status==="staging"){
   showContentUploadOutcome("failed","Envio interrompido antes da confirmação do Controller. Você pode descartar a transferência incompleta abaixo. Nenhum arquivo foi instalado.",transferId);
   const panel=$("content-upload-outcome");
   if(panel&&!panel.querySelector("button")){
    const discard=document.createElement("button");
    discard.type="button";discard.className="btn danger";discard.textContent="Descartar envio incompleto";
    discard.onclick=async()=>{
     discard.disabled=true;
     try{
      const latest=await request(api+"/content/upload/status?transfer_id="+encodeURIComponent(transferId));
      if(latest.transfer?.status!=="staging")throw new Error("O estado da transferência mudou. Atualize para conferir.");
      await request(api+"/content/upload/cancel",{method:"POST",body:JSON.stringify({instance_id:iid,transfer_id:transferId})});
      clearContentUploadInflight(transferId);
      showContentUploadOutcome("failed","Upload incompleto cancelado. O arquivo temporário foi marcado para exclusão.",transferId);
     }catch(error){discard.disabled=false;showContentUploadOutcome("failed","Não foi possível descartar: "+error.message,transferId);panel.append(discard)}
    };
    panel.append(discard);
   }
  }else{
   clearContentUploadInflight(transferId);
   if(status==="failed"||status==="cancelled"||status==="expired")showContentUploadOutcome("failed",result.transfer?.last_error||"Transferência encerrada: "+status,transferId);
   else showContentUploadOutcome("pending","Transferência "+status+"; consulte Conteúdo gerenciado. O upload não significa instalação concluída.",transferId);
  }
 }catch(error){showContentUploadOutcome("pending","Não foi possível consultar o upload anterior. A operação não será repetida automaticamente: "+error.message,transferId)}
}

function showContentUploadOutcome(status,message,transferId=""){
 const outcome={status:String(status),message:String(message||"").slice(0,500),transfer_id:String(transferId||"").slice(0,100),at:new Date().toISOString()};
 try{sessionStorage.setItem(contentUploadOutcomeKey,JSON.stringify(outcome))}catch{}
 renderContentUploadOutcome(outcome);
}
function renderContentUploadOutcome(outcome=null){
 const panel=$("content-upload-outcome");if(!panel)return;
 if(!outcome){try{outcome=JSON.parse(sessionStorage.getItem(contentUploadOutcomeKey)||"null")}catch{}}
 if(!outcome||!["pending","accepted","failed","preview_only"].includes(outcome.status)){panel.hidden=true;panel.textContent="";return}
 panel.hidden=false;panel.className="content-upload-outcome content-upload-outcome-"+outcome.status;
 const label=outcome.status==="accepted"?"Solicitação de conteúdo registrada":outcome.status==="failed"?"Envio ou validação não concluído":outcome.status==="preview_only"?"ZIP validado: prévia de migração, sem instalação":"Transferência em andamento";
 const date=outcome.at&&!Number.isNaN(Date.parse(outcome.at))?new Date(outcome.at).toLocaleString("pt-BR"):"";
 panel.textContent=[label,outcome.message,outcome.transfer_id?"Transferência: "+outcome.transfer_id:"",date?"Registrado: "+date:""].filter(Boolean).join("\n");
}
function uploadFileWithProgress(url,file,onProgress){return new Promise((resolve,reject)=>{const xhr=new XMLHttpRequest();contentUploadXhr=xhr;xhr.open("PUT",url,true);xhr.withCredentials=true;xhr.setRequestHeader("Accept","application/json");xhr.setRequestHeader("X-Capivara-Auth-Area","customer");xhr.setRequestHeader("Content-Type","application/octet-stream");xhr.upload.onprogress=event=>{if(event.lengthComputable&&typeof onProgress==="function")onProgress(event.loaded,event.total)};xhr.onload=()=>{contentUploadXhr=null;let data={};try{data=JSON.parse(xhr.responseText||"{}")}catch{}if(xhr.status>=200&&xhr.status<300)resolve(data);else reject(new Error(data.message||data.error||`HTTP ${xhr.status}`))};xhr.onerror=()=>{contentUploadXhr=null;reject(new Error("Falha de rede durante o upload."))};xhr.onabort=()=>{contentUploadXhr=null;reject(new Error("Upload cancelado."))};xhr.send(file)})}
async function cancelManagedContentUpload(){if(!contentUploadActive)return;contentUploadCancelled=true;const transferId=contentUploadTransferId;setManagedUploadUi(true,$("content-upload-progress")?.value||0,"Cancelando envio…");if(contentUploadXhr)contentUploadXhr.abort();if(transferId){try{await request(`${api}/content/upload/cancel`,{method:"POST",body:JSON.stringify({instance_id:iid,transfer_id:transferId})})}catch(error){if(!String(error.message||"").includes("already completed"))toast(`Não foi possível cancelar no servidor: ${error.message}`)}}}
function normalizeContentId(value){return String(value||"").trim().normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase().replace(/[^a-z0-9._:-]+/g,"-").replace(/^-+|-+$/g,"").slice(0,191)}
function updateServerpackFields(){const box=$("content-upload-serverpack-fields"),type=$("content-upload-type")?.value||"",file=$("content-upload-file")?.files?.[0]?.name||"",url=$("content-upload-url")?.value||"";const isZip=type==="modpack"&&(/\.zip$/i.test(file)||/\.zip(?:[?#]|$)/i.test(url));box?.classList.toggle("hidden",!isZip)}
async function previewOfficialServerpack(transfer,contentId,type,name,displayName,sourceFields=null){
 const metadata={display_name:displayName};
 if(type!=="modpack"||!/\.zip$/i.test(String(name||"")))return metadata;
 const projectId=sourceFields?.curseforge_project_id??$("content-upload-cf-project")?.value.trim(),fileId=sourceFields?.curseforge_file_id??$("content-upload-cf-file")?.value.trim(),build=sourceFields?.loader_version??$("content-upload-loader-version")?.value.trim();
 const official=/^\d+$/.test(projectId||"")&&/^\d+$/.test(fileId||"");
 metadata.serverpack=official?{format:"official-serverpack-v1",curseforge_project_id:projectId,curseforge_file_id:fileId,loader_version:build}:{format:"uploaded-serverpack-v1",loader_version:build};
 setManagedUploadUi(true,100,"Conferindo ZIP, integridade e versão do NeoForge…");
 const previewRequest={instance_id:iid,transfer_id:transfer.transfer_id,content_id:contentId,content_type:type,metadata};
 const answer=await request(`${api}/content/upload/preview`,{method:"POST",body:JSON.stringify(previewRequest)});
 const preview=answer.serverpack||{};
 if(preview.kind!=="CapivaraServerPackPreview"||!preview.requires_stopped_instance)throw new Error("A prévia do Server Pack é inválida.");
 const plan=preview.update_plan||{};
 if(plan.operation==="staged_loader_migration_preview"){
  const changes=plan.manifest_diff?bundleDiffText(plan.manifest_diff):"";
  const attested=await request(`${api}/content/upload/migration/revalidate`,{method:"POST",body:JSON.stringify({...previewRequest,migration_plan_sha256:plan.migration_plan_sha256})});
  const evidence=attested.migration||{};
  if(evidence.valid!==true||evidence.install_allowed!==false||evidence.migration_plan_sha256!==plan.migration_plan_sha256)throw new Error("A revalidação da migração não confirmou a mesma prévia. Envie o ZIP novamente.");
  const message="ZIP validado e PRÉVIA REVALIDADA.\n"+
   "NeoForge instalado: "+plan.from_loader_version+"\n"+
   "NeoForge exigido: "+plan.target_loader_version+"\n"+changes+"\n"+
   "A instalação NÃO foi autorizada. Fingerprint: "+plan.migration_plan_sha256+"\nA migração conjunta exige backup verificado; o mundo e o modpack atual permanecem intactos até o provisionamento ser aceito.";
  if(evidence.provisioning_migration_available===true){
   const mode=String(evidence.migration_execution_mode||"");
   if(!["homologation","production"].includes(mode))throw new Error("O Controller retornou um modo de migração inválido.");
   const production=mode==="production";
   const warning=production
    ?"MIGRAÇÃO EM PRODUÇÃO: esta operação irá parar temporariamente o servidor, criar e verificar backup, migrar o runtime e iniciar uma verificação de readiness antes do commit. Deseja enfileirar agora?"
    :"AMBIENTE DE HOMOLOGAÇÃO: deseja enfileirar a migração transacional agora?";
   const approved=confirm(message+"\n\n"+warning);
   if(approved){
    setManagedUploadUi(true,100,production?"Enfileirando migração transacional…":"Enfileirando migração transacional de homologação…");
    const queued=await request(`${api}/content/upload/migration/enqueue`,{method:"POST",body:JSON.stringify({...previewRequest,confirm_risk:true,migration_plan_sha256:plan.migration_plan_sha256})});
    const migration=queued.migration||{};
    if(migration.accepted!==true||migration.execution_mode!==mode||migration.migration?.migration_plan_sha256!==plan.migration_plan_sha256)throw new Error("O Controller não confirmou o mesmo plano e modo de migração enfileirados.");
    if(production&&migration.production_authorized!==true)throw new Error("O Controller não confirmou autorização do gate de produção.");
    if(!production&&migration.homologation_only!==true)throw new Error("O Controller não confirmou o gate de homologação.");
    const queuedMessage=(production?"Migração transacional enfileirada.":"Migração transacional de homologação enfileirada.")+"\n"+
     "Provisionamento: "+(migration.provisioning_id||"—")+"\n"+
     "NeoForge: "+plan.from_loader_version+" → "+plan.target_loader_version+"\n"+
     "A nova revisão do modpack continuará PENDENTE até o Agent concluir e o Controller publicar atomicamente.";
    showContentUploadOutcome("accepted",queuedMessage,transfer.transfer_id);
    toast(production?"Migração enfileirada; acompanhe o provisionamento.":"Migração de homologação enfileirada; acompanhe o provisionamento.");
    const notice=new Error(queuedMessage);notice.previewOnly=true;notice.migrationQueued=true;throw notice;
   }
  }
  showContentUploadOutcome("preview_only",message,transfer.transfer_id);
  const notice=new Error(message);notice.previewOnly=true;throw notice;
 }
 if(plan.operation==="unchanged")throw new Error("Esta versão do Server Pack já está instalada. Nenhuma reinstalação será iniciada.");
 if(!["install","update"].includes(plan.operation)||!Number.isInteger(plan.previous_revision)||plan.previous_revision<0)throw new Error("A prévia não confirmou uma revisão segura de instalação.");
 const changes=plan.manifest_diff?bundleDiffText(plan.manifest_diff):"";
 const intro=`Server Pack: ${preview.source?.file_name||name}\nMinecraft ${preview.minecraft_version} · ${preview.loader_id} ${preview.loader_version}\nMods do servidor: ${preview.mod_count} · Configurações no ZIP: ${(preview.override_dirs||[]).join(", ")||"nenhuma"}\nScripts ignorados: ${(preview.ignored_launchers||[]).length}\nSHA256: ${preview.archive_sha256}`;
 const safety=plan.operation==="update"
   ?"ATUALIZAÇÃO INCREMENTAL (revisão atual "+plan.previous_revision+")\n"+changes+"\nO mundo, os dados e as configurações existentes permanecerão preservados. Configurações novas do ZIP NÃO substituirão as personalizadas. Faça um backup ANTES da atualização."
   :"PRIMEIRA INSTALAÇÃO: os arquivos serão gerenciados pelo Capivara; nenhuma reinstalação do Minecraft será iniciada.";
 if(!confirm(intro+"\n\n"+safety+"\n\nConfirme que a instância está PARADA"+(plan.operation==="update"?", o backup foi concluído":"")+" e deseja prosseguir."))throw new Error("Importação não confirmada.");
 metadata.serverpack.expected_revision=plan.previous_revision;
 if(plan.operation==="update")metadata.serverpack.backup_confirmed=true;
 return metadata
}
async function reuseCompletedServerpack(item){
 if(contentUploadActive||contentInstallLock){toast("Há uma operação de conteúdo em andamento.");return}
 const prior=(()=>{try{return JSON.parse(sessionStorage.getItem(contentUploadOutcomeKey)||"null")}catch{return null}})();
 const suggested=String(prior?.transfer_id||"");
 const id=prompt("Informe o ID da transferência concluída do ZIP do Server Pack:",suggested);
 if(id===null)return;
 const transferId=id.trim();
 if(!/^transfer-[a-zA-Z0-9_-]{8,100}$/.test(transferId)){toast("Identificador de transferência inválido.");return}
 const contentId=String(item.content_id||"");
 if(!contentId){toast("Conteúdo gerenciado sem identificador.");return}
 try{
  const response=await request(api+"/content/upload/status?transfer_id="+encodeURIComponent(transferId));
  const transfer=response.transfer||{};
  if(transfer.transfer_id!==transferId||transfer.instance_id!==iid||transfer.status!=="completed"||!/\.zip$/i.test(String(transfer.filename||"")))throw new Error("A transferência não pertence a esta instância, não está concluída ou não é um ZIP.");
  await previewOfficialServerpack(transfer,contentId,"modpack",transfer.filename,contentName(item));
 }catch(error){
  if(error.previewOnly){if(!error.migrationQueued)toast("Prévia concluída; nenhuma instalação foi iniciada.");return}
  toast("Não foi possível reutilizar o arquivo: "+error.message);
 }
}
async function uploadManagedContent(){if(contentInstallLock){toast("Aguarde a conclusão da instalação atual.");return}if(contentUploadActive)return cancelManagedContentUpload();const file=$("content-upload-file")?.files?.[0],rawContentId=$("content-upload-id")?.value.trim(),type=$("content-upload-type")?.value,contentId=normalizeContentId(rawContentId);if(!file||!rawContentId||!type){toast("Informe arquivo, identificador e tipo.");return}if(!contentId){toast("Use um identificador com letras ou números.");return}contentUploadCancelled=false;contentUploadTransferId=null;setManagedUploadUi(true,0,`Preparando ${file.name}…`);try{const result=await request(`${api}/content/upload`,{method:"POST",body:JSON.stringify({instance_id:iid,filename:file.name})});const transfer=result.transfer||{};contentUploadTransferId=transfer.transfer_id;saveContentUploadInflight(transfer.transfer_id,file.name,"uploading");showContentUploadOutcome("pending","Transferência criada; enviando o arquivo ao Controller. A instalação ainda não começou.",transfer.transfer_id);if(contentUploadCancelled){await cancelManagedContentUpload();throw new Error("Upload cancelado.")}await uploadFileWithProgress(`${api}/content/upload?transfer_id=${encodeURIComponent(transfer.transfer_id)}`,file,(loaded,total)=>{const percent=total>0?loaded/total*100:0;setManagedUploadUi(true,percent,`Enviando… ${Math.round(percent)}% · ${fmtBytes(loaded)} de ${fmtBytes(total)}`)});if(contentUploadCancelled)throw new Error("Upload cancelado.");saveContentUploadInflight(transfer.transfer_id,file.name,"queued");setManagedUploadUi(true,100,"100% · enviado ao Controller; aguardando confirmação do Agent…");let current=null;for(let attempt=0;attempt<600;attempt++){if(contentUploadCancelled)throw new Error("Upload cancelado.");await new Promise(resolve=>setTimeout(resolve,500));current=(await request(`${api}/content/upload/status?transfer_id=${encodeURIComponent(transfer.transfer_id)}`)).transfer;if(current?.status==="completed")break;if(current?.status==="cancelled")throw new Error("Upload cancelado.");if(current?.status==="failed")throw new Error(current.last_error||"Falha no upload")}if(current?.status!=="completed")throw new Error("Upload ainda está em processamento");setManagedUploadUi(true,100,"Validando conteúdo…");showContentUploadOutcome("pending","Transferência concluída pelo Agent. Conferindo pacote e aguardando registro do conteúdo.",transfer.transfer_id);if(!confirm("Confirme que possui um backup válido antes de aplicar este conteúdo."))return;const finalized=await request(`${api}/content/upload/finalize`,{method:"POST",body:JSON.stringify({instance_id:iid,transfer_id:transfer.transfer_id,confirm_risk:true,content_id:contentId,content_type:type,activation_state:"enabled",metadata:await previewOfficialServerpack(transfer,contentId,type,file.name,rawContentId)})});if(type==="modpack"&&finalized.manifest_diff){toast(`Nova revisão do modpack registrada: ${bundleDiffText(finalized.manifest_diff)}`)}else toast("Conteúdo enviado para validação e scan.");showContentUploadOutcome("accepted","A solicitação foi registrada pelo Controller. A instalação ainda depende da validação e aplicação pelo Agent.",transfer.transfer_id);clearContentUploadInflight(transfer.transfer_id);contentUploadTransferId=null;await loadContent()}catch(error){if(error.previewOnly){clearContentUploadInflight(contentUploadTransferId);return}showContentUploadOutcome("failed",error.message||"Falha durante o envio ou validação.",contentUploadTransferId);if(contentUploadCancelled)clearContentUploadInflight(contentUploadTransferId);throw error}finally{contentUploadXhr=null;contentUploadTransferId=null;contentUploadCancelled=false;setManagedUploadUi(false,0,"")}}
async function importManagedContentUrl(){if(contentInstallLock){toast("Aguarde a conclusão da instalação atual.");return}if(contentUploadActive)return;const rawContentId=$("content-upload-id")?.value.trim(),type=$("content-upload-type")?.value,url=$("content-upload-url")?.value.trim(),contentId=normalizeContentId(rawContentId);if(!rawContentId||!type||!url){toast("Informe identificador, tipo e URL HTTPS.");return}if(!contentId){toast("Use um identificador com letras ou números.");return}contentUploadActive=true;setManagedUploadUi(true,0,"Baixando arquivo externo para staging…");try{const created=await request(`${api}/content/upload/url`,{method:"POST",body:JSON.stringify({instance_id:iid,url})});const transfer=created.transfer||{};contentUploadTransferId=transfer.transfer_id;saveContentUploadInflight(transfer.transfer_id,transfer.filename,"queued");showContentUploadOutcome("pending","Importação externa solicitada; aguardando Agent.",transfer.transfer_id);let current=null;for(let attempt=0;attempt<1200;attempt++){await new Promise(resolve=>setTimeout(resolve,500));current=(await request(`${api}/content/upload/status?transfer_id=${encodeURIComponent(transfer.transfer_id)}`)).transfer;if(current?.status==="completed")break;if(current?.status==="failed"||current?.status==="cancelled")throw new Error(current.last_error||"Falha na importação externa")}if(current?.status!=="completed")throw new Error("Importação externa ainda está em processamento");setManagedUploadUi(true,100,"Validando conteúdo importado…");if(!confirm("Confirme que possui um backup válido antes de aplicar este conteúdo."))return;const finalized=await request(`${api}/content/upload/finalize`,{method:"POST",body:JSON.stringify({instance_id:iid,transfer_id:transfer.transfer_id,confirm_risk:true,content_id:contentId,content_type:type,activation_state:"enabled",metadata:{...await previewOfficialServerpack(transfer,contentId,type,transfer.filename,rawContentId),source_url:url}})});if(type==="modpack"&&finalized.manifest_diff)toast(`Nova revisão do modpack registrada: ${bundleDiffText(finalized.manifest_diff)}`);else toast("Conteúdo externo importado e enviado para validação.");showContentUploadOutcome("accepted","Solicitação de importação registrada; acompanhe Conteúdo gerenciado.",transfer.transfer_id);clearContentUploadInflight(transfer.transfer_id);await loadContent()}catch(error){if(error.previewOnly){clearContentUploadInflight(contentUploadTransferId);return}showContentUploadOutcome("failed",error.message||"Falha durante a importação externa.",contentUploadTransferId);throw error}finally{contentUploadTransferId=null;contentUploadActive=false;setManagedUploadUi(false,0,"")}}
function renderContent(){const box=$("content-body");if(!box)return;box.replaceChildren();const sections=effectiveContentSections();if(!sections.length){box.textContent="Este runtime/contrato não permite conteúdo gerenciado.";return}const searchable=searchableContentSections(sections);if(searchable.length){const searchCard=document.createElement("article"),searchTitle=document.createElement("h2"),controls=document.createElement("div"),type=document.createElement("select"),provider=document.createElement("select"),query=document.createElement("input"),search=document.createElement("button"),results=document.createElement("div");searchCard.className="card content-manager";searchTitle.textContent="Adicionar conteúdo";controls.className="content-controls";type.id="content-type";type.append(new Option("Selecione o tipo…",""));searchable.forEach(section=>{const value=contentSectionTypes[section];if(value)type.append(new Option(contentLabels[value]||value,value))});type.value="";provider.id="content-provider";query.id="content-query";search.id="content-search";search.className="btn primary";search.textContent="Buscar";results.id="content-results";results.className="content-results";type.onchange=()=>{contentSearchResults=[];refreshProviderOptions();renderSearchResults()};search.onclick=()=>searchContent().catch(error=>toast(error.message));query.onkeydown=event=>{if(event.key==="Enter"){event.preventDefault();searchContent().catch(error=>toast(error.message))}};provider.id="content-provider";provider.className="hidden";controls.append(type,query,search,provider);searchCard.append(searchTitle,controls,results);box.append(searchCard);refreshProviderOptions();renderSearchResults()}const uploadOnly=sections.filter(section=>{const value=contentSectionTypes[section];return ["mod","plugin","datapack"].includes(value)&&!providerOptions(value).length});if(uploadOnly.length&&overview?.content_policy?.external_upload_allowed&&can("content.install")){const note=document.createElement("p");note.className="muted";note.textContent=uploadOnly.map(section=>contentLabels[contentSectionTypes[section]]||section).join(", ")+": catálogo de busca indisponível neste runtime; use o envio de arquivo.";box.append(note)}if(overview?.content_policy?.external_upload_allowed&&can("content.install")){const uploadCard=document.createElement("article"),title=document.createElement("h2"),form=document.createElement("div"),id=document.createElement("input"),uploadType=document.createElement("select"),file=document.createElement("input"),button=document.createElement("button"),url=document.createElement("input"),urlButton=document.createElement("button"),progressWrap=document.createElement("div"),progress=document.createElement("progress"),progressText=document.createElement("small");uploadCard.className="card";title.textContent="Enviar arquivo";form.className="content-controls";id.id="content-upload-id";id.placeholder="Nome ou identificador do conteúdo";id.onblur=()=>{const normalized=normalizeContentId(id.value);if(id.value.trim()&&normalized&&normalized!==id.value.trim())id.title=`ID interno: ${normalized}`};uploadType.id="content-upload-type";sections.map(section=>contentSectionTypes[section]).filter(value=>["mod","plugin","datapack","modpack"].includes(value)).forEach(value=>uploadType.append(new Option(contentLabels[value],value)));file.id="content-upload-file";file.type="file";file.accept=".jar,.mrpack,.zip,.tar,.gz,.tgz";button.id="content-upload-button";button.className="btn primary";button.textContent="Enviar";button.disabled=!uploadType.options.length;button.onclick=()=>uploadManagedContent().catch(error=>toast(error.message));url.id="content-upload-url";url.type="url";url.placeholder="URL HTTPS de .mrpack/.zip";urlButton.id="content-upload-url-button";urlButton.className="btn";urlButton.textContent="Importar URL";urlButton.onclick=()=>importManagedContentUrl().catch(error=>toast(error.message));progressWrap.id="content-upload-progress-wrap";progressWrap.className="content-upload-progress hidden";progress.id="content-upload-progress";progress.className="progress";progress.max=100;progress.value=0;progressText.id="content-upload-progress-text";progressText.textContent="0%";progressWrap.append(progress,progressText);const serverFields=document.createElement("div"),cfProject=document.createElement("input"),cfFile=document.createElement("input"),build=document.createElement("input"),serverNote=document.createElement("small");
serverFields.id="content-upload-serverpack-fields";serverFields.className="content-controls hidden";
cfProject.id="content-upload-cf-project";cfProject.placeholder="CurseForge: ID do projeto (ex.: 1148445)";cfProject.inputMode="numeric";
cfFile.id="content-upload-cf-file";cfFile.placeholder="CurseForge: ID do ZIP oficial (ex.: 8916964)";cfFile.inputMode="numeric";
build.id="content-upload-loader-version";build.placeholder="NeoForge (opcional se o ZIP incluir instalador oficial)";
serverNote.className="muted";serverNote.textContent="ZIP de servidor: IDs do CurseForge são opcionais. Sem eles, Minecraft e NeoForge devem ser comprovados pelo próprio ZIP. Scripts de inicialização nunca serão executados.";
serverFields.append(cfProject,cfFile,build,serverNote);
uploadType.onchange=updateServerpackFields;file.onchange=updateServerpackFields;url.oninput=updateServerpackFields;
form.append(id,uploadType,file,button,url,urlButton);const outcome=document.createElement("div");outcome.id="content-upload-outcome";outcome.hidden=true;outcome.setAttribute("role","status");outcome.setAttribute("aria-live","polite");uploadCard.append(title,form,serverFields,progressWrap,outcome);updateServerpackFields();box.append(uploadCard);renderContentUploadOutcome();reconcileInterruptedContentUpload().catch(console.warn);if(contentUploadActive)setManagedUploadUi(true,0,"Upload em andamento…")}const installedCard=document.createElement("article"),installedTitle=document.createElement("h2"),installed=document.createElement("div");installedCard.className="card";installedTitle.textContent="Conteúdo gerenciado";installed.id="content-installed";installed.className="content-installed";installedCard.append(installedTitle,installed);box.append(installedCard);renderInstalledContent();syncContentInstallLock()}
function fillTimeSelects(hourId,minuteId,value="04:00"){const hour=$(hourId),minute=$(minuteId),parts=String(value||"04:00").split(":");if(!hour.options.length)for(let i=0;i<24;i++)hour.append(new Option(String(i).padStart(2,"0"),String(i).padStart(2,"0")));if(!minute.options.length)for(let i=0;i<60;i++)minute.append(new Option(String(i).padStart(2,"0"),String(i).padStart(2,"0")));hour.value=parts[0]||"04";minute.value=parts[1]||"00"}function selectedTime(hourId,minuteId){return `${$(hourId).value}:${$(minuteId).value}`}
async function loadBackups(){
 if(!can("backup.read"))return;
 const [response,policy]=await Promise.all([
  request(`${api}/backups?instance_id=${encodeURIComponent(iid)}`),
  request(`${api}/backup-policy?instance_id=${encodeURIComponent(iid)}`)
 ]);
 const time=$("backup-time");
 if(time)time.value=policy.schedule_time||"04:00";
 else fillTimeSelects("backup-hour","backup-minute",policy.schedule_time||"04:00");
 $("backup-zone").value=policy.schedule_timezone||"UTC";
 $("backup-enabled").checked=policy.enabled!==false;
 if($("backup-retention"))$("backup-retention").value=policy.retention_mode||"";
 $("backup-save").disabled=!can("backup.create");
 $("backup-create").disabled=!can("backup.create");
 const list=$("backup-list");list.replaceChildren();
 const retention=policy.retention_status||{};
 if(retention.last_completed_at||retention.protected_until){
  const timing=document.createElement("p");timing.className="muted";
  const last=retention.last_completed_at?new Date(retention.last_completed_at).toLocaleString("pt-BR"):"indisponível";
  const until=retention.protected_until?new Date(retention.protected_until).toLocaleString("pt-BR"):null;
  timing.textContent=`Último backup automático registrado: ${last}${until?` · Protegido até ${until}`:""}`;
  list.append(timing);
 }
 const jobs=response.jobs||[];
 const physical=response.physical_catalog||{};
 const catalogReady=physical.status==="ok"&&Array.isArray(physical.files);
 const checked=Date.parse(physical.checked_at||"");
 const fresh=catalogReady&&Number.isFinite(checked)&&Math.abs(Date.now()-checked)<5*60*1000;
 const busy=jobs.some(x=>x.status==="running"&&["create","restore","delete"].includes(x.action));
 const note=document.createElement("p");note.className="muted";
 note.textContent=catalogReady
  ?`Arquivos físicos: ${physical.total_files??physical.files.length} · ${fmtBytes(physical.total_bytes)}. Integridade não verificada nesta listagem.`
  :"Inventário físico indisponível no Agent. Os registros abaixo não comprovam que o arquivo ainda existe.";
 list.append(note);
 if(catalogReady){
  if(!fresh){
   const stale=document.createElement("p");stale.className="muted";
   stale.textContent="Inventário desatualizado: a exclusão só será habilitada após novo heartbeat do Agent.";
   list.append(stale);
  }
  if(physical.truncated){
   const partial=document.createElement("p");partial.className="muted";
   partial.textContent="Exibindo apenas os primeiros arquivos; o inventário físico é maior que o limite de listagem.";
   list.append(partial);
  }
  const completed=jobs.filter(x=>x.action==="create"&&x.status==="completed"&&x.backup_id);
  const byId=new Map(completed.map(x=>[String(x.backup_id),x]));
  const seen=new Set();
  for(const file of physical.files){
   const item=document.createElement("div");item.className="row";
   const meta=document.createElement("span");
   const id=String(file.backup_id||"");
   const job=byId.get(id);
   const protectedBackup=id&&id===String(retention.protected_backup_id||"");
   const operationalBackup=id&&id===String(retention.operational_backup_id||"");
   const state=protectedBackup
    ?`Backup protegido${operationalBackup?" e operacional":""}; integridade física não verificada`
    :operationalBackup||job?.history_role==="operational_reference"
    ?"Referência operacional registrada; integridade física não verificada"
    :job?"Histórico registrado; integridade física não verificada"
    :"Arquivo físico sem operação de criação registrada";
   meta.textContent=`${state} · ${file.filename} · ${fmtBytes(file.size_bytes)}`;
   item.append(meta);
   const actions=document.createElement("span");
   const supported=file.kind==="archive_unverified"&&id&&id.length<=191;
   if(supported&&can("backup.restore")){
    const b=document.createElement("button");b.className="btn";
    b.textContent="Restaurar";b.disabled=!fresh||busy||seen.has(id);
    b.onclick=()=>{
     if(!confirm(`Restaurar ${file.filename}? O Agent validará a integridade e compatibilidade antes de modificar o servidor. A operação pode parar o jogo.`))return;
     backupAction("restore",id).catch(error=>toast(`Falha ao restaurar: ${error.message}`));
    };
    actions.append(b);
   }
   if(supported&&can("backup.delete")){
    const b=document.createElement("button");b.className="btn danger";
    b.textContent="Excluir manualmente";b.disabled=!fresh||busy||seen.has(id);
    b.onclick=()=>{
     if(!confirm(`Excluir DEFINITIVAMENTE o arquivo ${file.filename} (${fmtBytes(file.size_bytes)})? Esta listagem NÃO confirma se o backup é restaurável. Não há exclusão automática nem garantia de recuperação após a remoção.`))return;
     backupAction("delete",id).catch(error=>toast(`Falha ao excluir: ${error.message}`));
    };
    actions.append(b);
   }
   if(id)seen.add(id);
   item.append(actions);list.append(item);
  }
  // Keep recorded jobs that the Agent no longer sees, but never claim that
  // their physical archive exists or offer restore/delete based on DB alone.
  for(const job of completed){
   if(seen.has(String(job.backup_id)))continue;
   const d=document.createElement("div");d.className="row";
   const meta=document.createElement("span");meta.className="muted";
   meta.textContent=`Registro histórico sem arquivo físico confirmado · ${job.backup_id}`;
   d.append(meta);list.append(d);
  }
  if(!physical.files.length)list.append(document.createTextNode("Nenhum arquivo físico localizado pelo Agent."));
  return;
 }
 const completed=jobs.filter(x=>x.action==="create"&&x.status==="completed"&&x.backup_id);
 if(!completed.length){list.append(document.createTextNode("Nenhum backup concluído registrado."));return}
 for(const job of completed){
  const d=document.createElement("div");d.className="row";
  const meta=document.createElement("span");meta.className="muted";
  meta.textContent=`Registro sem verificação física · ${job.backup_id} · ${fmtBytes(job.size_bytes)}`;
  const actions=document.createElement("span");
  if(can("backup.restore")){
   const b=document.createElement("button");b.className="btn";b.textContent="Restaurar";
   b.onclick=()=>backupAction("restore",job.backup_id).catch(error=>toast(error.message));
   actions.append(b);
  }
  if(can("backup.delete")){
   const b=document.createElement("button");b.className="btn danger";b.textContent="Excluir manualmente";
   b.onclick=()=>{
    if(!confirm(`Excluir definitivamente o backup ${job.backup_id}? Não existe verificação física atual.`))return;
    backupAction("delete",job.backup_id).catch(error=>toast(error.message));
   };
   actions.append(b);
  }
  d.append(meta,actions);list.append(d);
 }
}
async function backupAction(action,backup_id=null){const risky=["delete","restore"].includes(action);if(risky&&!confirm("Confirme que você verificou o backup e assume a responsabilidade por esta operação."))return;await request(`${api}/backups`,{method:"POST",body:JSON.stringify({instance_id:iid,action,backup_id,confirm_risk:risky})});toast(`Backup: ${action} solicitado.`);setTimeout(loadBackups,1000)}async function saveBackupPolicy(){await request(`${api}/backup-policy`,{method:"PATCH",body:JSON.stringify({instance_id:iid,enabled:$("backup-enabled").checked,schedule_time:$("backup-time")?$("backup-time").value:selectedTime("backup-hour","backup-minute"),schedule_timezone:$("backup-zone").value,retention_mode:$("backup-retention")?.value||undefined})});toast("Agenda de backup atualizada.")}
const permissionLabels={"instance.view":"Visualizar servidor","instance.start":"Start","instance.stop":"Stop","instance.restart":"Restart","instance.delete":"Excluir servidor","instance.update":"Atualizar servidor","console.read":"Visualizar console","console.execute":"Enviar comandos no console","files.read":"Visualizar arquivos","files.download":"Download de arquivos","files.upload":"Enviar/criar arquivos","files.edit":"Editar arquivos","files.delete":"Excluir arquivos","files.move":"Mover/renomear arquivos","files.extract":"Descompactar arquivos","backup.read":"Visualizar backups","backup.create":"Criar backup","backup.download":"Baixar backup","backup.restore":"Restaurar backup","backup.delete":"Excluir backup","startup.read":"Visualizar inicialização","startup.write":"Alterar inicialização","settings.read":"Visualizar configuração","settings.write":"Alterar configuração","content.read":"Visualizar conteúdo","content.install":"Instalar mods/plugins","content.remove":"Remover mods/plugins","team.read":"Visualizar equipe","team.manage":"Administrar equipe","contract.read":"Visualizar plano","contract.upgrade":"Solicitar upgrade"};
function permissionForm(container,grants={}){container.replaceChildren();Object.keys(permissionLabels).forEach(p=>{const l=document.createElement("label"),c=document.createElement("input");c.type="checkbox";c.dataset.permission=p;c.checked=!!grants[p];l.append(c,document.createTextNode(permissionLabels[p]));container.append(l)})}
async function loadTeam(){if(!can("team.read"))return;const d=await request(`/api/customer/instance/workspace/team?instance_id=${encodeURIComponent(iid)}`),list=$("team-list");list.replaceChildren();(d.members||[]).forEach(m=>{const row=document.createElement("div");row.className="row";const t=document.createElement("span");t.textContent=`${m.email||m.username} · ${m.account_role}`;const edit=document.createElement("button");edit.className="btn";edit.textContent="Permissões";edit.onclick=()=>openGrants(m);row.append(t,edit);list.append(row)});$("team-invite-card").classList.toggle("hidden",!can("team.manage"))}
function selectedGrants(){const r={};document.querySelectorAll("#permission-grid [data-permission]").forEach(c=>r[c.dataset.permission]=c.checked);return r}function openGrants(member){$("team-user").value=member.username;$("team-email").value=member.email||"";permissionForm($("permission-grid"),member.grants||{});$("team-modal").classList.remove("hidden")}
async function inviteTeam(){await request("/api/customer/instance/workspace/team/invite",{method:"POST",body:JSON.stringify({instance_id:iid,email:$("invite-email").value,grants:selectedGrants()})});toast("Usuário adicionado à equipe.");$("team-modal").classList.add("hidden");loadTeam()}async function saveGrants(){await request("/api/customer/instance/workspace/team/grants",{method:"PATCH",body:JSON.stringify({instance_id:iid,username:$("team-user").value,grants:selectedGrants()})});toast("Permissões atualizadas.");$("team-modal").classList.add("hidden");loadTeam()}async function removeTeam(){if(!confirm("Remover o acesso deste usuário à instância? A conta dele será preservada."))return;await request("/api/customer/instance/workspace/team/remove",{method:"POST",body:JSON.stringify({instance_id:iid,username:$("team-user").value})});$("team-modal").classList.add("hidden");toast("Acesso removido; identidade preservada.");loadTeam()}
async function loadMinecraftUpdate(){
 const card=$("minecraft-update-card"),runtime=$("minecraft-update-runtime"),version=$("minecraft-update-version"),build=$("minecraft-update-build"),warning=$("minecraft-update-warning"),compat=$("minecraft-update-compatibility");
 if(!card||!runtime||overview?.instance?.game_id!=="minecraft"||!can("instance.update")){card?.classList.add("hidden");return}
 card.classList.remove("hidden");runtime.replaceChildren(new Option("Carregando runtimes…",""));version.replaceChildren(new Option("Selecione um runtime…",""));build.replaceChildren(new Option("Selecione uma versão…",""));compat.replaceChildren();warning.textContent="";
 const options=await request(`${api}/runtime-options?instance_id=${encodeURIComponent(iid)}`),runtimes=Array.isArray(options.runtimes)?options.runtimes:[],currentRuntime=String(overview.instance.runtime_id||"");
 runtime.replaceChildren();
 runtimes.filter(item=>String(item.family||"").toLowerCase()==="java").forEach(item=>runtime.append(new Option(`${item.label||item.runtime_id}${item.runtime_id===currentRuntime?" (atual)":""}`,String(item.runtime_id||""))));
 if([...runtime.options].some(option=>option.value===currentRuntime))runtime.value=currentRuntime;
 const loadVersions=async()=>{compat.replaceChildren();warning.textContent="";const runtimeId=runtime.value;version.replaceChildren(new Option(runtimeId?"Carregando versões…":"Selecione um runtime…",""));build.replaceChildren(new Option("Selecione uma versão…",""));if(!runtimeId)return;const data=await request(`/api/catalog/versions?runtime=${encodeURIComponent(runtimeId)}`),versions=Array.isArray(data)?data:(data.versions||[]);version.replaceChildren(new Option("Selecione…",""));versions.forEach(item=>version.append(new Option(String(item.label||item.value||item.version),String(item.value||item.version||item.id))));if(runtimeId===currentRuntime&&overview.instance.game_version&&[...version.options].some(option=>option.value===String(overview.instance.game_version)))version.value=String(overview.instance.game_version);if(version.value)await loadBuilds()};
 const loadBuilds=async()=>{build.replaceChildren(new Option("Carregando builds…",""));compat.replaceChildren();warning.textContent="";if(!version.value){build.replaceChildren(new Option("Selecione uma versão…",""));return}const builds=await request(`/api/catalog/builds?runtime=${encodeURIComponent(runtime.value)}&version=${encodeURIComponent(version.value)}`),rows=Array.isArray(builds)?builds:(builds.builds||[]);build.replaceChildren(new Option("Selecione…",""));rows.forEach(item=>build.append(new Option(String(item.label||item.value||item.build),String(item.value||item.build||item.id))));const selected=rows.find(item=>item.recommended||item.current)||(rows.length===1?rows[0]:null);if(selected)build.value=String(selected.value||selected.build||selected.id)};
 runtime.onchange=loadVersions;version.onchange=loadBuilds;await loadVersions()
}
async function runMinecraftUpdatePreflight(){
 const runtime=$("minecraft-update-runtime"),version=$("minecraft-update-version"),build=$("minecraft-update-build"),warning=$("minecraft-update-warning"),compat=$("minecraft-update-compatibility"),currentRuntime=String(overview?.instance?.runtime_id||"");
 if(!runtime?.value||!version?.value||!build?.value){toast("Selecione runtime, versão e build alvo.");return}
 const migrating=runtime.value!==currentRuntime,preflightPath=migrating?`${api}/minecraft-runtime/preflight`:`${api}/minecraft-update/preflight`,payload={instance_id:iid,version:version.value,build:build.value};
 if(migrating)payload.runtime_id=runtime.value;
 compat.textContent=migrating?"Verificando compatibilidade para migração de runtime…":"Verificando compatibilidade dos conteúdos gerenciados…";
 const result=await request(preflightPath,{method:"POST",body:JSON.stringify(payload)});
 warning.textContent=result.warning||"";compat.replaceChildren();const summary=result.summary||{},target=result.target||{};
 const head=document.createElement("div");head.className="content-reconciliation-details";head.textContent=`${migrating?`Runtime: ${currentRuntime} → ${target.runtime_id||runtime.value} · `:""}Compatíveis: ${summary.compatible||0} · Incompatíveis: ${summary.incompatible||0} · Não confirmados: ${summary.unknown||0} · Desativados: ${summary.disabled||0}`;compat.append(head);
 const blockers=(result.content||[]).filter(item=>["incompatible","unknown"].includes(item.compatibility));
 (result.content||[]).forEach(item=>{const row=document.createElement("article"),title=document.createElement("strong"),detail=document.createElement("small"),actions=document.createElement("div");row.className="content-item";title.textContent=item.content_id;detail.className="muted";detail.textContent=`${item.content_type||"conteúdo"} · ${item.provider||"local"} · ${item.compatibility} · ${item.reason||""}`;actions.className="actions";
  if(["incompatible","unknown"].includes(item.compatibility)&&item.can_remove&&can("content.remove")){const button=document.createElement("button");button.className="btn danger";button.textContent="Remover conteúdo";button.onclick=async()=>{if(!confirm(`Remover ${item.content_id} para liberar a alteração?`))return;await mutateContent({content_id:item.content_id},"remove");await runMinecraftUpdatePreflight()};actions.append(button)}
  else if(["incompatible","unknown"].includes(item.compatibility)&&item.can_disable&&can("content.install")){const button=document.createElement("button");button.className="btn";button.textContent="Desativar";button.onclick=async()=>{await mutateContent({content_id:item.content_id},"disable");await runMinecraftUpdatePreflight()};actions.append(button)}
  row.append(title,detail,actions);compat.append(row)});
 if(result.has_blocking_version){const downgrade=document.createElement("div");downgrade.className="content-reconciliation-details";downgrade.textContent="Downgrade bloqueado para proteger o mundo atual. Para usar uma versão anterior, crie uma nova instância ou restaure um backup compatível com essa versão.";compat.append(downgrade);toast("Downgrade bloqueado para preservar a compatibilidade do mundo.");return}
 const blocked=Boolean(result.has_blocking_content)||result.can_request_migration===false;
 if(blocked&&blockers.some(item=>item.requires_staged_migration)){const detail=document.createElement("div");detail.className="content-reconciliation-details";detail.textContent="O Server Pack local exige validação de uma revisão compatível e migração planejada do loader, com backup verificado. Não remova o modpack atual nem prepare conteúdo limpo: essas ações não comprovam compatibilidade e podem afetar o servidor.";compat.append(detail);toast("Atualização bloqueada: prepare uma migração conjunta validada do Server Pack e loader.");return}
 if(blocked){const actions=document.createElement("div"),clean=document.createElement("button"),reset=document.createElement("button");actions.className="actions";clean.className="btn danger";clean.textContent="Remover bloqueadores e reanalisar";clean.disabled=!can("content.remove");clean.onclick=async()=>{if(!confirm(`Remover ${blockers.length} conteúdo(s) incompatível(is) ou não verificável(is)? A instância, mundo, portas, plano e backups serão preservados.`))return;clean.disabled=true;try{for(const item of blockers){if(item.can_remove)await mutateContent({content_id:item.content_id},"remove")}await runMinecraftUpdatePreflight()}finally{clean.disabled=false}};reset.className="btn danger";reset.textContent="Preparar conteúdo limpo";reset.disabled=!can("content.remove");reset.onclick=async()=>{if(!confirm("Remover todos os mods, plugins, datapacks e modpacks gerenciados desta instância? O mundo, portas, plano, backups, permissões e a própria instância serão preservados."))return;reset.disabled=true;try{const prepared=await request(`${api}/content`,{method:"POST",body:JSON.stringify({instance_id:iid,action:"prepare-clean",confirm_risk:true})});if((prepared.failed||[]).length)throw new Error(`Não foi possível remover ${prepared.failed.length} conteúdo(s).`);toast(`${(prepared.removed||[]).length} conteúdo(s) removidos; reanalisando.`);await loadContent();await runMinecraftUpdatePreflight()}finally{reset.disabled=false}};actions.append(clean,reset);compat.append(actions);toast("A alteração está bloqueada até que todos os conteúdos ativos tenham compatibilidade confirmada.");return}
 const execute=document.createElement("button");execute.className="btn primary";execute.textContent=migrating?"Migrar runtime do Minecraft":"Atualizar versão do Minecraft";execute.onclick=async()=>{const message=migrating?`Migrar de ${currentRuntime} para ${runtime.value}? O Capivara criará backup, instalará o runtime alvo isoladamente, manterá a mesma instância/mundo/portas/plano e fará rollback se o readiness falhar.`:"A atualização criará backup, preparará o novo runtime isoladamente e executará readiness com rollback em caso de falha. Deseja continuar?";if(!confirm(message))return;execute.disabled=true;try{const path=migrating?`${api}/minecraft-runtime`:`${api}/minecraft-update`,body={instance_id:iid,version:version.value,build:build.value,confirm_risk:true};if(migrating)body.runtime_id=runtime.value;const queued=await request(path,{method:"POST",body:JSON.stringify(body)});toast(`${migrating?"Migração":"Atualização"} do Minecraft enfileirada: ${queued.provisioning_id}`);await loadOverview()}finally{execute.disabled=false}};compat.append(execute);toast(migrating?"Preflight concluído. O runtime alvo está liberado para migração.":"Preflight concluído. A versão alvo está liberada para atualização.")
}
async function loadUpgrade(){if(!can("contract.read")&&!can("instance.update"))return;if(can("contract.read")){const d=await request(`${api}/upgrade-options?instance_id=${encodeURIComponent(iid)}`),box=$("upgrade-list");box.replaceChildren();(d.profiles||[]).forEach(p=>{const c=document.createElement("div");c.className=`card upgrade-card ${p.current?"current":""}`;c.innerHTML=`<h3>${p.name||p.id}</h3><p>${p.cpu_cores||"—"} CPU · ${Number(p.memory_mb||0)/1024} GB RAM · ${Number(p.storage_mb||0)/1024} GB storage</p>`;if(p.upgrade&&can("contract.upgrade")){const b=document.createElement("button");b.className="btn primary";b.textContent="Selecionar upgrade";b.onclick=async()=>{await request(`${api}/upgrade`,{method:"POST",body:JSON.stringify({instance_id:iid,profile_id:p.id})});toast("Solicitação enviada ao Billing.")};c.append(b)}box.append(c)})}}
async function logout(){try{await fetch("/api/customer/auth/logout",{method:"POST",headers:customerHeaders(false),credentials:"same-origin",cache:"no-store"})}finally{location.href="/customer-login.html"}}
// The Controller uses this shared workspace core; policy controls remain administrative only.
function adminLogPolicyEnabled(){return location.pathname==="/controller-instance.html"&&window.CAPIVARA_INSTANCE_AUTH_AREA==="controller"&&!!$("log-policy-panel")}
let remoteProposal=null,remoteOperation=null,remoteEpoch=0,remoteBusy=false;
const remoteUrl=()=>"/api/admin/instance/log-retention/preview?instance_id="+encodeURIComponent(iid);
function resetRemotePreview(){
 remoteEpoch++;remoteProposal=null;remoteOperation=null;
 $("log-policy-remote").disabled=true;$("log-policy-remote-status").disabled=false;
 $("log-policy-remote-note").textContent="";$("log-policy-remote-receipt").textContent="";
}
async function requestRemotePreview(){
 if(!logPolicyLoaded||!adminLogPolicyEnabled())return;
 if(remoteBusy||!remoteProposal||remoteOperation)return;
 const epoch=remoteEpoch;remoteBusy=true;$("log-policy-remote").disabled=true;
 try{
  const data=await request(remoteUrl(),{method:"POST",headers:{"X-Capivara-Auth-Area":"controller"},body:JSON.stringify(remoteProposal)});
  if(epoch!==remoteEpoch)return;
  if(data.execution_authorized!==false||data.proposal_sha256!==remoteProposal.proposal_sha256||!data.operation_id)throw Error("Resposta incompatível");
  remoteOperation=data.operation_id;
  $("log-policy-remote-note").textContent="Prévia solicitada: "+remoteOperation+". Consulte o resultado.";
  $("log-policy-remote-status").disabled=false;
 }catch(error){if(epoch===remoteEpoch)$("log-policy-remote-note").textContent="Falha ao solicitar: "+error.message}
 finally{remoteBusy=false;if(remoteProposal&&!remoteOperation)$("log-policy-remote").disabled=false}
}
async function consultRemotePreview(){
 if(!logPolicyLoaded||!adminLogPolicyEnabled())return;
 if(remoteBusy)return;
 const epoch=remoteEpoch,requested=remoteOperation;remoteBusy=true;$("log-policy-remote-status").disabled=true;
 try{
  const data=await request(remoteUrl()+(requested?"&operation_id="+encodeURIComponent(requested):""),{headers:{"X-Capivara-Auth-Area":"controller"}});
  if(epoch!==remoteEpoch)return;
  if(data.execution_authorized!==false||(requested&&(data.operation_id!==requested||data.proposal_sha256!==remoteProposal?.proposal_sha256)))throw Error("Recibo incompatível");
  if(data.status==="not_requested"){$("log-policy-remote-note").textContent="Nenhuma prévia encontrada para esta instância.";$("log-policy-remote-receipt").textContent="";return}
  const receiptIdentity="Prévia "+data.operation_id+" · SHA-256 "+data.proposal_sha256+" · ";
  $("log-policy-remote-note").textContent=receiptIdentity+(data.status==="completed"?"Prévia recebida. Política instalada e fechamento não verificados; nenhuma exclusão autorizada.":data.message||("Estado: "+data.status));
  if(requested&&["failed","canceled","completed"].includes(data.status)){remoteOperation=null;if(remoteProposal)$("log-policy-remote").disabled=false}
  $("log-policy-remote-receipt").textContent=data.retention?JSON.stringify(data.retention,null,2):"";
 }catch(error){if(epoch===remoteEpoch)$("log-policy-remote-note").textContent="Falha ao consultar: "+error.message}
 finally{remoteBusy=false;$("log-policy-remote-status").disabled=false}
}


let storeRevision=null,storeBusy=false,storeShowVerified=false,storeObservedId=null,storeUncertainSave=null;
const storeOps={};
const storeUrl=()=>"/api/admin/instance/log-retention/policy?instance_id="+encodeURIComponent(iid);
function refreshStoreSave(){
 $("log-store-save").disabled=storeBusy||!!storeUncertainSave||!remoteProposal||!storeShowVerified||storeRevision===null||$("log-store-confirm").value!==iid;
 $("log-store-reconcile").disabled=storeBusy||!storeUncertainSave||!storeObservedId||!storeShowVerified||storeRevision!==storeUncertainSave.proposal_sha256||$("log-store-confirm").value!==iid;
}
async function sendStoreAction(action){
 if(!logPolicyLoaded||!adminLogPolicyEnabled())return;
 if(storeBusy)return;
 if(action==="save"&&(storeUncertainSave||!remoteProposal||!storeShowVerified||storeRevision===null||$("log-store-confirm").value!==iid))return;
 const body=action==="save"?{...remoteProposal,action,expected:storeRevision,confirm:iid}:{action,instance_id:iid};
 if(action==="save"&&!window.confirm("Gravar somente a política dry-run para "+iid+"? Nenhuma exclusão será autorizada."))return;
 storeBusy=true;
 if(action==="save"||action==="show"){storeRevision=null;storeShowVerified=false;storeObservedId=null}
 refreshStoreSave();
 $("log-store-action").value=action;
 $("log-store-receipt").textContent="";
 try{
  const data=await request(storeUrl(),{method:"POST",headers:{"X-Capivara-Auth-Area":"controller"},body:JSON.stringify(body)});
  if(data.execution_authorized!==false||data.action!==action||!data.operation_id)throw Error("Resposta incompatível");
  storeOps[action]=data.operation_id;
  $("log-store-note").textContent="Solicitação "+data.operation_id+" · consulte o resultado.";
 }catch(error){
  delete storeOps[action];
  $("log-store-note").textContent="Solicitação não confirmada. Consulte o último resultado antes de repetir: "+error.message;
 }finally{storeBusy=false;refreshStoreSave()}
}
async function readStoreAction(){
 if(!logPolicyLoaded||!adminLogPolicyEnabled())return;
 if(storeBusy)return;
 storeBusy=true;
 const action=$("log-store-action").value,operation=storeOps[action];
 if(action==="show"||action==="save"){storeRevision=null;storeShowVerified=false;storeObservedId=null}
 refreshStoreSave();
 try{
  const data=await request(storeUrl()+"&action="+encodeURIComponent(action)+(operation?"&operation_id="+encodeURIComponent(operation):""),{headers:{"X-Capivara-Auth-Area":"controller"}});
  if(data.execution_authorized!==false||data.action!==action||(operation&&data.operation_id!==operation))throw Error("Recibo incompatível");
  $("log-store-note").textContent=(data.operation_id||"")+" · "+(data.message||data.status);
  $("log-store-receipt").textContent=JSON.stringify(data,null,2);
  if(data.status==="completed"&&action==="show"&&operation&&typeof data.proposal_sha256==="string"){
   storeRevision=data.proposal_sha256;storeShowVerified=true;storeObservedId=data.operation_id;
   $("log-store-note").textContent+=" · Revisão consultada; confira os bloqueios antes de salvar.";
  }
  if(action==="save")storeUncertainSave=data.reconciliation_required===true?{operation_id:data.operation_id,proposal_sha256:data.proposal_sha256}:null;
  if(["completed","failed","canceled","reconciled"].includes(data.status))delete storeOps[action];
 }catch(error){$("log-store-note").textContent="Consulta não confirmada: "+error.message}
 finally{storeBusy=false;refreshStoreSave()}
}

async function reconcileStoreSave(){
 if(!logPolicyLoaded||!adminLogPolicyEnabled())return;
 if(storeBusy||$("log-store-reconcile").disabled)return;
 if(!window.confirm("Registrar somente a revisão observada para "+iid+"? O recibo original não será confirmado."))return;
 const body={action:"reconcile",instance_id:iid,confirm:iid,save_operation_id:storeUncertainSave.operation_id,show_operation_id:storeObservedId};
 storeBusy=true;refreshStoreSave();
 try{
  const data=await request(storeUrl(),{method:"POST",headers:{"X-Capivara-Auth-Area":"controller"},body:JSON.stringify(body)});
  if(data.status!=="reconciled"||data.original_save_confirmed!==false||data.execution_authorized!==false||data.operation_id!==body.save_operation_id)throw Error("Reconciliação incompatível");
  storeUncertainSave=null;storeRevision=null;storeShowVerified=false;storeObservedId=null;delete storeOps.save;
  $("log-store-note").textContent="Revisão observada reconciliada; recibo original não confirmado. Solicite nova política antes de salvar.";
  $("log-store-receipt").textContent=JSON.stringify(data,null,2);
 }catch(error){$("log-store-note").textContent="Reconciliação não confirmada: "+error.message}
 finally{storeBusy=false;refreshStoreSave()}
}

let logPolicyLoaded=false,logPolicyInFlight=false;
const logPolicyKinds=["log","rpt","adm","mdmp"];
const logPolicyUrl=()=>"/api/admin/instance/log-retention/proposal?instance_id="+encodeURIComponent(iid);
function clearLogPolicyReceipt(){
 resetRemotePreview();refreshStoreSave();
 const output=$("log-policy-receipt");if(output)output.textContent="";
 const status=$("log-policy-status");if(status)status.textContent="Proposta alterada. Prepare novamente.";
}
async function loadLogPolicyPanel(){
 if(!adminLogPolicyEnabled())return;
 const panel=$("log-policy-panel");
 if(String(overview?.instance?.game_id||"").toLowerCase()!=="dayz"){panel.classList.add("hidden");return}
 if(logPolicyLoaded||logPolicyInFlight)return;
 logPolicyInFlight=true;
 try{
  const data=await request(logPolicyUrl(),{headers:{"X-Capivara-Auth-Area":"controller"}});
  if(data.mode!=="proposal_only"||data.execution_authorized!==false||data.policy_persisted!==false)throw Error("Resposta de proposta inválida");
  for(const kind of logPolicyKinds){
   $("log-policy-"+kind+"-days").value=String(data.proposal.policy[kind].days);
   if(kind!=="adm")$("log-policy-"+kind+"-count").value=String(data.proposal.policy[kind].count);
  }
  $("log-policy-holds").value=data.proposal.investigation_holds.join("\n");
  $("log-policy-status").textContent="Valores padrão, não a política instalada. Nenhum inventário consultado.";
  panel.classList.remove("hidden");logPolicyLoaded=true;$("log-policy-remote-status").disabled=false;
 }catch(error){panel.classList.add("hidden")}
 finally{logPolicyInFlight=false}
}
async function prepareLogPolicy(event){
 event.preventDefault();
 const button=$("log-policy-prepare"),output=$("log-policy-receipt"),status=$("log-policy-status"),form=$("log-policy-form");
 if(!logPolicyLoaded||button.disabled||remoteBusy)return;
 resetRemotePreview();refreshStoreSave();
 const policy={};for(const kind of logPolicyKinds)policy[kind]={days:Number($("log-policy-"+kind+"-days").value),count:kind==="adm"?null:Number($("log-policy-"+kind+"-count").value)};
 const holds=$("log-policy-holds").value.split(/\r?\n/).filter(Boolean);
 const proposal={instance_id:iid,policy,investigation_holds:holds};
 const inputs=[...form.querySelectorAll("input,textarea,button")];inputs.forEach(n=>n.disabled=true);
 output.textContent="";status.textContent="Validando proposta…";
 try{
  const data=await request(logPolicyUrl(),{method:"POST",headers:{"X-Capivara-Auth-Area":"controller"},body:JSON.stringify(proposal)});
  if(data.mode!=="proposal_only"||data.execution_authorized!==false||data.policy_persisted!==false||data.inventory_available!==false||data.remote_execution_available!==false)throw Error("Resposta de proposta inválida");
  remoteProposal={...proposal,proposal_sha256:data.proposal_sha256};$("log-policy-remote").disabled=false;refreshStoreSave();
  status.textContent="Proposta validada. Não salva. Prévia remota opcional.";
  output.textContent="SHA-256: "+data.proposal_sha256+"\n\nPrévia local (somente Agent standalone Linux autorizado):\n"+data.local_preview_command+"\n\n"+JSON.stringify(data.proposal,null,2);
 }catch(error){status.textContent="Não foi possível preparar a proposta: "+error.message}
 finally{inputs.forEach(n=>n.disabled=false)}
}

function wireLogPolicy(){if(!adminLogPolicyEnabled())return;$("log-store-show")?.addEventListener("click",()=>sendStoreAction("show"));$("log-store-audit")?.addEventListener("click",()=>sendStoreAction("audit-show"));$("log-store-save")?.addEventListener("click",()=>sendStoreAction("save"));$("log-store-status")?.addEventListener("click",readStoreAction);$("log-store-reconcile")?.addEventListener("click",reconcileStoreSave);$("log-store-confirm")?.addEventListener("input",refreshStoreSave);$("log-policy-remote")?.addEventListener("click",requestRemotePreview);$("log-policy-remote-status")?.addEventListener("click",consultRemotePreview);$("log-policy-form")?.addEventListener("submit",prepareLogPolicy);$("log-policy-form")?.addEventListener("input",clearLogPolicyReceipt);}
function wire(){wireLogPolicy();document.querySelectorAll("[data-view]").forEach(b=>b.onclick=()=>setView(b.dataset.view));$("start").onclick=()=>control("start").catch(error=>toast(`Falha ao iniciar: ${error.message}`));$("stop").onclick=()=>control("stop").catch(error=>toast(`Falha ao parar: ${error.message}`));$("restart").onclick=()=>control("restart").catch(error=>toast(`Falha ao reiniciar: ${error.message}`));$("console-send").onclick=sendConsole;$("console-command").onkeydown=e=>{if(e.key==="Enter")sendConsole()};$("startup-save").onclick=()=>saveStartup().catch(error=>toast("Falha ao salvar inicialização: "+error.message));const applyBattleye=$("startup-apply-battleye");if(applyBattleye)applyBattleye.onclick=()=>applyBattleyeDirectory().catch(error=>toast("Falha ao aplicar BattlEye: "+error.message));$("settings-save").onclick=()=>saveServerSettings().catch(error=>{toast(`Falha ao salvar configuração: ${error.message}`);const note=$("settings-note");if(note)note.textContent=`Não foi possível salvar: ${error.message}`});$("file-up").onclick=()=>{if(filePath!=="."){const a=filePath.split("/");a.pop();filePath=a.join("/")||".";loadFiles()}};const applyFileFilters=()=>{let ranges;try{ranges=fileRangeFilters()}catch(error){toast(error.message);return}filePageRanges=ranges;filePageFilters={query:$("file-search").value.trim(),extension:$("file-extension").value.trim(),sort:$("file-sort").value,kind:$("file-kind").value};filePageOffset=0;filePageSnapshot=null;loadFiles()};$("file-filter-form")?.addEventListener("submit",event=>{event.preventDefault();applyFileFilters()});$("file-filter-reset")?.addEventListener("click",()=>{$("file-filter-form").reset();applyFileFilters()});$("file-refresh")?.addEventListener("click",()=>{invalidateFilePages();filePageSnapshot=null;filePageOffset=0;loadFiles()});$("file-mkdir").onclick=mkdir;$("file-upload").onchange=upload;$("file-editor-save").onclick=saveFile;$("file-editor-close").onclick=()=>$("file-editor-wrap").classList.add("hidden");$("backup-create").onclick=()=>backupAction("create");$("backup-save").onclick=saveBackupPolicy;$("invite-open").onclick=()=>{$("team-user").value="";$("team-email").value="";permissionForm($("permission-grid"),{});$("team-modal").classList.remove("hidden")};$("team-save").onclick=()=>$("team-user").value?saveGrants():inviteTeam();$("team-remove").onclick=removeTeam;$("team-close").onclick=()=>$("team-modal").classList.add("hidden");$("logout").onclick=logout;const retry=$("provision-retry");if(retry)retry.onclick=()=>retryProvision().catch(e=>toast(`Não foi possível reiniciar a instalação: ${e.message}`));const mcPreflight=$("minecraft-update-preflight");if(mcPreflight)mcPreflight.onclick=()=>runMinecraftUpdatePreflight().catch(e=>toast(`Não foi possível verificar a atualização: ${e.message}`))}
if(!iid){document.body.textContent="Instância não informada.";return}wire();loadOverview().catch(e=>toast(e.message));setInterval(()=>{if(document.visibilityState==="visible")loadOverview().catch(()=>{})},15000);document.addEventListener("visibilitychange",()=>{if(document.visibilityState==="visible"&&contentViewActive()){connectContentStream();if(!contentStreamHealthy)scheduleContentFallback(1000)}else closeContentStream()})})();
