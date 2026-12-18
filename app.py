import os, io, re, time, uuid, json, zipfile
import requests
from flask import Flask, request, jsonify, render_template_string, Response
from core import (
    CERT_DIR, state, state_lock, cache_lock, ai_lock,
    global_qcache, dead_pairs, save_qcache, save_state, log, get_cert
)
from worker import ensure_manager_running, kick_queue

app = Flask(__name__)
ensure_manager_running()

def set_base_url(req):
    env_u = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if env_u: state["base_url"] = env_u; return
    host = (req.host or "").strip()
    if host and "127.0.0.1" not in host and "localhost" not in host:
        sc = "https" if "onrender.com" in host else req.headers.get("X-Forwarded-Proto", "https")
        state["base_url"] = f"{sc}://{host}".rstrip("/")

HTML = r"""<!DOCTYPE html><html lang="am"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DL Bot Pro v8 LockGuard</title><style>
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,sans-serif;background:#eef2f7;margin:0;padding:10px;color:#1e293b}
.card{max-width:580px;margin:auto;background:#fff;padding:15px;border-radius:16px;box-shadow:0 4px 18px rgba(15,23,42,.08)}
.top{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px}
h2{margin:0;color:#1d4ed8;font-size:17px}.pill{font-size:11px;font-weight:700;padding:4px 9px;border-radius:99px;background:#dcfce7;color:#166534;border:1px solid #86efac}
.pill.paused{background:#fee2e2;color:#991b1b;border-color:#fca5a5}
.banner{padding:8px 10px;border-radius:9px;font-size:12px;font-weight:700;background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;margin-bottom:8px;line-height:1.4}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-bottom:8px}
.st{background:#f8fafc;border:1px solid #e2e8f0;border-radius:9px;padding:7px 4px;text-align:center;font-size:11px;color:#475569}.st b{display:block;font-size:15px;color:#0f172a;margin-top:2px}
.row{display:flex;gap:6px;margin-top:8px}.sec{background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:10px;margin-top:10px}
.sec.lock-sec{background:#fdf4ff;border:1.5px solid #d946ef}
.sec h3{margin:0 0 7px;font-size:13.5px;color:#0f172a;display:flex;justify-content:space-between;align-items:center;gap:6px}
.tabs{display:flex;gap:6px;margin:10px 0 4px}.tab{flex:1;padding:9px;border:none;border-radius:10px;font-weight:800;font-size:12.5px;cursor:pointer;background:#e2e8f0;color:#334155}
.tab.active{background:#1d4ed8;color:#fff}.tab.lactive{background:#a21caf;color:#fff}
label{display:block;font-size:12.5px;font-weight:700;margin-top:8px}
input[type=text],input[type=password],textarea,select{width:100%;padding:9px;margin-top:4px;border:1px solid #cbd5e1;border-radius:8px;font-size:13.5px;background:#fff}
.btn{flex:1;padding:10px 8px;border:none;border-radius:8px;font-weight:700;font-size:13px;color:#fff;cursor:pointer;text-align:center;text-decoration:none;display:inline-block}
.b-blue{background:#2563eb}.b-grn{background:#16a34a}.b-red{background:#dc2626}.b-teal{background:#0f766e}.b-slate{background:#475569}.b-purp{background:#7c3aed}.b-amb{background:#d97706}.b-mag{background:#a21caf}
.chk{display:flex;align-items:center;gap:8px;margin-top:8px;font-size:12px;font-weight:500}.chk input{width:auto;margin:0}
.kbadge{font-size:11.5px;font-weight:700;padding:3px 8px;border-radius:99px;background:#fee2e2;color:#991b1b}.kbadge.ok{background:#dcfce7;color:#166534}
.acc{background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:10px;margin-bottom:8px}
.acc.done{border-color:#22c55e;background:#f0fdf4}.acc.running{border-color:#3b82f6;background:#eff6ff}.acc.error{border-color:#ef4444;background:#fef2f2}
.acc-head{display:flex;justify-content:space-between;align-items:flex-start;gap:6px}
.acc-name{font-size:14px;font-weight:800;color:#0f172a}.acc-email{font-size:11.5px;color:#64748b;word-break:break-all}
.tag{font-size:11px;font-weight:700;padding:3px 8px;border-radius:99px;white-space:nowrap;background:#e2e8f0;color:#334155}
.tag.running{background:#dbeafe;color:#1d4ed8}.tag.done{background:#dcfce7;color:#15803d}.tag.error{background:#fee2e2;color:#b91c1c}
.acc-step{font-size:12px;color:#1e40af;margin-top:5px;font-weight:600}.acc-meta{font-size:11.5px;color:#475569;margin-top:4px}
.acc-acts{display:flex;gap:6px;margin-top:7px}.sm-btn{padding:6px 10px;border:none;border-radius:6px;font-size:11.5px;font-weight:700;color:#fff;cursor:pointer}
.citem{background:#fff;padding:9px;border-radius:9px;margin-bottom:7px;border:1px solid #fde68a;font-size:12.5px}
.cact{display:flex;gap:6px;margin-top:6px}.cact a{flex:1;text-align:center;padding:7px;color:#fff;text-decoration:none;border-radius:6px;font-weight:700;font-size:12px}
#logs{margin-top:10px;background:#0f172a;color:#4ade80;padding:10px;border-radius:10px;font-family:monospace;font-size:11.5px;height:220px;overflow-y:auto;white-space:pre-wrap;word-break:break-word}
</style></head><body><div class="card">
<div class="top"><h2>🚀 DL Bot Pro v8 LockGuard</h2><span id="pill" class="pill">🟢 24/7 ON</span></div>
<div class="banner">🎯 ዋናው ቦት (3 My Courses + PDF) እንዳለ ነው! አዲስ <b>🔒 ቁልፍ መፍቻ ብቻ</b> ክፍል ተጨምሯል (Course 2 ላይ የቀሩትን ቁልፎች ብቻ ለብቻ ፈትሾ ይፈታል!)</div>
<div class="stats">
  <div class="st">🧠 መልሶች<b id="s-cc">0</b></div>
  <div class="st">⚡ እየሰሩ<b id="s-run">0</b></div>
  <div class="st">🔒 ቁልፍ<b id="s-lrun">0</b></div>
  <div class="st">🎓 PDF<b id="s-pdf">0</b></div>
</div>
<div class="row">
  <a class="btn b-teal" href="/export_cache" download="dl_bot_answers.json">💾 Backup አውርድ</a>
  <label class="btn b-slate" style="margin:0">📂 Backup ጫን<input type="file" accept=".json" style="display:none" onchange="impCache(this)"></label>
</div>

<div class="tabs">
  <button id="tab-main" class="tab active" onclick="showTab('main')">🚀 ዋናው ቦት (3 ኮርስ)</button>
  <button id="tab-lock" class="tab" onclick="showTab('lock')">🔒 ቁልፍ መፍቻ ብቻ</button>
</div>

<div id="panel-main">
  <div class="sec">
    <h3>➕ አዲስ አካውንት ጨምር (ዋናው 3-ኮርስ ቦት)</h3>
    <div class="row" style="margin-top:0">
      <input id="in-email" type="text" placeholder="Email (user@gmail.com)" autocomplete="off">
      <input id="in-pass" type="password" placeholder="Password" autocomplete="new-password">
    </div>
    <div class="row">
      <button class="btn b-grn" onclick="addOne()">➕ ጨምርና ጀምር</button>
      <button class="btn b-purp" onclick="togBulk('bulk-box')">📋 በብዛት ለጥፍ</button>
    </div>
    <div id="bulk-box" style="display:none;margin-top:8px">
      <textarea id="bulk-txt" rows="3" placeholder="user1@gmail.com,pass123&#10;user2@gmail.com,pass456"></textarea>
      <button class="btn b-blue" style="width:100%;margin-top:6px" onclick="addBulk()">🚀 ሁሉንም ጨምር</button>
    </div>
  </div>
  <div class="sec" style="background:#eff6ff;border-color:#93c5fd">
    <h3>📊 የዋናው ቦት አካውንቶች <button class="sm-btn b-red" onclick="clearDone()">🧹 ያለቁትን አጽዳ</button></h3>
    <div id="acc-list"><div style="font-size:12px;color:#64748b">ገና የገባ አካውንት የለም።</div></div>
  </div>
  <div id="certs-box" class="sec" style="display:none;background:#fef3c7;border-color:#f59e0b">
    <h3>🎓 የተገኙ ሰርተፍኬቶች (<span id="c-cnt">0</span>) <a class="sm-btn b-amb" style="text-decoration:none" href="/download_all_zip">📦 ሁሉንም ZIP</a></h3>
    <div id="cert-list"></div>
  </div>
</div>

<div id="panel-lock" style="display:none">
  <div class="sec lock-sec">
    <h3>🔒 ቁልፍ መፍቻ ብቻ (ኖትና PDF ይዘላል — ፈጣን!)</h3>
    <div style="font-size:11.5px;color:#701a75;margin-bottom:6px">የተቆለፉ Quizዎችን ብቻ (እንደ Course 2 Module 3/4 Self-check) ፈትሾ እስኪከፈቱ ድረስ ይሰራቸዋል!</div>
    <label>የትኛው ኮርስ ይፈተሽ?</label>
    <select id="lk-target">
      <option value="c2" selected>Course 2 ብቻ (id=3 — ምርጥ)</option>
      <option value="c1">Course 1 ብቻ (id=2)</option>
      <option value="c3">Course 3 ብቻ (id=4)</option>
      <option value="all">3ቱንም ኮርሶች (C1 + C2 + C3)</option>
    </select>
    <div class="row">
      <input id="lk-email" type="text" placeholder="Email (user@gmail.com)" autocomplete="off">
      <input id="lk-pass" type="password" placeholder="Password" autocomplete="new-password">
    </div>
    <div class="row">
      <button class="btn b-mag" onclick="addLockOne()">🔒 ጨምርና ፍታ</button>
      <button class="btn b-purp" onclick="togBulk('lk-bulk-box')">📋 በብዛት ለጥፍ</button>
    </div>
    <div class="row">
      <button class="btn b-teal" style="font-size:12px" onclick="copyFromMain()">📥 ከዋናው አካውንቶች አምጣ</button>
      <button id="btn-lpause" class="btn b-amb" style="font-size:12px" onclick="toggleLockPause()">⏸️ ቁልፍ አቁም</button>
    </div>
    <div id="lk-bulk-box" style="display:none;margin-top:8px">
      <textarea id="lk-bulk-txt" rows="3" placeholder="user1@gmail.com,pass123&#10;user2@gmail.com,pass456"></textarea>
      <button class="btn b-mag" style="width:100%;margin-top:6px" onclick="addLockBulk()">🚀 ሁሉንም ቁልፍ መፍቻ ጨምር</button>
    </div>
  </div>
  <div class="sec lock-sec" style="background:#faf5ff">
    <h3>🔓 የቁልፍ መፍቻ ሁኔታ <button class="sm-btn b-red" onclick="clearLockDone()">🧹 ያለቁትን አጽዳ</button></h3>
    <div id="lk-list"><div style="font-size:12px;color:#64748b">ገና የገባ አካውንት የለም።</div></div>
  </div>
</div>

<div class="sec">
  <h3>⚙️ የጋራ ቅንብር (API Keys እና ፍጥነት) <span id="kbadge" class="kbadge">🔑 0 Key</span></h3>
  <label>API Keys (Groq <code>gsk_...</code> / OpenRouter <code>sk-or-...</code> / Gemini <code>AIza...</code>):</label>
  <textarea id="in-keys" rows="2" placeholder="gsk_...&#10;sk-or-...&#10;AIza..."></textarea>
  <div class="row">
    <select id="in-conc" style="flex:1.2">
      <option value="2">2 ሰው በአንድ ጊዜ</option>
      <option value="3">3 ሰው በአንድ ጊዜ</option>
      <option value="5" selected>5 ሰው በአንድ ጊዜ (ፈጣን)</option>
      <option value="8">8 ሰው በአንድ ጊዜ (እጅግ ፈጣን)</option>
    </select>
    <button class="btn b-blue" style="flex:0.8" onclick="saveCfg()">💾 ቅንብር አስቀምጥ</button>
  </div>
  <label class="chk"><input id="autodl" type="checkbox" checked><span>⬇️ ሰርተፍኬት ሲያልቅ በራሱ አውርድ (Auto-Download)</span></label>
  <div class="row">
    <button id="btn-pause" class="btn b-amb" onclick="togglePause()">⏸️ ዋናውን አቁም</button>
    <button class="btn b-slate" onclick="testConn()">🔍 ግንኙነት ፈትሽ</button>
  </div>
</div>

<div id="logs"></div>
</div>
<script>
const $=id=>document.getElementById(id);
const adSet=new Set(JSON.parse(localStorage.getItem('dlpro_autodl')||'[]'));
const ACC_STORE='dlpro_accounts_v2', LK_STORE='dlpro_lock_accounts_v1';
let pausedNow=false, lPausedNow=false, lA='', lLA='', lC='', lL='', busy=false, syncedOnce=false;

function showTab(t){
  const isL=(t==='lock');
  $('panel-main').style.display=isL?'none':'block';
  $('panel-lock').style.display=isL?'block':'none';
  $('tab-main').className='tab'+(isL?'':' active');
  $('tab-lock').className='tab'+(isL?' lactive':'');
  localStorage.setItem('dlpro_tab',t);
}

function _loadArr(k){try{const a=JSON.parse(localStorage.getItem(k)||'[]');return Array.isArray(a)?a:[];}catch(e){return [];}}
function _saveArr(k,a){localStorage.setItem(k,JSON.stringify(a));}
function _addLocal(k,items){
  const cur=_loadArr(k), seen=new Set(cur.map(x=>x.email.toLowerCase()));
  items.forEach(it=>{
    const em=(it.email||'').trim(), pw=(it.password||'').trim();
    if(!em||!pw) return;
    const key=em.toLowerCase();
    if(seen.has(key)){const idx=cur.findIndex(x=>x.email.toLowerCase()===key);if(idx>=0)cur[idx]={...cur[idx],...it};}
    else{seen.add(key);cur.push({...it,email:em,password:pw});}
  });
  _saveArr(k,cur);
}
function _delLocal(k,em){_saveArr(k,_loadArr(k).filter(x=>x.email.toLowerCase()!==(em||'').toLowerCase()));}

(function init(){
  const k=localStorage.getItem('dlpro_keys'); if(k) $('in-keys').value=k;
  const c=localStorage.getItem('dlpro_conc'); if(c) $('in-conc').value=c;
  const ad=localStorage.getItem('dlpro_ad'); if(ad!==null) $('autodl').checked=(ad==='1');
  const tb=localStorage.getItem('dlpro_tab'); if(tb==='lock') showTab('lock');
  $('in-keys').addEventListener('input',()=>localStorage.setItem('dlpro_keys',$('in-keys').value));
  $('in-conc').addEventListener('change',()=>localStorage.setItem('dlpro_conc',$('in-conc').value));
  $('autodl').onchange=e=>localStorage.setItem('dlpro_ad',e.target.checked?'1':'0');
})();

function togBulk(id){$(id).style.display=$(id).style.display==='block'?'none':'block';}
function parseBulk(raw){
  const out=[];
  raw.split(/\r?\n/).forEach(l=>{
    const p=l.trim().split(/[,:|;\t]+/);
    if(p.length>=2&&p[0].trim()) out.push({email:p[0].trim(),password:p.slice(1).join(',').trim()});
  });
  return out;
}

async function saveCfg(silent=false){
  const keys=$('in-keys').value.trim(), conc=+$('in-conc').value||5;
  localStorage.setItem('dlpro_keys',keys); localStorage.setItem('dlpro_conc',conc);
  const r=await fetch('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({api_keys:keys,concurrency:conc})});
  const d=await r.json(); if(!silent) alert(d.message); poll();
}

async function addOne(){
  const email=$('in-email').value.trim(), password=$('in-pass').value.trim();
  if(!email||!password) return alert('Email እና Password ሙላ!');
  _addLocal(ACC_STORE,[{email,password}]); await saveCfg(true);
  const r=await fetch('/add_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts:[{email,password}]})});
  const d=await r.json(); if(d.ok){$('in-email').value='';$('in-pass').value='';} else alert(d.message);
  poll();
}
async function addBulk(){
  const accounts=parseBulk($('bulk-txt').value.trim());
  if(!accounts.length) return alert('በትክክል email,password ጻፍ!');
  _addLocal(ACC_STORE,accounts); await saveCfg(true);
  const r=await fetch('/add_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts})});
  const d=await r.json(); alert(d.message); if(d.ok){$('bulk-txt').value='';togBulk('bulk-box');}
  poll();
}
async function addLockOne(){
  const email=$('lk-email').value.trim(), password=$('lk-pass').value.trim(), target=$('lk-target').value;
  if(!email||!password) return alert('Email እና Password ሙላ!');
  _addLocal(LK_STORE,[{email,password,target}]); await saveCfg(true);
  const r=await fetch('/add_lock_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts:[{email,password}],target})});
  const d=await r.json(); if(d.ok){$('lk-email').value='';$('lk-pass').value='';} else alert(d.message);
  poll();
}
async function addLockBulk(){
  const target=$('lk-target').value, accounts=parseBulk($('lk-bulk-txt').value.trim());
  if(!accounts.length) return alert('በትክክል email,password ጻፍ!');
  _addLocal(LK_STORE,accounts.map(x=>({...x,target}))); await saveCfg(true);
  const r=await fetch('/add_lock_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts,target})});
  const d=await r.json(); alert(d.message); if(d.ok){$('lk-bulk-txt').value='';togBulk('lk-bulk-box');}
  poll();
}
async function copyFromMain(){
  const target=$('lk-target').value, mains=_loadArr(ACC_STORE);
  if(!mains.length) return alert('ዋናው ቦት ላይ የተቀመጠ አካውንት የለም!');
  _addLocal(LK_STORE,mains.map(x=>({...x,target}))); await saveCfg(true);
  const r=await fetch('/add_lock_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts:mains,target})});
  const d=await r.json(); alert(d.message); poll();
}

async function delAcc(id,em){_delLocal(ACC_STORE,em);await fetch('/delete_account/'+id,{method:'POST'});poll();}
async function retryAcc(id){await fetch('/retry_account/'+id,{method:'POST'});poll();}
async function clearDone(){const d=await(await fetch('/clear_done',{method:'POST'})).json();(d.removed_emails||[]).forEach(e=>_delLocal(ACC_STORE,e));poll();}

async function delLock(id,em){_delLocal(LK_STORE,em);await fetch('/delete_lock_account/'+id,{method:'POST'});poll();}
async function retryLock(id){await fetch('/retry_lock_account/'+id,{method:'POST'});poll();}
async function clearLockDone(){const d=await(await fetch('/clear_lock_done',{method:'POST'})).json();(d.removed_emails||[]).forEach(e=>_delLocal(LK_STORE,e));poll();}

async function togglePause(){await fetch('/pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:!pausedNow})});poll();}
async function toggleLockPause(){await fetch('/lock_pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:!lPausedNow})});poll();}
async function testConn(){alert((await(await fetch('/test')).json()).message);poll();}
async function impCache(inp){
  if(!inp.files||!inp.files[0]) return;
  const r=await fetch('/import_cache',{method:'POST',headers:{'Content-Type':'application/json'},body:await inp.files[0].text()});
  alert((await r.json()).message); inp.value=''; poll();
}

function renderList(elId, arr, isLock){
  const sm={queued:'⏳ ወረፋ',running:'⚡ እየሰራ',done:'✅ አለቀ!',error:'❌ ስህተት',paused:'⏸️ ቆሟል'};
  $(elId).innerHTML=arr.length?arr.map(a=>`
    <div class="acc ${a.status}">
      <div class="acc-head">
        <div>
          <div class="acc-name">👤 ${a.full_name||'ስም እየተነበበ...'} ${isLock?`<span style="font-size:10.5px;color:#86198f">[${(a.target||'c2').toUpperCase()}]</span>`:''}</div>
          <div class="acc-email">${a.email}</div>
        </div>
        <span class="tag ${a.status}">${sm[a.status]||a.status}</span>
      </div>
      <div class="acc-step">${a.error||a.step||''}</div>
      <div class="acc-meta">${isLock?`📝 የተሰራ Quiz: <b>${a.quizzes||0}</b> • 🔒 ቀሪ ቁልፍ: <b>${a.locks??0}</b>`:`📖 ኖት: <b>${a.notes||'0/0'}</b> • 📝 Quiz: <b>${a.quizzes||0}</b> • 🔒 ቁልፍ: <b>${a.locks||0}</b> • 🎓 PDF: <b>${a.certs_count||0}</b>`}</div>
      <div class="acc-acts">
        ${(a.status==='error'||a.status==='paused'||a.status==='done')?`<button class="sm-btn b-blue" onclick="${isLock?'retryLock':'retryAcc'}('${a.id}')">🔁 ዳግም ፈትሽ</button>`:''}
        <button class="sm-btn b-red" onclick='${isLock?'delLock':'delAcc'}(${JSON.stringify(a.id)},${JSON.stringify(a.email)})'>🗑️ አጥፋ</button>
      </div>
    </div>`).join(''):'<div style="font-size:12px;color:#64748b">ገና የገባ አካውንት የለም።</div>';
}

async function poll(){
  if(busy) return; busy=true;
  try{
    const d=await(await fetch('/status')).json();
    pausedNow=!!d.paused; lPausedNow=!!d.lock_paused;
    $('pill').className='pill'+(pausedNow&&lPausedNow?' paused':'');
    $('pill').textContent=pausedNow&&lPausedNow?'⏸️ ቆሟል':'🟢 24/7 ON';
    $('btn-pause').textContent=pausedNow?'▶️ ዋናውን ቀጥል':'⏸️ ዋናውን አቁም';
    $('btn-lpause').textContent=lPausedNow?'▶️ ቁልፍ ቀጥል':'⏸️ ቁልፍ አቁም';
    $('s-cc').textContent=d.cache_count||0;

    const kb=$('kbadge');
    kb.className='kbadge'+(d.api_keys_count>0?' ok':'');
    kb.textContent=d.api_keys_count>0?`🔑 ${d.api_keys_count} Key ዝግጁ`:'🔑 0 Key (አስገባ!)';

    const accs=d.accounts||[], lacks=d.lock_accounts||[];
    if(!syncedOnce){
      syncedOnce=true;
      const localK=$('in-keys').value.trim();
      if(d.api_keys_count===0 && localK) await saveCfg(true);
      else if(!localK && d.api_keys_text){$('in-keys').value=d.api_keys_text;localStorage.setItem('dlpro_keys',d.api_keys_text);}
      const sMain=new Set(accs.map(a=>(a.email||'').toLowerCase()));
      const missM=_loadArr(ACC_STORE).filter(x=>x.email&&x.password&&!sMain.has(x.email.toLowerCase()));
      if(missM.length) await fetch('/add_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts:missM,restored:true})});
      const sLock=new Set(lacks.map(a=>(a.email||'').toLowerCase()));
      const missL=_loadArr(LK_STORE).filter(x=>x.email&&x.password&&!sLock.has(x.email.toLowerCase()));
      if(missL.length) await fetch('/add_lock_accounts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts:missL,restored:true})});
    }

    $('s-run').textContent=accs.filter(a=>a.status==='running').length;
    $('s-lrun').textContent=lacks.filter(a=>a.status==='running'||a.status==='queued').length;
    $('s-pdf').textContent=$('c-cnt').textContent=(d.certs||[]).length;

    const aj=JSON.stringify(accs); if(aj!==lA){lA=aj;renderList('acc-list',accs,false);}
    const laj=JSON.stringify(lacks); if(laj!==lLA){lLA=laj;renderList('lk-list',lacks,true);}

    const cj=JSON.stringify(d.certs||[]);
    if(cj!==lC){
      lC=cj; $('certs-box').style.display=(d.certs&&d.certs.length)?'block':'none';
      $('cert-list').innerHTML=(d.certs||[]).map(c=>`
        <div class="citem"><b>👤 ${c.full_name||c.user}</b> — ${c.course}
          <div class="cact"><a class="b-blue" href="${c.view_url}" target="_blank">👁️ እይ</a><a class="b-grn" href="${c.url}" download="${c.filename||'cert.pdf'}">⬇️ PDF አውርድ</a></div>
        </div>`).join('');
      if($('autodl').checked)(d.certs||[]).forEach(c=>{
        if(c.is_pdf&&c.id&&!adSet.has(c.id)){
          adSet.add(c.id); localStorage.setItem('dlpro_autodl',JSON.stringify([...adSet]));
          const a=document.createElement('a'); a.href=c.url; a.download=c.filename||'cert.pdf';
          document.body.appendChild(a); a.click(); a.remove();
        }
      });
    }
    const lt=(d.logs||[]).join('\n');
    if(lt!==lL){lL=lt;const b=$('logs'),at=b.scrollHeight-b.scrollTop-b.clientHeight<50;b.textContent=lt;if(at)b.scrollTop=b.scrollHeight;}
  }catch(e){}finally{busy=false;}
}
setInterval(poll,2500); poll();
</script></body></html>"""

@app.route("/")
def index(): set_base_url(request); ensure_manager_running(); kick_queue(); return render_template_string(HTML)

@app.route("/ping")
def ping(): ensure_manager_running(); kick_queue(); return jsonify({"ok": True, "status": "alive"}), 200

@app.route("/config", methods=["POST"])
def config():
    set_base_url(request); ensure_manager_running()
    d = request.json or {}
    keys = [k.strip() for k in re.split(r"[\n,\s]+", d.get("api_keys", "")) if k.strip()]
    conc = max(1, min(10, int(d.get("concurrency") or 5)))
    with ai_lock:
        for k in keys: dead_pairs.discard(("KEY", k))
    with state_lock:
        if keys: state["api_keys"] = keys
        state["concurrency"] = conc
    save_state(); kick_queue()
    log(f"⚙️ ቅንብር ተቀምጧል ({len(state['api_keys'])} API Key • {conc} ሰዎች)")
    return jsonify({"ok": True, "message": f"✅ ቅንብሩ ተቀምጧል ({len(state['api_keys'])} API Keys • {conc} ሰዎች)!"})

@app.route("/add_accounts", methods=["POST"])
def add_accounts():
    set_base_url(request); ensure_manager_running()
    d = request.json or {}; restored = bool(d.get("restored")); added = 0
    with state_lock:
        ex = {a["email"].lower() for a in state["accounts"]}
        for item in (d.get("accounts") or []):
            em, pw = (item.get("email") or "").strip(), (item.get("password") or "").strip()
            if em and pw and em.lower() not in ex:
                ex.add(em.lower())
                state["accounts"].append({
                    "id": uuid.uuid4().hex[:8], "email": em, "password": pw, "full_name": "",
                    "status": "queued", "step": "ወረፋ ላይ...", "notes": "0/0", "quizzes": 0,
                    "locks": 0, "certs_count": 0, "error": "", "cancel": False
                })
                added += 1
        if added and not restored: state["paused"] = False
    save_state(); kick_queue()
    if added:
        log(f"🔄 {added} አካውንት ተመልሶ ቀጥሏል!" if restored else f"➕ {added} አካውንት ወደ ዋናው ቦት ተጨምሯል!")
        return jsonify({"ok": True, "message": f"✅ {added} አካውንት ተጨምሯል!"})
    return jsonify({"ok": False, "message": "አካውንቱ ቀድሞ በዝርዝሩ ውስጥ አለ!"})

@app.route("/add_lock_accounts", methods=["POST"])
def add_lock_accounts():
    set_base_url(request); ensure_manager_running()
    d = request.json or {}; restored = bool(d.get("restored"))
    def_target = (d.get("target") or "c2").lower()
    if def_target not in ("c1", "c2", "c3", "all"): def_target = "c2"
    added = 0
    with state_lock:
        ex = {a["email"].lower() for a in state["lock_accounts"]}
        for item in (d.get("accounts") or []):
            em, pw = (item.get("email") or "").strip(), (item.get("password") or "").strip()
            tg = (item.get("target") or def_target).lower()
            if tg not in ("c1", "c2", "c3", "all"): tg = "c2"
            if em and pw and em.lower() not in ex:
                ex.add(em.lower())
                state["lock_accounts"].append({
                    "id": uuid.uuid4().hex[:8], "email": em, "password": pw, "full_name": "",
                    "target": tg, "status": "queued", "step": "🔒 ቁልፍ ወረፋ ላይ...",
                    "quizzes": 0, "locks": 0, "init_locks": None, "error": "", "cancel": False
                })
                added += 1
        if added and not restored: state["lock_paused"] = False
    save_state(); kick_queue()
    if added:
        log(f"🔄 {added} ቁልፍ መፍቻ አካውንት ተመልሷል!" if restored else f"🔒➕ {added} አካውንት ወደ ቁልፍ መፍቻ [{def_target.upper()}] ተጨምሯል!")
        return jsonify({"ok": True, "message": f"✅ {added} አካውንት ወደ ቁልፍ መፍቻ ተጨምሯል!"})
    return jsonify({"ok": False, "message": "አካውንቱ ቀድሞ ቁልፍ መፍቻ ውስጥ አለ!"})

@app.route("/delete_account/<aid>", methods=["POST"])
def delete_account(aid):
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == aid: a["cancel"] = True
        state["accounts"] = [a for a in state["accounts"] if a["id"] != aid]
    save_state(); kick_queue(); log("🗑️ 1 ዋና አካውንት ተሰርዟል።"); return jsonify({"ok": True})

@app.route("/delete_lock_account/<aid>", methods=["POST"])
def delete_lock_account(aid):
    with state_lock:
        for a in state["lock_accounts"]:
            if a["id"] == aid: a["cancel"] = True
        state["lock_accounts"] = [a for a in state["lock_accounts"] if a["id"] != aid]
    save_state(); kick_queue(); log("🗑️ 1 ቁልፍ መፍቻ አካውንት ተሰርዟል።"); return jsonify({"ok": True})

@app.route("/retry_account/<aid>", methods=["POST"])
def retry_account(aid):
    ensure_manager_running()
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == aid: a["cancel"], a["status"], a["error"], a["step"] = False, "queued", "", "ዳግም ወረፋ ላይ..."
        state["paused"] = False
    save_state(); kick_queue(); return jsonify({"ok": True})

@app.route("/retry_lock_account/<aid>", methods=["POST"])
def retry_lock_account(aid):
    ensure_manager_running()
    with state_lock:
        for a in state["lock_accounts"]:
            if a["id"] == aid: a["cancel"], a["status"], a["error"], a["step"] = False, "queued", "", "🔒 ዳግም ፍተሻ ወረፋ ላይ..."
        state["lock_paused"] = False
    save_state(); kick_queue(); return jsonify({"ok": True})

@app.route("/clear_done", methods=["POST"])
def clear_done():
    with state_lock:
        rem = [a["email"] for a in state["accounts"] if a["status"] == "done"]
        state["accounts"] = [a for a in state["accounts"] if a["status"] != "done"]
    save_state(); log(f"🧹 {len(rem)} ያለቁ ዋና አካውንቶች ጸድተዋል።"); return jsonify({"ok": True, "removed_emails": rem})

@app.route("/clear_lock_done", methods=["POST"])
def clear_lock_done():
    with state_lock:
        rem = [a["email"] for a in state["lock_accounts"] if a["status"] == "done"]
        state["lock_accounts"] = [a for a in state["lock_accounts"] if a["status"] != "done"]
    save_state(); log(f"🧹 {len(rem)} ያለቁ ቁልፍ መፍቻ አካውንቶች ጸድተዋል።"); return jsonify({"ok": True, "removed_emails": rem})

@app.route("/pause", methods=["POST"])
def pause():
    ensure_manager_running(); d = request.json or {}
    with state_lock:
        state["paused"] = bool(d.get("paused", True))
        if not state["paused"]:
            for a in state["accounts"]:
                if a["status"] == "paused": a["status"], a["step"] = "queued", "ወረፋ ላይ..."
    save_state()
    if not state["paused"]: kick_queue()
    log("⏸️ ዋናው ቦት ለጊዜው ቆሟል።" if state["paused"] else "▶️ ዋናው ቦት ቀጥሏል!")
    return jsonify({"ok": True})

@app.route("/lock_pause", methods=["POST"])
def lock_pause():
    ensure_manager_running(); d = request.json or {}
    with state_lock:
        state["lock_paused"] = bool(d.get("paused", True))
        if not state["lock_paused"]:
            for a in state["lock_accounts"]:
                if a["status"] == "paused": a["status"], a["step"] = "queued", "🔒 ወረፋ ላይ..."
    save_state()
    if not state["lock_paused"]: kick_queue()
    log("⏸️ ቁልፍ መፍቻ ለጊዜው ቆሟል።" if state["lock_paused"] else "▶️ ቁልፍ መፍቻ ቀጥሏል!")
    return jsonify({"ok": True})

@app.route("/export_cache")
def export_cache():
    with cache_lock: raw = json.dumps(global_qcache, ensure_ascii=False)
    return Response(raw, mimetype="application/json", headers={"Content-Disposition": 'attachment; filename="dl_bot_answers.json"'})

@app.route("/import_cache", methods=["POST"])
def import_cache():
    try:
        inc = request.get_json(force=True)
        if not isinstance(inc, dict): return jsonify({"ok": False, "message": "ትክክለኛ JSON ፋይል አይደለም!"}), 400
        n = 0
        with cache_lock:
            for k, v in inc.items():
                if isinstance(v, dict): global_qcache[k] = v; n += 1
        save_qcache(); log(f"📂 {n} መልሶች ተጭነዋል (ጠቅላላ: {len(global_qcache)})")
        return jsonify({"ok": True, "message": f"✅ {n} መልሶች ተጭነዋል!"})
    except Exception as e: return jsonify({"ok": False, "message": str(e)}), 400

@app.route("/download_cert/<cid>")
def dl_cert(cid):
    it = get_cert(cid)
    return Response(it["data"], mimetype="application/pdf", headers={"Content-Disposition": f'attachment; filename="{it["filename"]}"'}) if it else ("አልተገኘም", 404)

@app.route("/view_cert/<cid>")
def vw_cert(cid):
    it = get_cert(cid)
    return Response(it["data"], mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{it["filename"]}"'}) if it else ("አልተገኘም", 404)

@app.route("/download_all_zip")
def dl_zip():
    with state_lock: cs = list(state["certs"])
    buf, n, used = io.BytesIO(), 0, set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for c in cs:
            it = get_cert(c["id"]) if c.get("is_pdf") else None
            if not it: continue
            fn = it["filename"]
            while fn in used: fn = f"{c['id'][:4]}_{fn}"
            used.add(fn); zf.writestr(fn, it["data"]); n += 1
    if not n: return "PDF የለም", 404
    return Response(buf.getvalue(), mimetype="application/zip", headers={"Content-Disposition": 'attachment; filename="All_Certificates.zip"'})

@app.route("/test")
def test_conn():
    try:
        t0 = time.time(); r = requests.get("https://digitalamhara.et/dl/login/index.php", timeout=20, verify=False)
        msg = f"✅ ግንኙነት ተሳክቷል! Status: {r.status_code} ({round(time.time()-t0, 2)}s)"; log(msg); return jsonify({"ok": True, "message": msg})
    except Exception as e: msg = f"❌ ስህተት: {e}"; log(msg); return jsonify({"ok": False, "message": msg})

@app.route("/status")
def status():
    ensure_manager_running(); kick_queue()
    with state_lock:
        with cache_lock: cc = len(global_qcache)
        safe_main = [{k: v for k, v in a.items() if k not in ("password", "cancel")} for a in state["accounts"]]
        safe_lock = [{k: v for k, v in a.items() if k not in ("password", "cancel")} for a in state["lock_accounts"]]
        return jsonify({
            "paused": state["paused"], "lock_paused": state["lock_paused"],
            "concurrency": state["concurrency"], "api_keys_count": len(state["api_keys"]),
            "api_keys_text": "\n".join(state["api_keys"]),
            "accounts": safe_main, "lock_accounts": safe_lock,
            "certs": state["certs"], "cache_count": cc, "logs": state["logs"][-150:]
        })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
