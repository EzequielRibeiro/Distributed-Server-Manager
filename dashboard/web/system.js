"use strict";
const $=id=>document.getElementById(id);
const controllerHeaders=()=>({Accept:"application/json","X-Capivara-Auth-Area":"controller"});
async function get(path){try{const r=await fetch(`/api${path}`,{headers:controllerHeaders(),credentials:"same-origin",cache:"no-store"});if(r.status===401){window.location.replace("/login.html");return null;}if(!r.ok)return null;return await r.json();}catch(e){console.warn("[Capivara System]",path,e);return null;}}
async function post(path,body){const headers={...controllerHeaders(),"Content-Type":"application/json"};try{const r=await fetch(path,{method:"POST",headers,credentials:"same-origin",cache:"no-store",body:JSON.stringify(body||{})});if(r.status===401){window.location.replace("/login.html");return null;}const data=await r.json().catch(()=>({}));return {...data,_ok:r.ok,_status:r.status};}catch(e){return {_ok:false,_status:0,message:"Falha de comunicação com o Controller."};}}
function esc(v){return String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));}
function time(v){if(!v)return"—";const d=new Date(v);return Number.isNaN(d.getTime())?String(v):d.toLocaleString("pt-BR");}
function listOf(data,key){return Array.isArray(data)?data:(Array.isArray(data?.[key])?data[key]:[]);}
function renderUser(user){const role=String(user?.role||"").toLowerCase();$("system-user-name").textContent=user?.username||"Usuário";$("system-user-role").textContent=role;$("current-user").textContent=user?.username||"Sessão ativa";document.querySelectorAll(".admin-only").forEach(e=>e.style.display=["admin","controller"].includes(role)?"":"none");document.querySelectorAll(".agent-manager-only").forEach(e=>e.style.display=["admin","controller"].includes(role)?"":"none");document.querySelectorAll(".instance-manager-only").forEach(e=>e.style.display=["admin","controller","client","customer"].includes(role)?"":"none");}
function renderConfigs(data){const rows=listOf(data,"configurations");$("system-config-total").textContent=data?.count??rows.length;$("system-config-list").innerHTML=rows.slice(0,12).map(x=>`<div class="cap-system-row"><strong>${esc(x.namespace||x.key||"Configuração")}</strong><span>${esc(x.scope_type||x.scope||"global")}${x.scope_id?` · ${esc(x.scope_id)}`:""}</span><small>rev ${esc(x.revision??"—")}</small></div>`).join("")||'<div class="cap-empty-state">Nenhuma configuração registrada.</div>';}
function renderTokens(data){const rows=listOf(data,"tokens");$("system-token-total").textContent=data?.count??rows.length;$("system-token-list").innerHTML=rows.slice(0,12).map(x=>{const active=!x.revoked_at&&!x.revoked;return `<div class="cap-system-row"><strong>${esc(x.name||x.token_id||"Token API")}</strong><span>${esc(Array.isArray(x.scopes)?x.scopes.join(", "):(x.scopes||"escopo não informado"))}</span><small class="cap-system-pill ${active?"":"off"}">${active?"Ativo":"Revogado"}</small></div>`;}).join("")||'<div class="cap-empty-state">Nenhum token API registrado.</div>';}
function eventText(e){return e?.message||e?.details||String(e?.type||e?.action||"Evento").replaceAll("_"," ");}
function renderAudit(data){const rows=listOf(data,"events");$("system-audit-total").textContent=rows.length;$("system-audit-list").innerHTML=rows.slice(0,12).map(e=>`<div class="cap-system-row"><strong>${esc(eventText(e))}</strong><span>${esc(e.category||e.source||e.actor||"Sistema")}</span><small>${esc(time(e.timestamp||e.time||e.created_at))}</small></div>`).join("")||'<div class="cap-empty-state">Nenhum evento recente.</div>';}
function renderCurseForge(data){const configured=Boolean(data?.configured),status=$("curseforge-status"),message=$("curseforge-message"),remove=$("curseforge-remove"),test=$("curseforge-test");if(status){status.textContent=configured?"Configurado":"Não configurado";status.classList.toggle("off",!configured);}if(remove)remove.disabled=!configured;if(test)test.disabled=!configured&&!String($("curseforge-key")?.value||"").trim();if(message&&data?.last_test?.checked_at){const last=data.last_test;message.textContent=`Chave configurada · atualizada em ${time(data.modified_at)}. Último teste: ${last.ok?"aprovado":"falhou"} em ${time(last.checked_at)}. ${last.message} Resultado histórico, não uma verificação em tempo real.`;}else if(message&&data?.modified_at)message.textContent=`Chave configurada · atualizada em ${time(data.modified_at)}. Ainda não há resultado de teste registrado para esta chave. O valor não é exibido pelo Controller.`;else if(message&&!data?.message)message.textContent="A chave salva nunca é exibida novamente pelo Controller.";}
async function loadCurseForge(){const data=await get("/admin/providers/curseforge");if(data)renderCurseForge(data);}
function renderProviderOverview(data){const rows=Array.isArray(data?.providers)?data.providers:[];const by=id=>rows.find(x=>x?.provider===id)||{};const gh=by("github"),modrinth=by("modrinth"),steam=by("steam");const ghStatus=$("github-status"),ghRemove=$("github-remove");if(ghStatus){ghStatus.textContent=gh.configured?"Token configurado":"Acesso público";ghStatus.classList.toggle("off",!gh.configured);}if(ghRemove)ghRemove.disabled=!gh.configured;const modStatus=$("modrinth-status");if(modStatus){modStatus.textContent="Sem credencial";modStatus.classList.remove("off");}const steamStatus=$("steam-status"),steamMessage=$("steam-message");if(steamStatus){steamStatus.textContent=steam.steam_user&&steam.steam_user!=="anonymous"?"Usuário configurado":"Acesso anônimo";steamStatus.classList.remove("off");}if(steamMessage){const user=steam.steam_user||"anonymous";steamMessage.textContent=user==="anonymous"?"SteamCMD configurado para acesso anônimo. Conteúdos protegidos podem exigir autenticação no Agent.":`Usuário Steam configurado: ${user}. Senha e Steam Guard continuam sendo tratados diretamente pelo SteamCMD no Agent.`;}}
async function loadProviderOverview(){const data=await get("/admin/providers");if(data)renderProviderOverview(data);}
async function githubAction(action){const input=$("github-token"),message=$("github-message"),token=String(input?.value||"").trim();if(action==="save"&&!token){if(message)message.textContent="Informe um token GitHub.";return;}if(action==="remove"&&!confirm("Remover o token GitHub deste Controller?"))return;[$("github-save"),$("github-test"),$("github-remove")].forEach(b=>{if(b)b.disabled=true;});if(message)message.textContent=action==="test"?"Testando conexão com GitHub...":"Atualizando configuração do GitHub...";const body={action};if(token&&action!=="remove")body.token=token;const data=await post("/api/admin/providers/github",body);if(message)message.textContent=data?.message||(data?._ok?"Operação concluída.":"Não foi possível concluir a operação.");if(data?._ok&&action==="save"&&input)input.value="";await loadProviderOverview();[$("github-save"),$("github-test")].forEach(b=>{if(b)b.disabled=false;});}
async function modrinthAction(){const message=$("modrinth-message"),button=$("modrinth-test");if(button)button.disabled=true;if(message)message.textContent="Testando conexão com Modrinth...";const data=await post("/api/admin/providers/modrinth",{action:"test"});if(message)message.textContent=data?.message||(data?._ok?"Conexão validada.":"Não foi possível validar a conexão.");if(button)button.disabled=false;}
async function curseforgeAction(action){const input=$("curseforge-key"),message=$("curseforge-message"),key=String(input?.value||"").trim();if(action==="save"&&!key){if(message)message.textContent="Informe a API key do CurseForge.";return;}if(action==="remove"&&!confirm("Remover a API key CurseForge deste Controller?"))return;[$("curseforge-save"),$("curseforge-test"),$("curseforge-remove")].forEach(b=>{if(b)b.disabled=true;});if(message)message.textContent=action==="test"?"Testando conexão com CurseForge...":"Salvando configuração...";const body={action};if(key&&action!=="remove")body.api_key=key;const data=await post("/api/admin/providers/curseforge",body);if(data){renderCurseForge(data);if(message)message.textContent=data.message||(data._ok?"Operação concluída.":"Não foi possível concluir a operação.");if(data._ok&&action==="save"&&input)input.value="";}await loadCurseForge();if(message&&data)message.textContent=data.message||(data._ok?"Operação concluída.":"Não foi possível concluir a operação.");}
async function refresh(){const [configs,tokens,audit,curseforge,providers]=await Promise.all([get("/configurations?limit=100"),get("/api-tokens"),get("/timeline?limit=50"),get("/admin/providers/curseforge"),get("/admin/providers")]);if(configs)renderConfigs(configs);if(tokens)renderTokens(tokens);if(audit)renderAudit(audit);if(curseforge)renderCurseForge(curseforge);if(providers)renderProviderOverview(providers);}
async function logout(){try{await fetch("/api/auth/logout",{method:"POST",headers:controllerHeaders(),credentials:"same-origin",cache:"no-store"});}finally{window.location.replace("/login.html");}}
async function loadSidebar(){const target=$("sidebar-component");if(!target)return;const r=await fetch("/components/sidebar-v3.html",{headers:controllerHeaders(),credentials:"same-origin",cache:"no-store"});if(r.status===401){window.location.replace("/login.html");return;}if(r.ok)target.innerHTML=await r.text();const button=$("btn-logout");if(button)button.onclick=logout;}
document.addEventListener("DOMContentLoaded",async()=>{await loadSidebar();const user=await get("/whoami");if(user)renderUser(user);$("system-menu-toggle")?.addEventListener("click",()=>{if(window.innerWidth<=760)document.body.classList.toggle("sidebar-open");else document.body.classList.toggle("cap-sidebar-collapsed");});$("system-refresh")?.addEventListener("click",refresh);$("curseforge-save")?.addEventListener("click",()=>curseforgeAction("save"));$("curseforge-test")?.addEventListener("click",()=>curseforgeAction("test"));$("curseforge-remove")?.addEventListener("click",()=>curseforgeAction("remove"));$("curseforge-key")?.addEventListener("input",()=>{const test=$("curseforge-test");if(test)test.disabled=!String($("curseforge-key")?.value||"").trim()&&$("curseforge-status")?.classList.contains("off");});$("github-save")?.addEventListener("click",()=>githubAction("save"));$("github-test")?.addEventListener("click",()=>githubAction("test"));$("github-remove")?.addEventListener("click",()=>githubAction("remove"));$("modrinth-test")?.addEventListener("click",modrinthAction);await refresh();});
// TLS administration: report only verified broker receipts, never optimistic success.
let tlsView=null,tlsBusy=false;
function renderTls(data){
  if(!data)return;
  tlsView=data;
  $("tls-host").textContent=data.hostname||"Controller";
  $("tls-expiry").textContent=data.expires_at?"Vencimento: "+data.expires_at:"Validade indisponível";
  $("tls-status").textContent=data.timer==="active"?"Renovação ativa":data.available?"Renovação não ativa":"Configuração indisponível";
  $("tls-status").classList.toggle("off",data.timer!=="active");
  const select=$("tls-profile"), previous=select.value;
  select.replaceChildren(new Option("Selecione um perfil",""));
  (Array.isArray(data.profiles)?data.profiles:[]).forEach(p=>select.add(new Option(p.label+" · "+p.method,p.id)));
  if(Array.from(select.options).some(x=>x.value===(previous||data.profile)))select.value=previous||data.profile;
  $("tls-email").placeholder=data.alert_configured?"E-mail já configurado; informe para alterar":"admin@exemplo.com";
  if(!tlsBusy&&data.receipt?.status==="failed")$("tls-message").textContent="Operação não concluída: "+(data.receipt.code||"consulte o registro operacional");
  tlsControls();
}
function tlsControls(){
  const d=tlsView||{}, unavailable=tlsBusy||!d.available, active=d.timer==="active";
  $("tls-refresh").disabled=tlsBusy;
  $("tls-profile").disabled=unavailable||active;
  $("tls-email").disabled=unavailable||active;
  $("tls-configure").disabled=unavailable||active||!$("tls-profile").value||!$("tls-email").value||!$("tls-email").checkValidity();
  $("tls-test").disabled=unavailable||active||!d.alert_configured;
  $("tls-enroll").disabled=unavailable||active||!d.alert_tested||!$("tls-delivery").checked;
  $("tls-activate").disabled=unavailable||active||!d.enrolled||!$("tls-enrollment").checked;
  $("tls-disable").disabled=unavailable||!active;
}
async function tlsRefresh(){const data=await get("/admin/security/controller-tls");if(data)renderTls(data);return data;}
async function tlsAction(action){
  if(tlsBusy)return;
  if(action==="configure"&&!confirm("Salvar o perfil e o destinatário? O certificado servido não será substituído."))return;
  if(action==="activate"&&!confirm("Ativar o agendamento de renovação automática?"))return;
  const body={action};
  if(action==="configure"){body.profile=$("tls-profile").value;body.alert_to=$("tls-email").value;}
  if(action==="enroll"||action==="activate")body.delivery_confirmed=action==="enroll"?$("tls-delivery").checked:$("tls-enrollment").checked;
  tlsBusy=true;tlsControls();$("tls-message").textContent="Aguardando resultado da operação...";
  try{
    const queued=await post("/api/admin/security/controller-tls",body);
    if(!queued?._ok){$("tls-message").textContent="Solicitação não aceita: "+(queued?.error||"serviço indisponível");return;}
    const requestId=queued.request_id;
    // Enrollment may run the existing Certbot dry-run (up to nine minutes).
    for(let i=0;i<135;i++){
      await new Promise(resolve=>setTimeout(resolve,4000));
      const data=await tlsRefresh();
      if(data?.receipt?.request_id===requestId){
        $("tls-message").textContent=data.receipt.status==="completed"?"Operação concluída.":"Operação bloqueada: "+(data.receipt.code||"consulte o registro operacional");
        if(action==="configure"){$("tls-email").value="";$("tls-delivery").checked=false;$("tls-enrollment").checked=false;}
        if(action==="test-alert"){$("tls-delivery").checked=false;$("tls-enrollment").checked=false;}
        return;
      }
    }
    $("tls-message").textContent="Resultado ainda indisponível. Atualize o estado antes de solicitar novamente.";
  }finally{tlsBusy=false;tlsControls();}
}
document.addEventListener("DOMContentLoaded",()=>{
  if(!$("tls-refresh"))return;
  const actions={"tls-refresh":"status","tls-configure":"configure","tls-test":"test-alert","tls-enroll":"enroll","tls-activate":"activate","tls-disable":"disable"};
  Object.entries(actions).forEach(([id,action])=>$(id).addEventListener("click",()=>tlsAction(action)));
  ["tls-profile","tls-email","tls-delivery","tls-enrollment"].forEach(id=>$(id).addEventListener("input",tlsControls));
  tlsRefresh();
});
