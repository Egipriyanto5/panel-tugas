#!/usr/bin/env python3
"""Panel Tugas real-time web dashboard (stdlib only, same process).

Served in a thread next to the Telegram bot. Password from .env
DASHBOARD_PASSWORD; if unset/placeholder the dashboard stays OFF.
Only account names/status/balances are exposed after login — never
sessions, cookies, accounts.json, or .env.
"""
import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import engine as eng
import ig
from collections import deque

SESSIONS = {}               # token -> {"csrf": str, "created": float}
SESSION_LOCK = threading.Lock()
SESSION_TTL = 7 * 86400
TELEGRAM_ON = False
EVENTS = deque(maxlen=50)   # (timestamp, text), newest last
EVENTS_LOCK = threading.Lock()


def record_event(text):
    with EVENTS_LOCK:
        EVENTS.append((time.time(), str(text)[:500]))


def status_dict(engine):
    store = engine.store
    s = store.settings
    now = time.time()
    accounts = []
    total = 0.0
    for a in list(store.accounts):
        rt = a.get("_rt") or {}
        bal = a.get("balance")
        if bal is not None and bal >= 0:
            total += bal
        state = eng.account_state(a)
        status = rt.get("status") or "antri"
        enabled = a.get("enabled", True) is not False
        if not enabled:
            status = "dimatikan"
        elif state != "LENGKAP" and status == "antri":
            status = state
        accounts.append({
            "nama": a["nama"],
            "enabled": enabled,
            "status": status,
            "state": state,
            "tugas": len([t for t in a.get("history", [])
                          if now - t < 86400]),
            "max_hari": s["max_hari"],
            "q": len(a.get("queue", [])),
            "a": a.get("approved", -1),
            "r": a.get("review", -1),
            "jeda_sisa": max(0, int(rt.get("jeda_sampai", 0) - now)),
            "balance": bal if (bal is not None and bal >= 0) else None,
            "target": rt.get("target", "-"),
            "info": rt.get("info", "") if status in (
                "macet", "STOP", "SESI MATI", "ERROR",
                "dimatikan") else "",
        })
    return {
        "running": bool(engine.running),
        "total_balance": round(total, 4),
        "settings": {"paralel": s["paralel"], "max_jam": s["max_jam"],
                     "max_hari": s["max_hari"],
                     "jeda_menit": s["jeda_menit"],
                     **eng.proxy_public(s), **eng.wd_public(s)},
        "accounts": accounts,
        "telegram_on": TELEGRAM_ON,
        "events": [{"time": int(t), "text": x}
                   for t, x in reversed(list(EVENTS))],
        "server_time": int(now),
    }


LOGIN_HTML = """<!doctype html><html lang="id"><head>
<meta charset="utf-8"><meta name="viewport"
content="width=device-width,initial-scale=1">
<title>Panel Tugas - Login</title><style>
*{box-sizing:border-box}body{margin:0;background:#070B12;color:#F2F6FA;
font-family:system-ui,sans-serif;display:flex;align-items:center;
justify-content:center;min-height:100vh}
.card{background:#121A26;border:1px solid #1E2A3A;border-radius:18px;
padding:28px;width:min(92vw,360px)}
h1{margin:0 0 4px;font-size:26px}.sub{color:#8B98A9;margin:0 0 20px;
font-size:14px}
input{width:100%;padding:13px;border-radius:12px;border:1px solid
#1E2A3A;background:#0D1420;color:#F2F6FA;font-size:16px}
button{width:100%;margin-top:14px;padding:13px;border:0;
border-radius:12px;background:#2EE6A8;color:#05231A;font-size:16px;
font-weight:700}
.err{color:#FF5A5A;font-size:14px;margin:12px 0 0}
</style></head><body><form class="card" method="post" action="/login">
<h1>Panel Tugas</h1><p class="sub">Masukkan password dashboard</p>
<input type="password" name="password" autofocus
autocomplete="current-password" placeholder="Password">
<button type="submit">MASUK</button>
__ERR__
</form></body></html>"""

DASH_HTML = """<!doctype html><html lang="id"><head>
<meta charset="utf-8"><meta name="viewport"
content="width=device-width,initial-scale=1">
<title>Panel Tugas</title><style>
*{box-sizing:border-box}body{margin:0;background:#070B12;color:#F2F6FA;
font-family:system-ui,sans-serif;padding:18px 14px 90px}
.wrap{max-width:1100px;margin:0 auto}
.head{display:flex;justify-content:space-between;align-items:center}
h1{margin:0;font-size:30px}
.pill{border:1px solid #2EE6A8;color:#2EE6A8;border-radius:999px;
padding:6px 14px;font-size:13px;font-weight:700}
.pill.off{border-color:#8B98A9;color:#8B98A9}
.sub{color:#8B98A9;margin:6px 0 16px;font-size:14px}
.controls{display:flex;gap:10px;margin:0 0 16px}
.controls button{flex:1;padding:14px 0;border:0;border-radius:14px;
font-size:15px;font-weight:800;cursor:pointer}
.jalan{background:#2EE6A8;color:#05231A}
.cek{background:#263242;color:#F2F6FA}
.stop{background:#2A1218;color:#FF5A5A}
.card{background:#121A26;border:1px solid #1E2A3A;border-radius:18px;
padding:16px;margin:0 0 12px}
.card.active{border-color:#14532d;background:#0d1f18}
.card.off{opacity:.55}
.st.dimatikan{color:#8B98A9}
.cardbtns .on{background:#2EE6A8;color:#05231A}
.cardbtns .offbtn{background:#2A1218;color:#FF5A5A}
.row{display:flex;align-items:center;gap:12px}
.avatar{width:52px;height:52px;border-radius:50%;flex:0 0 52px;
display:flex;align-items:center;justify-content:center;font-size:22px;
font-weight:800;color:#fff}
.name{font-weight:700;font-size:16px;word-break:break-all;flex:1}
.st{border-radius:999px;padding:5px 12px;font-size:12px;
font-weight:700;background:#263242;color:#8B98A9;white-space:nowrap}
.st.jeda,.st.cooldown,.st.nunggu,.st.penuh{color:#FFC24B}.st.follow,.st.like,.st.kerja{color:#2EE6A8}
.st.macet,.st.STOP,.st.ERROR{color:#FF5A5A}
.bar{height:5px;background:#263242;border-radius:99px;margin:12px 0 4px;
overflow:hidden}.bar i{display:block;height:100%;background:#2EE6A8}
.prog{text-align:right;color:#8B98A9;font-size:13px}
.meta{color:#8B98A9;font-size:14px;margin-top:6px}
.target{color:#2EE6A8;font-size:14px;margin-top:4px;
word-break:break-all}
.info{color:#FF5A5A;font-size:14px;margin-top:4px;
word-break:break-all}
.settings{background:#121A26;border:1px solid #1E2A3A;
border-radius:18px;padding:16px;margin-top:18px}
.settings h2{margin:0 0 12px;font-size:17px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label{color:#8B98A9;font-size:13px;display:block}
input{width:100%;margin-top:5px;padding:11px;border-radius:11px;
border:1px solid #1E2A3A;background:#0D1420;color:#F2F6FA;
font-size:16px}
.save{width:100%;margin-top:12px;padding:12px;border:0;
border-radius:12px;background:#263242;color:#F2F6FA;font-weight:700}
#msg{color:#2EE6A8;font-size:14px;min-height:20px;margin:10px 0}
.empty{color:#8B98A9;text-align:center;padding:30px 0;
grid-column:1/-1}
textarea{width:100%;margin-top:5px;padding:11px;border-radius:11px;
border:1px solid #1E2A3A;background:#0D1420;color:#F2F6FA;
font-size:14px;min-height:70px}
.warn{color:#FFC24B;font-size:13px}
.cardbtns{display:flex;gap:8px;margin-top:10px}
.cardbtns button{flex:1;padding:9px 0;border:0;border-radius:10px;
background:#263242;color:#F2F6FA;font-size:13px;font-weight:700}
.cardbtns .del{background:#2A1218;color:#FF5A5A}
.ev{color:#8B98A9;font-size:13px;padding:7px 0;
border-bottom:1px solid #1E2A3A;word-break:break-word}
.ev b{color:#F2F6FA;font-weight:600}
#cards{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;
grid-auto-rows:1fr;align-items:stretch}
#cards .card{margin:0;padding:12px;border-radius:14px;min-width:0;
height:100%;display:flex;flex-direction:column}
#cards .avatar{width:36px;height:36px;flex:0 0 36px;font-size:16px}
#cards .row{gap:8px}
#cards .name{font-size:13px}
#cards .st{padding:3px 8px;font-size:11px}
#cards .bar{margin:9px 0 3px}
#cards .prog{font-size:12px}
#cards .meta,#cards .target,#cards .info{font-size:12px}
#cards .info{display:-webkit-box;-webkit-line-clamp:3;
-webkit-box-orient:vertical;overflow:hidden;line-height:1.35}
#cards .cardbtns{flex-wrap:wrap;gap:6px;margin-top:auto;
padding-top:10px}
#cards .cardbtns button{flex:1 1 45%;padding:8px 4px;font-size:12px}
@media(min-width:900px){
#cards{grid-template-columns:repeat(3,1fr);gap:12px}
#cards .cardbtns button{flex:1 1 22%}
}
</style></head><body><div class="wrap">
<div class="head"><h1>Panel Tugas</h1><span class="pill" id="aktif">…</span>
</div>
<p class="sub" id="sub">memuat…</p>
<div class="controls">
<button class="jalan" onclick="control('jalan')">▶ JALANKAN SEMUA</button>
<button class="cek" onclick="control('cek')">CEK</button>
<button class="stop" onclick="control('stop')">■ STOP SEMUA</button>
</div>
<div id="msg"></div>
<div id="cards"></div>
<div class="settings"><h2>Tambah Akun</h2>
<div class="grid">
<label>Username IG (tanpa @)<input id="t_user" autocomplete="off">
</label>
<label>Password IG<input id="t_pass" type="password"
autocomplete="new-password"></label>
</div>
<label style="margin-top:10px">Kunci TOTP 2FA (kode rahasia
authenticator, bukan 6 digit; kosongkan kalau tanpa 2FA)
<input id="t_totp" autocomplete="off"></label>
<label style="margin-top:10px">Cookie layanan (JSON cookie-editor,
door/token/kd; boleh kosong, pasang belakangan)
<textarea id="t_cookie"></textarea></label>
<p class="warn">Password &amp; kunci TOTP hanya dipakai buat login
saat itu juga, tidak disimpan, tidak dicatat. Login bisa 1 menit
(nunggu kode TOTP segar). Jangan login beruntun cepat.</p>
<button class="save" id="t_btn" onclick="tambahAkun()"
style="background:#2EE6A8;color:#05231A">LOGIN + TAMBAH AKUN</button>
</div>
<div class="settings"><h2>Import Sesi (instagrapi JSON)</h2>
<p class="sub" style="margin:0 0 10px">Buat akun yang sesinya sudah
ada di Termux / HP. Tanpa login password, sesi langsung dipakai.
Jangan jalankan akun yang sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @; kosongkan saja kalau pilih file,
otomatis dari nama file)<input id="i_user" autocomplete="off"
placeholder="otomatis dari nama file .json"></label>
<label style="margin-top:10px">Tempel isi file session JSON
<textarea id="i_json" placeholder="tempel session JSON di sini">
</textarea></label>
<label style="margin-top:10px">Atau pilih file session .json
<input id="i_file" type="file" accept=".json,application/json"
onchange="sesiFileDipilih(this)">
</label>
<label style="margin-top:10px">Cookie layanan (JSON cookie-editor,
door/token/kd; boleh kosong, pasang belakangan)
<textarea id="i_cookie"></textarea></label>
<p class="warn">File session JSON itu akses login akun. Jangan
dikirim ke siapa pun, jangan di-screenshot isinya.</p>
<button class="save" id="i_btn" onclick="importSesi()"
style="background:#2EE6A8;color:#05231A">IMPORT SESI</button>
</div>
<div class="settings"><h2>Backup Semua Akun</h2>
<p class="warn">File export isinya akses login SEMUA akun.
Jangan dikirim ke siapa pun. Wallet WD tidak ikut export,
demi keamanan.</p>
<button class="save" onclick="exportAkun()">EXPORT SEMUA AKUN
(download file)</button>
<label style="margin-top:12px">Import file backup (dari aplikasi
Panel Tugas / VPS lain)<input id="imp_file" type="file"
accept=".json,application/json"></label>
<button class="save" onclick="importAkun()">IMPORT FILE ITU</button>
</div>
<div class="settings"><h2>Kejadian terakhir</h2>
<div id="events"><div class="ev">Belum ada kejadian.</div></div></div>
<div class="settings"><h2>Setting</h2><div class="grid">
<label>Paralel akun<input id="s_paralel" type="number" min="1" max="50">
</label>
<label>Batas per jam<input id="s_max_jam" type="number" min="1"></label>
<label>Batas per hari<input id="s_max_hari" type="number" min="1">
</label>
<label>Jeda antar tugas (menit)<input id="s_jeda_menit" type="number"
min="1"></label>
</div>
<h2 style="margin-top:18px">Proxy Instagram (residential)</h2>
<p class="sub" style="margin:0 0 10px">IP VPS sering kena
rate-limit Instagram (429). Proxy sticky per akun: tiap akun dapat
IP sendiri yang tetap ±60 menit. Hanya trafik Instagram yang lewat
proxy, layanan tugas tetap langsung. Berlaku mulai akun dijalankan
berikutnya (stop lalu jalankan lagi akun yang sedang jalan).</p>
<label style="display:flex;align-items:center;gap:10px">
<input id="s_proxy_on" type="checkbox" style="width:auto">
Proxy NYALA</label>
<div class="grid" style="margin-top:10px">
<label>Host proxy<input id="s_proxy_host"
placeholder="gw.dataimpulse.com" autocomplete="off"></label>
<label>Port proxy<input id="s_proxy_port" type="number" min="1"
max="65535"></label>
<label>Username proxy<input id="s_proxy_user" autocomplete="off"
placeholder="username__cr.id"></label>
<label>Password proxy<input id="s_proxy_pass" type="password"
autocomplete="new-password"
placeholder="isi password proxy"></label>
</div>
<p class="warn" id="proxy_pass_note">Password proxy hanya disimpan
di server, tidak pernah ditampilkan lagi. Kosongkan kalau tidak
mau mengganti yang sudah tersimpan.</p>
<h2 style="margin-top:18px">Auto WD (USDT BEP20)</h2>
<p class="sub" style="margin:0 0 10px">Balance akun lewat
$0.10, panel langsung otomatis withdraw (jumlah dibulatkan
ke bawah ke sen), tanpa tombol manual. Wallet tujuan diambil
otomatis dari wallet yang terdaftar di akun pr.social itu
sendiri, jadi tidak perlu isi apa-apa. Dicek tiap balance
diperbarui, sesudah tugas, tiap CEK, dan berkala tiap
5 menit.</p>
<label style="display:flex;align-items:center;gap:10px">
<input id="s_wd_auto" type="checkbox" style="width:auto">
Auto WD NYALA</label>
<label style="margin-top:10px">Wallet override (OPSIONAL,
kosong = pakai wallet pr.social tiap akun; isi HAPUS buat
menghapus override)
<input id="s_wd_wallet" autocomplete="off"
placeholder="kosong = wallet pr.social tiap akun"></label>
<p class="warn" id="wd_wallet_note">Override hanya disimpan di
server, yang ditampilkan cuma ujungnya, dan tidak ikut file
export. Pastikan jaringan BEP20, salah wallet dana bisa hilang.</p>
<button class="save" onclick="saveSettings()">SIMPAN SETTING
</button>
<button class="save" id="proxy_test_btn" onclick="tesProxy()"
style="margin-top:10px">TES PROXY (cek IP keluar)</button></div>
</div><script>
const CSRF="__CSRF__";
const COLORS=["#4f7ddf","#2ea86b","#c94f7c","#7c5cd6","#d98a2b",
"#2b9fd9","#d94f4f","#5c8a2b"];
function color(n){let h=0;for(const c of n)h=(h*31+c.charCodeAt(0))>>>0;
return COLORS[h%COLORS.length]}
function esc(s){return String(s??"").replace(/[&<>"']/g,
c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
let settingsLoaded=false;
async function refresh(){
 try{
  const r=await fetch("/api/status");
  if(r.status===401){location.href="/login";return}
  const d=await r.json();
  const aktif=document.getElementById("aktif");
  aktif.textContent=d.running?"● AKTIF":"BERHENTI";
  aktif.className="pill"+(d.running?"":" off");
  document.getElementById("sub").textContent=
   "Total balance $"+d.total_balance.toFixed(4)+" • follow + like";
  if(!settingsLoaded){settingsLoaded=true;
   for(const k of["paralel","max_jam","max_hari","jeda_menit",
    "proxy_host","proxy_port","proxy_user"])
    document.getElementById("s_"+k).value=d.settings[k]??"";
   document.getElementById("s_proxy_on").checked=
    !!d.settings.proxy_on;
   if(d.settings.proxy_pass_set)
    document.getElementById("s_proxy_pass").placeholder=
     "•••••• tersimpan (kosongkan = tidak diganti)";
   document.getElementById("s_wd_auto").checked=
    !!d.settings.wd_auto;
   if(d.settings.wd_wallet_set)
    document.getElementById("s_wd_wallet").placeholder=
     "override aktif "+d.settings.wd_wallet_masked+
     " tersimpan (kosongkan = tidak diganti)";}
  const box=document.getElementById("cards");
  if(!d.accounts.length){box.innerHTML=
   '<div class="empty">Belum ada akun. Isi form Tambah Akun di bawah.</div>';
  }else
  box.innerHTML=d.accounts.map(a=>{
   const pct=a.max_hari?Math.min(100,a.tugas/a.max_hari*100):0;
   const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
   const jeda=a.jeda_sisa>0?" • ◷ "+a.jeda_sisa+"s":"";
   const active=["follow","like","kerja","login"].includes(a.status);
   return `<div class="card${active?" active":""}${a.enabled?"":" off"}">
    <div class="row"><div class="avatar"
     style="background:${color(a.nama)}">${esc(a.nama[0].toUpperCase())}
     </div><div class="name">${esc(a.nama)}</div>
     <span class="st ${esc(a.status)}">${esc(a.status)}</span></div>
    <div class="bar"><i style="width:${pct}%"></i></div>
    <div class="prog">${a.tugas}/${a.max_hari}</div>
    <div class="meta">Q${a.q} • A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"}
     ${jeda} • ${bal}</div>
    <div class="target">${esc(a.status)} → ${esc(a.target)}</div>
    ${a.info?`<div class="info" title="${esc(a.info)}">${esc(a.info)}</div>`:""}
    <div class="cardbtns">
     ${!a.enabled
      ?`<button class="on" onclick="akunControl('${esc(a.nama)}','jalan')">▶ JALANKAN AKUN</button>`
      :["STOP","ERROR","SELESAI"].includes(a.status)
       ?`<button class="on" onclick="akunControl('${esc(a.nama)}','jalan')">▶ COBA LAGI</button>`
       :`<button class="offbtn" onclick="akunControl('${esc(a.nama)}','stop')">■ STOP AKUN</button>`}
     <button onclick="akunControl('${esc(a.nama)}','ganti-ip')">
      GANTI IP</button>
     <button onclick="pasangCookie('${esc(a.nama)}')">
      Pasang/Ganti Cookie</button>
     <button class="del" onclick="hapusAkun('${esc(a.nama)}')">
      Hapus Akun</button>
    </div>
   </div>`}).join("");
  const ev=document.getElementById("events");
  ev.innerHTML=d.events&&d.events.length?d.events.map(e=>{
   const t=new Date(e.time*1000).toLocaleTimeString("id-ID");
   return `<div class="ev"><b>${t}</b> ${esc(e.text)}</div>`}).join("")
   :'<div class="ev">Belum ada kejadian.</div>';
 }catch(e){}
}
async function post(path,body){
 const r=await fetch(path,{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({...body,csrf:CSRF})});
 const d=await r.json().catch(()=>({}));
 document.getElementById("msg").textContent=d.message||"";
 refresh();
}
function control(action){post("/api/control",{action})}
function akunControl(nama,action){
 post("/api/akun/"+encodeURIComponent(nama)+"/"+action,{});
}
function saveSettings(){
 const body={};
 for(const k of["paralel","max_jam","max_hari","jeda_menit",
  "proxy_port"])
  body[k]=parseInt(document.getElementById("s_"+k).value,10);
 body.proxy_on=document.getElementById("s_proxy_on").checked;
 body.proxy_host=document.getElementById("s_proxy_host").value.trim();
 body.proxy_user=document.getElementById("s_proxy_user").value.trim();
 body.proxy_pass=document.getElementById("s_proxy_pass").value;
 document.getElementById("s_proxy_pass").value="";
 body.wd_auto=document.getElementById("s_wd_auto").checked;
 body.wd_wallet=document.getElementById("s_wd_wallet").value.trim();
 document.getElementById("s_wd_wallet").value="";
 post("/api/settings",body);
}
async function tesProxy(){
 const btn=document.getElementById("proxy_test_btn");
 btn.disabled=true;btn.textContent="TES PROXY... tunggu";
 await post("/api/proxy-test",{});
 btn.disabled=false;btn.textContent="TES PROXY (cek IP keluar)";
}
async function tambahAkun(){
 const btn=document.getElementById("t_btn");
 btn.disabled=true;btn.textContent="LOGIN... tunggu";
 const body={username:document.getElementById("t_user").value.trim(),
  password:document.getElementById("t_pass").value,
  totp:document.getElementById("t_totp").value.trim(),
  cookie:document.getElementById("t_cookie").value.trim()};
 document.getElementById("t_pass").value="";
 document.getElementById("t_totp").value="";
 await post("/api/tambah",body);
 btn.disabled=false;btn.textContent="LOGIN + TAMBAH AKUN";
}
function sesiFileDipilih(inp){
 const f=inp.files[0];if(!f)return;
 document.getElementById("i_user").value=
  f.name.replace(/[.]json$/i,"");
}
async function importSesi(){
 const btn=document.getElementById("i_btn");
 const f=document.getElementById("i_file").files[0];
 const teks=f?await f.text()
  :document.getElementById("i_json").value.trim();
 if(!teks){document.getElementById("msg").textContent=
  "Tempel session JSON atau pilih file .json dulu.";return}
 btn.disabled=true;btn.textContent="IMPORT...";
 const body={username:document.getElementById("i_user").value.trim(),
  filename:f?f.name:"",
  text:teks,
  cookie:document.getElementById("i_cookie").value.trim()};
 document.getElementById("i_json").value="";
 document.getElementById("i_cookie").value="";
 document.getElementById("i_file").value="";
 await post("/api/import-sesi",body);
 btn.disabled=false;btn.textContent="IMPORT SESI";
}
function pasangCookie(nama){
 const c=prompt("Tempel cookie layanan buat "+nama+
  " (JSON cookie-editor door/token/kd):");
 if(c)post("/api/cookie",{username:nama,cookie:c});
}
function hapusAkun(nama){
 if(confirm("Hapus akun "+nama+" permanen?"))
  post("/api/hapus",{username:nama});
}
async function exportAkun(){
 const r=await fetch("/api/export",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({csrf:CSRF})});
 if(!r.ok){document.getElementById("msg").textContent=
  "Export gagal ("+r.status+")";return}
 const blob=await r.blob();
 const a=document.createElement("a");
 a.href=URL.createObjectURL(blob);a.download="panel-tugas-backup.json";
 a.click();URL.revokeObjectURL(a.href);
 document.getElementById("msg").textContent=
  "Export terdownload. File itu akses login semua akun, simpan aman.";
}
async function importAkun(){
 const f=document.getElementById("imp_file").files[0];
 if(!f){document.getElementById("msg").textContent=
  "Pilih file backup dulu.";return}
 post("/api/import",{text:await f.text()});
}
refresh();setInterval(refresh,1000);
</script></body></html>"""


def make_handler(engine, password):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        # -- helpers --
        def _send(self, code, body, ctype="text/html; charset=utf-8",
                  headers=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, obj, headers=None):
            self._send(code, json.dumps(obj), "application/json", headers)

        def _session(self):
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("panel_session="):
                    token = part.split("=", 1)[1]
                    with SESSION_LOCK:
                        s = SESSIONS.get(token)
                        if s and time.time() - s["created"] < SESSION_TTL:
                            return token, s
                        SESSIONS.pop(token, None)
            return None, None

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        # -- routes --
        def do_GET(self):
            path = urlparse(self.path).path
            token, sess = self._session()
            if path == "/login":
                if sess:
                    self._send(302, "", headers={"Location": "/"})
                else:
                    self._send(200, LOGIN_HTML.replace("__ERR__", ""))
            elif path == "/":
                if not sess:
                    self._send(302, "", headers={"Location": "/login"})
                else:
                    self._send(200, DASH_HTML.replace(
                        "__CSRF__", sess["csrf"]))
            elif path == "/api/status":
                if not sess:
                    self._json(401, {"error": "login dulu"})
                else:
                    self._json(200, status_dict(engine))
            elif path == "/logout":
                with SESSION_LOCK:
                    SESSIONS.pop(token, None)
                self._send(302, "", headers={
                    "Location": "/login",
                    "Set-Cookie": "panel_session=; Path=/; Max-Age=0; "
                                  "HttpOnly; SameSite=Lax"})
            else:
                self._json(404, {"error": "tidak ada"})

        def do_POST(self):
            path = urlparse(self.path).path
            raw = self._body()
            if path == "/login":
                form = parse_qs(raw.decode("utf-8", "ignore"))
                given = (form.get("password") or [""])[0]
                if hmac.compare_digest(given, password):
                    token = secrets.token_urlsafe(32)
                    with SESSION_LOCK:
                        SESSIONS[token] = {
                            "csrf": secrets.token_urlsafe(24),
                            "created": time.time()}
                    self._send(302, "", headers={
                        "Location": "/",
                        "Set-Cookie": f"panel_session={token}; Path=/; "
                                      "HttpOnly; SameSite=Lax"})
                else:
                    time.sleep(1)      # slow down password guessing
                    self._send(401, LOGIN_HTML.replace(
                        "__ERR__",
                        '<p class="err">Password salah.</p>'))
                return
            token, sess = self._session()
            if not sess:
                self._json(401, {"error": "login dulu"})
                return
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                body = {}
            if not hmac.compare_digest(str(body.get("csrf") or ""),
                                       sess["csrf"]):
                self._json(403, {"error": "csrf tidak cocok"})
                return
            if path.startswith("/api/akun/"):
                parts = path.split("/")
                # /api/akun/<nama>/jalan|stop|ganti-ip
                if len(parts) != 5 or parts[4] not in (
                        "jalan", "stop", "ganti-ip"):
                    self._json(400, {"error": "aksi tidak dikenal"})
                    return
                nama = unquote(parts[3])
                if parts[4] == "jalan":
                    msg = engine.start_account(nama)
                elif parts[4] == "ganti-ip":
                    msg = engine.ganti_ip(nama)
                else:
                    msg = engine.stop_account(nama)
                record_event(msg)
                self._json(200, {"message": msg})
            elif path == "/api/control":
                action = body.get("action")
                if action == "jalan":
                    msg = engine.start()
                elif action == "stop":
                    msg = engine.stop()
                elif action == "cek":
                    msg = engine.cek()
                else:
                    self._json(400, {"error": "aksi tidak dikenal"})
                    return
                self._json(200, {"message": msg})
            elif path == "/api/settings":
                store = engine.store
                limits = {"paralel": (1, 50), "max_jam": (1, 1000),
                          "max_hari": (1, 10000), "jeda_menit": (1, 1440)}
                for k, (lo, hi) in limits.items():
                    v = body.get(k)
                    if isinstance(v, int) and lo <= v <= hi:
                        store.settings[k] = v
                if isinstance(body.get("proxy_on"), bool):
                    store.settings["proxy_on"] = body["proxy_on"]
                for k in ("proxy_host", "proxy_user"):
                    if isinstance(body.get(k), str):
                        store.settings[k] = eng._clean_field(body[k])
                v = body.get("proxy_port")
                if isinstance(v, int) and 0 < v < 65536:
                    store.settings["proxy_port"] = v
                # Empty password = keep the saved one.
                if isinstance(body.get("proxy_pass"), str) \
                        and body["proxy_pass"].strip():
                    store.settings["proxy_pass"] = \
                        body["proxy_pass"].strip()
                # Auto WD: wallet comes from the pr.social API per
                # account; wd_wallet is an optional override.
                # Empty field = keep override, "HAPUS" = clear it.
                wd_baru = False
                wd_msg = ""
                if isinstance(body.get("wd_auto"), bool):
                    store.settings["wd_auto"] = body["wd_auto"]
                if isinstance(body.get("wd_wallet"), str) \
                        and body["wd_wallet"].strip():
                    if body["wd_wallet"].strip().upper() == "HAPUS":
                        store.settings["wd_wallet"] = ""
                        wd_baru = True
                    else:
                        wallet = eng.clean_wallet(body["wd_wallet"])
                        if eng.wallet_valid(wallet):
                            store.settings["wd_wallet"] = wallet
                            wd_baru = True
                        else:
                            wd_msg = (" PERHATIAN: wallet override "
                                      "tidak valid (harus 0x + 40 "
                                      "karakter hex), tidak "
                                      "disimpan.")
                store.save()
                msg = ("Setting disimpan. Berlaku mulai akun "
                       "dijalankan berikutnya.")
                if store.settings.get("wd_auto"):
                    if eng.clean_wallet(
                            store.settings.get("wd_wallet")):
                        msg += (" Auto WD NYALA ke wallet override ("
                                + eng.mask_wallet(
                                    store.settings["wd_wallet"])
                                + "): balance lewat $0.10 langsung "
                                  "withdraw.")
                    else:
                        msg += (" Auto WD NYALA: balance lewat "
                                "$0.10 langsung withdraw ke wallet "
                                "pr.social tiap akun.")
                    if wd_baru:
                        engine.auto_wd_semua()
                else:
                    msg += " Auto WD MATI."
                msg += wd_msg
                if store.settings.get("proxy_on") and not \
                        eng.proxy_url(store.settings):
                    msg += (" PERHATIAN: proxy NYALA tapi belum "
                            "lengkap (host/port/username/password), "
                            "jadi belum dipakai.")
                elif store.settings.get("proxy_on"):
                    msg += " Proxy NYALA (sticky per akun)."
                record_event(msg)
                self._json(200, {"message": msg})
            elif path == "/api/proxy-test":
                self._json(200, {"message": tes_proxy(engine)})
            elif path == "/api/tambah":
                self._json(200, {"message": tambah_akun(engine, body)})
            elif path == "/api/import-sesi":
                self._json(200, {"message": import_sesi(engine, body)})
            elif path == "/api/cookie":
                a = engine.store.find(body.get("username") or "")
                if a is None:
                    self._json(200, {"message": "Akun tidak ada."})
                else:
                    hasil = engine.pasang_cookie(
                        a, body.get("cookie") or "")
                    record_event(hasil)
                    self._json(200, {"message": hasil})
            elif path == "/api/hapus":
                a = engine.store.find(body.get("username") or "")
                if a is None:
                    self._json(200, {"message": "Akun tidak ada."})
                else:
                    engine.store.accounts.remove(a)
                    engine.store.save()
                    record_event(f"Akun {a['nama']} dihapus dari "
                                 "dashboard.")
                    self._json(200, {"message":
                                     f"Akun {a['nama']} dihapus."})
            elif path == "/api/export":
                data = engine.store.export_json().encode()
                record_event("Export semua akun dari dashboard.")
                self._send(200, data, "application/json", {
                    "Content-Disposition":
                        'attachment; filename="panel-tugas-backup.json"'})
            elif path == "/api/import":
                try:
                    baru, ganti = engine.store.import_json(
                        body.get("text") or "")
                    msg = (f"Import OK: {baru} akun baru, {ganti} "
                           "akun diganti. Tekan JALANKAN buat mulai.")
                except Exception as e:
                    msg = f"Import GAGAL: {e}"
                record_event(msg)
                self._json(200, {"message": msg})
            else:
                self._json(404, {"error": "tidak ada"})

    return Handler


def tes_proxy(engine):
    """Exit-IP check through the saved proxy (sessid 'tes').
    Credentials never logged or returned."""
    url = eng.proxy_url(engine.store.settings)
    if not url:
        return ("Proxy belum lengkap / masih MATI. Isi host, port, "
                "username, password, centang Proxy NYALA, lalu "
                "SIMPAN SETTING dulu.")
    try:
        import requests
        r = requests.get("https://api.ipify.org",
                         proxies={"http": url, "https": url},
                         timeout=20)
        if r.status_code != 200:
            msg = f"Tes proxy GAGAL: HTTP {r.status_code}."
        else:
            msg = (f"Tes proxy OK. IP keluar: {r.text.strip()[:45]} "
                   "(bukan IP VPS = proxy jalan).")
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        msg = ("Tes proxy GAGAL: " + (
            "username/password proxy ditolak (407)."
            if "407" in str(e) else
            f"tidak terhubung ({name}). Cek host/port."))
    record_event(msg)
    return msg


def tambah_akun(engine, body):
    """Same login+pair flow as Telegram /tambah. Password/TOTP are
    used in memory only, never stored or logged."""
    username = (body.get("username") or "").strip().lstrip("@")
    password = body.get("password") or ""
    totp = (body.get("totp") or "").replace(" ", "")
    cookie = (body.get("cookie") or "").strip()
    if not username or not password:
        return "Username dan password wajib diisi."
    store = engine.store
    a = store.find(username)
    if a is None:
        a = eng.normalize_account({"nama": username})
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        store.accounts.append(a)
    out = ig.login_account(
        username, password, totp, a,
        proxy=eng.proxy_url(store.settings, username,
                            a.get("proxy_salt", 0)))
    password = totp = ""
    if not out.get("ok"):
        msg = ("Login GAGAL: " + str(out.get("error"))[:300]
               + " Coba lagi, jangan login beruntun cepat.")
        record_event(f"[{username}] {msg}")
        return msg
    a["settings"] = out.get("settings") or a["settings"]
    a["sessionid"] = out.get("sessionid") or a["sessionid"]
    a["ds_user_id"] = out.get("ds_user_id") or a["ds_user_id"]
    a["csrftoken"] = out.get("csrftoken") or a.get("csrftoken", "")
    a["auth_token"] = out.get("auth_token") or a.get("auth_token", "")
    a["mid"] = out.get("mid") or a.get("mid", "")
    a["sesi_mati"] = False
    store.save()
    if cookie:
        hasil = engine.pasang_cookie(a, cookie)
        msg = f"Login OK. {hasil}"
    elif eng.account_state(a) == "LENGKAP":
        msg = f"Login OK, {a['nama']} sudah LENGKAP. Tekan JALANKAN."
    else:
        msg = (f"Login OK, {a['nama']} BELUM COOKIE. Tekan tombol "
               "Pasang/Ganti Cookie di kartunya.")
    record_event(msg)
    return msg


def import_sesi(engine, body):
    """Import one instagrapi session JSON, no password login.

    Mirrors Android IgPy.importSesi: full JSON saved as settings so
    the exact device/session is reused. Session content is never
    logged or echoed back.
    """
    username = (body.get("username") or "").strip().lstrip("@")
    if not username:
        username = eng.username_from_filename(body.get("filename"))
    teks = body.get("text") or ""
    cookie = (body.get("cookie") or "").strip()
    if not teks.strip():
        return "Tempel session JSON atau pilih file .json dulu."
    try:
        sesi = eng.parse_session_json(teks)
    except ValueError as e:
        msg = f"Import sesi GAGAL: {e}."
        record_event(f"[{username or '?'}] {msg}")
        return msg
    if not username:
        username = sesi.get("username") or ""
    if not username:
        return ("Isi username dulu, atau pilih file .json biar "
                "username otomatis dari nama file.")
    teks = ""
    store = engine.store
    a = store.find(username)
    if a is None:
        a = eng.normalize_account({"nama": username})
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        store.accounts.append(a)
    a["settings"] = sesi["settings"]
    a["sessionid"] = sesi["sessionid"]
    if sesi["ds_user_id"]:
        a["ds_user_id"] = sesi["ds_user_id"]
    if sesi["csrftoken"]:
        a["csrftoken"] = sesi["csrftoken"]
    if sesi["auth_token"]:
        a["auth_token"] = sesi["auth_token"]
    if sesi["mid"]:
        a["mid"] = sesi["mid"]
    if sesi["device"]:
        # Keep the imported device identity; fill any missing half
        # from the account's existing profile.
        dev = dict(a.get("device") or {})
        dev.update(sesi["device"])
        a["device"] = dev
    a["sesi_mati"] = False
    store.save()
    if cookie:
        hasil = engine.pasang_cookie(a, cookie)
        msg = f"Sesi {a['nama']} tersimpan. {hasil}"
        if hasil.startswith("OK"):
            msg += " Status LENGKAP, tekan JALANKAN."
    elif eng.account_state(a) == "LENGKAP":
        msg = (f"Sesi {a['nama']} tersimpan, sudah LENGKAP. "
               "Tekan JALANKAN.")
    else:
        msg = (f"Sesi {a['nama']} tersimpan, BELUM COOKIE. Tekan "
               "tombol Pasang/Ganti Cookie di kartunya.")
    record_event(msg)
    return msg


def start_from_env(engine):
    """Start dashboard thread if DASHBOARD_PASSWORD is filled in."""
    password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if not password or "ISI_" in password:
        print("Dashboard web OFF: DASHBOARD_PASSWORD belum diisi di "
              ".env (isi password kuat buat menyalakan).")
        return None
    try:
        port = int(os.environ.get("DASHBOARD_PORT", "18081"))
    except ValueError:
        port = 18081
    server = ThreadingHTTPServer(("0.0.0.0", port),
                                 make_handler(engine, password))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Dashboard web jalan di port {port} "
          f"(http://IP-VPS:{port})")
    return server
