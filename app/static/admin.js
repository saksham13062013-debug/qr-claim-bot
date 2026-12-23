let csrf="", me=null, tab="dashboard";
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function api(path,opts={},retry=1){
  const ctl=new AbortController(); const t=setTimeout(()=>ctl.abort(),10000);
  try{
    const r=await fetch(path,{...opts,signal:ctl.signal,headers:{"Content-Type":"application/json","X-CSRF-Token":csrf,...(opts.headers||{})}});
    clearTimeout(t);
    if(r.status===401){showLogin();throw new Error("Session expired, login again");}
    const data=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(data.detail||("HTTP "+r.status));
    return data;
  }catch(e){clearTimeout(t); if(retry>0&&e.name==="AbortError")return api(path,opts,retry-1); throw e;}
}
function banner(msg){$("#banner").textContent=msg||"";}
function showLogin(){$("#login").classList.remove("hidden");$("#app").classList.add("hidden");}
const TABS=[["dashboard","📊 Dashboard"],["users","👥 Users"],["qr","🔳 QR Tasks"],["claims","🎯 Claims"],
["withdrawals","💸 Withdrawals"],["channels","📺 Channels"],["broadcast","📢 Broadcast"],["tickets","🆘 Tickets"],
["settings","⚙️ Settings"],["buttons","🔘 Buttons"],["templates","📝 Templates"],["groups","👨‍👩‍👧 Groups"],
["admins","🛡 Admins"],["audit","🧾 Audit"]];
function renderNav(){$("#nav").innerHTML=TABS.map(([k,l])=>`<button data-tab="${k}" class="${k===tab?"active":""}">${l}</button>`).join("");
 document.querySelectorAll("[data-tab]").forEach(b=>b.onclick=()=>{tab=b.dataset.tab;$("#nav").classList.remove("open");renderNav();load();});}
$("#menuBtn").onclick=()=>$("#nav").classList.toggle("open");
$("#loginForm").onsubmit=async e=>{e.preventDefault();try{
  const d=await api("/api/auth/login",{method:"POST",body:JSON.stringify({username:$("#u").value,password:$("#p").value})});
  csrf=d.csrf;me=d;start();}catch(err){$("#loginErr").textContent=err.message;}};
$("#logout").onclick=async()=>{await api("/api/auth/logout",{method:"POST"}).catch(()=>{});showLogin();};
function confirmBox(text){return new Promise(res=>{$("#modalBody").innerHTML=`<p>${esc(text)}</p>`;$("#modal").classList.remove("hidden");
 $("#modalOk").onclick=()=>{$("#modal").classList.add("hidden");res(true);};
 $("#modalCancel").onclick=()=>{$("#modal").classList.add("hidden");res(false);};});}
async function act(fn,msg){try{banner("");await fn();if(msg)banner("");load();}catch(e){banner(e.message);}}
function table(items,cols,actions){
 if(!items.length)return "<p>No records.</p>";
 return `<div class="tablewrap"><table><tr>${cols.map(c=>`<th>${c}</th>`).join("")}<th>Actions</th></tr>`+
 items.map(r=>`<tr>${cols.map(c=>`<td>${esc(r[c])}</td>`).join("")}<td>${actions?actions(r):""}</td></tr>`).join("")+"</table></div>";}
function pager(total,page){return `<div class="row"><span>Total ${total} · Page ${page}</span>
 <button onclick="goPage(${page-1})" ${page<=1?"disabled":""}>← Prev</button>
 <button onclick="goPage(${page+1})">Next →</button></div>`;}
let page=1; window.goPage=p=>{page=Math.max(1,p);load();};
async function load(){
 banner(""); const v=$("#view"); v.innerHTML="Loading…";
 try{
  if(tab==="dashboard"){const d=await api("/api/dashboard");
    const cards=[["Users",d.users],["Users today",d.users_today],["QR available",d.qr_available],["QR total",d.qr_total],
    ["Pending claims",d.claims_pending],["Pending withdrawals",d.withdrawals_pending],["Open tickets",d.tickets_open],
    ["Credited","$"+(d.credited_cents/100).toFixed(2)],["Paid out","$"+(d.paid_cents/100).toFixed(2)],
    ["Wallet liability","$"+(d.wallet_cents/100).toFixed(2)]];
    v.innerHTML=`<h2>Dashboard</h2><div class="grid">${cards.map(([l,n])=>`<div class="card stat"><span>${l}</span><b>${n}</b></div>`).join("")}</div>
    <div class="row">${["users","claims","withdrawals","qr","audit"].map(k=>`<a href="/api/export/${k}.csv"><button>⬇ ${k}.csv</button></a>`).join("")}</div>`;}
  else if(tab==="users"){const q=$("#q")?.value||"";const d=await api(`/api/users?page=${page}&q=${encodeURIComponent(q)}`);
    v.innerHTML=`<h2>Users</h2><div class="row"><input id="q" placeholder="Search username / telegram id" value="${esc(q)}"><button class="primary" onclick="page=1;load()">Search</button></div>`+
    table(d.items,["id","telegram_id","username","first_name","balance","status","is_admin"],r=>
     `<button onclick="patchUser(${r.id},'${r.status==="banned"?"active":"banned"}')">${r.status==="banned"?"Unban":"Ban"}</button>
      <button onclick="patchUser(${r.id},null,${r.is_admin?0:1})">${r.is_admin?"Remove admin":"Make admin"}</button>`)+pager(d.total,d.page);}
  else if(tab==="qr"){const d=await api(`/api/qr?page=${page}`);
    v.innerHTML=`<h2>QR Tasks</h2><form id="qrForm" class="card"><div class="grid">
     <label>App<input name="app_name"></label><label>Reward USD<input name="reward_usd" placeholder="0.50" required></label>
     <label>Expiry minutes<input name="expiry_minutes" type="number" value="60"></label>
     <label>Payment link<input name="payment_link"></label><label>Campaign<input name="campaign"></label>
     <label>Description<input name="description"></label><label>Schedule (ISO, optional)<input name="scheduled_at" placeholder="2026-12-25T10:00:00Z"></label>
     <label>QR image<input name="image" type="file" accept="image/*"></label></div>
     <div class="row"><label><input type="checkbox" name="notify" style="width:auto"> Notify all users</label>
     <button class="success">Create QR</button></div></form>`+
    table(d.items,["id","code","app_name","reward","status","campaign","expires_at"],r=>
     `<button onclick="qrAct(${r.id},'notify')">📣 Notify</button><button onclick="qrAct(${r.id},'clone')">Clone</button>
      <button class="danger" onclick="qrAct(${r.id},'disable')">Disable</button>`)+pager(d.total,d.page);
    $("#qrForm").onsubmit=async e=>{e.preventDefault();const f=new FormData(e.target);
      const body={app_name:f.get("app_name"),reward_usd:f.get("reward_usd"),expiry_minutes:+f.get("expiry_minutes"),
        payment_link:f.get("payment_link"),campaign:f.get("campaign"),description:f.get("description"),
        scheduled_at:f.get("scheduled_at")||null,notify:!!f.get("notify")};
      await act(async()=>{const qr=await api("/api/qr",{method:"POST",body:JSON.stringify(body)});
        const img=f.get("image"); if(img&&img.size){const fd=new FormData();fd.append("file",img);
          const r=await fetch(`/api/qr/${qr.id}/image`,{method:"POST",headers:{"X-CSRF-Token":csrf},body:fd});
          if(!r.ok)throw new Error("QR created but image upload failed");}});};}
  else if(tab==="claims"){const d=await api(`/api/claims?page=${page}`);
    v.innerHTML="<h2>Claims</h2>"+table(d.items,["id","qr_id","user_id","reward","status","proof_text","created_at"],r=>
     ["approved","hold","rejected"].map(x=>`<button class="${x==="approved"?"success":x==="rejected"?"danger":""}" onclick="decide('claims',${r.id},'${x}')">${x}</button>`).join(" "))+pager(d.total,d.page);}
  else if(tab==="withdrawals"){const d=await api(`/api/withdrawals?page=${page}`);
    v.innerHTML="<h2>Withdrawals</h2>"+table(d.items,["id","user_id","amount","method","destination","status","created_at"],r=>
     `<button class="success" onclick="decide('withdrawals',${r.id},'paid')">Paid</button>
      <button class="danger" onclick="decide('withdrawals',${r.id},'rejected')">Reject+Refund</button>`)+pager(d.total,d.page);}
  else if(tab==="channels"){const d=await api("/api/channels");
    v.innerHTML=`<h2>Force-Join Channels</h2><form id="chForm" class="card"><div class="grid">
     <label>Chat ID<input name="chat_id" required placeholder="-1001234567890"></label><label>Title<input name="title"></label>
     <label>Invite link<input name="invite_link" placeholder="https://t.me/..."></label>
     <label>Scope<select name="scope"><option>bot</option><option>group</option></select></label></div>
     <div class="row"><button class="success">Add</button></div></form>`+
     table(d,["id","chat_id","title","invite_link","scope","is_active"],r=>`<button class="danger" onclick="delChannel(${r.id})">Delete</button>`);
    $("#chForm").onsubmit=e=>{e.preventDefault();const f=new FormData(e.target);
      act(()=>api("/api/channels",{method:"POST",body:JSON.stringify(Object.fromEntries(f))}));};}
  else if(tab==="broadcast"){const d=await api("/api/broadcasts");
    v.innerHTML=`<h2>Broadcast (DM users only)</h2><form id="bcForm" class="card">
     <label>Kind<select name="kind"><option>text</option><option>photo</option><option>video</option></select></label>
     <label>Text / caption<textarea name="text" rows="4"></textarea></label>
     <label>Media file_id (photo/video — or use Telegram /admin broadcast to upload)<input name="file_id"></label>
     <label>URL buttons, one per line: Label | https://…<textarea name="buttons" rows="2"></textarea></label>
     <div class="row"><button class="primary">Send Broadcast</button>
     <button type="button" class="danger" onclick="delBroadcast()">Delete Last Broadcast</button></div></form>`+
     table(d.items,["id","kind","sent","failed","created_at"],null);
    $("#bcForm").onsubmit=async e=>{e.preventDefault();const f=new FormData(e.target);
      if(!await confirmBox("Send this broadcast to all active users?"))return;
      const buttons=(f.get("buttons")||"").split("\n").filter(x=>x.includes("|")).map(x=>{const[a,b]=x.split("|");return{text:a.trim(),url:b.trim()};});
      act(async()=>{await api("/api/broadcast",{method:"POST",body:JSON.stringify({kind:f.get("kind"),text:f.get("text"),file_id:f.get("file_id"),buttons})});
        banner("Broadcast queued in background.");});};}
  else if(tab==="tickets"){const d=await api(`/api/tickets?page=${page}`);
    v.innerHTML="<h2>Tickets</h2>"+table(d.items,["id","user_id","message","status","created_at"],r=>
     `<button onclick="replyTicket(${r.id})">Reply</button>`)+pager(d.total,d.page);}
  else if(tab==="settings"){const d=await api("/api/settings");
    v.innerHTML=`<h2>Settings</h2><form id="setForm" class="card">${Object.entries(d).map(([k,val])=>
     `<label>${k}<input name="${k}" value="${esc(val)}"></label>`).join("")}
     <div class="row"><button class="success">Save Settings</button></div></form>`;
    $("#setForm").onsubmit=e=>{e.preventDefault();act(()=>api("/api/settings",{method:"PUT",
      body:JSON.stringify(Object.fromEntries(new FormData(e.target)))}));};}
  else if(tab==="buttons"){const d=await api("/api/buttons");
    v.innerHTML="<h2>Button Labels</h2><p>Style: primary=blue, success=green, danger=red. Premium emoji ID persists and applies on next /start.</p>"+
     Object.entries(d).map(([k,b])=>`<div class="card" style="margin-bottom:10px"><b>${k}</b><div class="row">
      <input id="bl-${k}" value="${esc(b.label)}"><select id="bs-${k}">
      ${["","primary","success","danger"].map(s=>`<option ${s===b.style?"selected":""}>${s}</option>`).join("")}</select>
      <input id="be-${k}" placeholder="premium emoji id" value="${esc(b.premium_emoji_id)}">
      <button class="success" onclick="saveButton('${k}')">Save</button></div></div>`).join("");}
  else if(tab==="templates"){const d=await api("/api/templates");
    v.innerHTML="<h2>Message Templates</h2><p>Premium emoji markup: [[emoji:ID:🔥]]</p>"+
     Object.entries(d).map(([k,t])=>`<div class="card" style="margin-bottom:10px"><b>${k}</b>
      <textarea id="tp-${k}" rows="3">${esc(t)}</textarea><div class="row">
      <button class="success" onclick="saveTemplate('${k}')">Save</button></div></div>`).join("");}
  else if(tab==="groups"){const d=await api("/api/groups");
    v.innerHTML="<h2>Groups</h2>"+table(d,["chat_id","title","antilink","antiflood"],r=>
     `<button onclick="toggleGroup(${r.chat_id},'antilink',${!r.antilink})">Antilink ${r.antilink?"off":"on"}</button>
      <button onclick="toggleGroup(${r.chat_id},'antiflood',${!r.antiflood})">Antiflood ${r.antiflood?"off":"on"}</button>`);}
  else if(tab==="admins"){const d=await api("/api/admins");
    v.innerHTML=`<h2>Admins / Roles</h2><form id="admForm" class="card"><div class="grid">
     <label>Username<input name="username" required></label><label>Password<input name="password" type="password" required></label>
     <label>Role<select name="role"><option>manager</option><option>admin</option><option>viewer</option><option>owner</option></select></label>
     <label>Telegram ID (for /admin panel)<input name="telegram_id" type="number"></label></div>
     <div class="row"><button class="success">Create Admin</button></div></form>`+
     table(d,["id","username","role","telegram_id","is_active"],r=>
      `<button onclick="patchAdmin(${r.id},${!r.is_active})">${r.is_active?"Disable":"Enable"}</button>`);
    $("#admForm").onsubmit=e=>{e.preventDefault();const o=Object.fromEntries(new FormData(e.target));
      o.telegram_id=o.telegram_id?+o.telegram_id:null;
      act(()=>api("/api/admins",{method:"POST",body:JSON.stringify(o)}));};}
  else if(tab==="audit"){const d=await api(`/api/audit?page=${page}`);
    v.innerHTML="<h2>Audit Log</h2>"+table(d.items,["id","actor","action","detail","created_at"],null)+pager(d.total,d.page);}
 }catch(e){v.innerHTML=`<div class="card"><p class="err">${esc(e.message)}</p><button class="primary" onclick="load()">Retry</button></div>`;}
}
window.patchUser=(id,status,isAdmin)=>act(()=>api(`/api/users/${id}`,{method:"PATCH",
 body:JSON.stringify({status:status||undefined,is_admin:isAdmin===undefined?undefined:!!isAdmin})}));
window.qrAct=(id,a)=>act(()=>api(`/api/qr/${id}/${a}`,{method:"POST",body:"{}"}));
window.decide=async(kind,id,decision)=>{if(!await confirmBox(`${decision} #${id}?`))return;
 act(()=>api(`/api/${kind}/${id}/decide`,{method:"POST",body:JSON.stringify({decision})}));};
window.delChannel=id=>act(()=>api(`/api/channels/${id}`,{method:"DELETE"}));
window.delBroadcast=async()=>{if(await confirmBox("Delete last broadcast messages?"))
 act(()=>api("/api/broadcast/delete-last",{method:"POST",body:"{}"}));};
window.replyTicket=id=>{const reply=prompt("Reply to user:");if(reply)
 act(()=>api(`/api/tickets/${id}/reply`,{method:"POST",body:JSON.stringify({reply})}));};
window.saveButton=k=>act(()=>api(`/api/buttons/${k}`,{method:"PUT",body:JSON.stringify({
 label:$("#bl-"+k).value,style:$("#bs-"+k).value,premium_emoji_id:$("#be-"+k).value})}));
window.saveTemplate=k=>act(()=>api(`/api/templates/${k}`,{method:"PUT",
 body:JSON.stringify({text:$("#tp-"+k).value})}));
window.toggleGroup=(id,f,val)=>act(()=>api(`/api/groups/${id}`,{method:"PUT",body:JSON.stringify({[f]:val})}));
window.patchAdmin=(id,active)=>act(()=>api(`/api/admins/${id}`,{method:"PATCH",body:JSON.stringify({is_active:active})}));
function start(){$("#login").classList.add("hidden");$("#app").classList.remove("hidden");
 $("#who").textContent=`${me.username} · ${me.role}`;renderNav();load();}
(async()=>{try{me=await api("/api/auth/me");csrf=me.csrf;start();}catch(e){showLogin();}})();
