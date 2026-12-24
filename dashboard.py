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
        elif a.get("feedback_until"):
            # Feedback freeze/recheck attempt: lives in the
            # Feedback tab, not the Akun list.
            status = "FEEDBACK"
        elif a.get("checkpoint_recheck_at"):
            # Suspend/checkpoint rest/recheck: Suspend tab,
            # not Akun/Feedback/STOP. Old STOP records migrate.
            status = "SUSPEND"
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
            "jeda_sisa": max(0, int(
                (a.get("feedback_until")
                 or a.get("checkpoint_recheck_at")
                 or rt.get("jeda_sampai", 0)) - now)),
            "balance": bal if (bal is not None and bal >= 0) else None,
            "target": rt.get("target", "-"),
            "info": rt.get("info", "") if status in (
                "macet", "STOP", "SESI MATI", "ERROR",
                "dimatikan", "FEEDBACK", "SUSPEND") else "",
            "suspend": bool(a.get("checkpoint_recheck_at")),
            "suspend_since": int(a.get("checkpoint_since") or 0),
            "suspend_until": int(
                a.get("checkpoint_recheck_at") or 0),
            "suspend_info": a.get("checkpoint_info") or "",
            "feedback": bool(a.get("feedback_until")),
            "feedback_since": int(a.get("feedback_since") or 0),
            "feedback_until": int(a.get("feedback_until") or 0),
            "feedback_action": a.get("feedback_action") or "",
            "feedback_count": int(a.get("feedback_count") or 0),
            "feedback_message": (a.get("feedback_message")
                                 or a.get("feedback_info") or ""),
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
        "wd_log": store.wd_log_public(50),
        "server_time": int(now),
    }


LOGIN_HTML = """<!doctype html><html lang="id"><head>
<meta charset="utf-8"><meta name="viewport"
content="width=device-width,initial-scale=1">
<title>Panel Tugas - Login</title><style>*{box-sizing:border-box}body{margin:0;color:#F2F6FA;
font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;
justify-content:center;min-height:100vh;padding:16px;
background:radial-gradient(900px 500px at 15% -10%,rgba(46,230,168,.22),transparent 60%),
radial-gradient(800px 500px at 110% 110%,rgba(63,120,255,.25),transparent 60%),
linear-gradient(160deg,#0A1120,#070B12 55%,#0B1524)}
.card{background:rgba(18,26,38,.72);backdrop-filter:blur(14px);
border:1px solid rgba(255,255,255,.09);border-radius:24px;
padding:32px 28px;width:min(92vw,380px);
box-shadow:0 24px 60px rgba(0,0,0,.5)}
.logo{width:54px;height:54px;border-radius:16px;display:flex;
align-items:center;justify-content:center;font-size:26px;font-weight:900;
color:#05231A;background:linear-gradient(135deg,#2EE6A8,#37C8E6);
box-shadow:0 10px 26px rgba(46,230,168,.35);margin-bottom:16px}
h1{margin:0 0 4px;font-size:28px;letter-spacing:-.5px}.sub{color:#93A4B8;margin:0 0 20px;
font-size:14px}
input{width:100%;padding:14px;border-radius:14px;border:1px solid
rgba(255,255,255,.1);background:rgba(10,17,28,.8);color:#F2F6FA;font-size:16px;outline:none}
input:focus{border-color:#2EE6A8;box-shadow:0 0 0 3px rgba(46,230,168,.18)}
button{width:100%;margin-top:14px;padding:14px;border:0;cursor:pointer;
border-radius:14px;background:linear-gradient(135deg,#2EE6A8,#25C98F);color:#05231A;font-size:16px;
font-weight:800;box-shadow:0 10px 24px rgba(46,230,168,.28)}
button:active{transform:scale(.98)}
.err{color:#FF7A7A;font-size:14px;margin:12px 0 0}
</style></head><body><form class="card" method="post" action="/login">
<div class="logo">P</div>
<h1>Panel Tugas</h1><p class="sub">Masukkan password dashboard</p>
<input type="password" name="password" autofocus
autocomplete="current-password" placeholder="Password">
<button type="submit">MASUK</button>
__ERR__
</form></body></html>"""

DASH_HTML = """<!doctype html><html lang="id"><head>
<meta charset="utf-8"><meta name="viewport"
content="width=device-width,initial-scale=1">
<title>Panel Tugas</title><style>*{box-sizing:border-box}
body{margin:0;color:#F2F6FA;font-family:system-ui,-apple-system,sans-serif;
padding:18px 14px 90px;min-height:100vh;
background:radial-gradient(1000px 520px at 10% -8%,rgba(46,230,168,.18),transparent 60%),
radial-gradient(900px 560px at 108% 12%,rgba(63,120,255,.20),transparent 60%),
radial-gradient(700px 500px at 50% 115%,rgba(124,92,214,.14),transparent 60%),
linear-gradient(165deg,#0A1120,#070B12 55%,#0B1524);background-attachment:fixed}
.wrap{max-width:1100px;margin:0 auto}
.hero{background:rgba(18,26,38,.66);backdrop-filter:blur(16px);
border:1px solid rgba(255,255,255,.09);border-radius:24px;
padding:20px 22px;margin-bottom:14px;box-shadow:0 20px 50px rgba(0,0,0,.42)}
.head{display:flex;justify-content:space-between;align-items:center;gap:10px}
.brand{display:flex;align-items:center;gap:13px;min-width:0}
.logo{width:48px;height:48px;flex:0 0 48px;border-radius:15px;display:flex;
align-items:center;justify-content:center;font-size:23px;font-weight:900;
color:#05231A;background:linear-gradient(135deg,#2EE6A8,#37C8E6);
box-shadow:0 10px 24px rgba(46,230,168,.32)}
h1{margin:0;font-size:27px;letter-spacing:-.5px;line-height:1.1}
.clock{color:#93A4B8;font-size:13px;margin-top:2px}
.pill{border:1px solid rgba(46,230,168,.55);color:#2EE6A8;border-radius:999px;
padding:7px 15px;font-size:13px;font-weight:800;white-space:nowrap;
background:rgba(46,230,168,.1);box-shadow:0 0 18px rgba(46,230,168,.15)}
.pill.off{border-color:rgba(255,255,255,.18);color:#93A4B8;background:rgba(255,255,255,.04);box-shadow:none}
.totalrow{display:flex;align-items:flex-end;gap:14px;margin-top:16px;flex-wrap:wrap}
.totalbal{font-size:40px;font-weight:900;letter-spacing:-1px;line-height:1;
background:linear-gradient(92deg,#2EE6A8,#37C8E6);-webkit-background-clip:text;
background-clip:text;color:transparent}
.totallabel{color:#93A4B8;font-size:13px;padding-bottom:5px}
.sub{color:#93A4B8;margin:6px 0 0;font-size:14px}
.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:0 0 14px}
.stat{background:rgba(18,26,38,.66);backdrop-filter:blur(14px);
border:1px solid rgba(255,255,255,.08);border-radius:18px;padding:13px 8px;
text-align:center;box-shadow:0 12px 30px rgba(0,0,0,.32)}
.stat b{display:block;font-size:23px;font-weight:900;line-height:1.1}
.stat span{color:#93A4B8;font-size:11px;font-weight:700;letter-spacing:.4px}
.stat.mint b{color:#2EE6A8}.stat.amber b{color:#FFC24B}
.stat.red b{color:#FF7A7A}.stat.blue b{color:#5EB1F2}.stat.gold b{color:#FFD166}
.controls{display:flex;gap:10px;margin:0 0 14px}
.controls button{flex:1;padding:15px 0;border:0;border-radius:16px;
font-size:15px;font-weight:800;cursor:pointer;transition:transform .08s,filter .15s}
.controls button:hover{filter:brightness(1.08)}
.controls button:active{transform:scale(.97)}
.jalan{background:linear-gradient(135deg,#2EE6A8,#25C98F);color:#05231A;
box-shadow:0 12px 28px rgba(46,230,168,.28)}
.cek{background:rgba(38,50,66,.85);color:#F2F6FA;border:1px solid rgba(255,255,255,.09)!important}
.stop{background:rgba(255,90,90,.13);color:#FF7A7A;border:1px solid rgba(255,90,90,.3)!important}
.card{background:rgba(18,26,38,.68);backdrop-filter:blur(14px);
border:1px solid rgba(255,255,255,.08);border-radius:20px;
padding:16px;margin:0 0 12px;box-shadow:0 14px 34px rgba(0,0,0,.34);
transition:border-color .2s,transform .15s}
.card:hover{transform:translateY(-2px)}
.card.active{border-color:rgba(46,230,168,.45);
box-shadow:0 14px 34px rgba(0,0,0,.34),0 0 0 1px rgba(46,230,168,.12),0 8px 26px rgba(46,230,168,.1)}
.card.off{opacity:.52}
.card.wdready{border-color:rgba(255,209,102,.5)}
.row{display:flex;align-items:center;gap:12px}
.avatar{width:52px;height:52px;border-radius:16px;flex:0 0 52px;
display:flex;align-items:center;justify-content:center;font-size:22px;
font-weight:800;color:#fff;box-shadow:inset 0 1px 0 rgba(255,255,255,.25)}
.name{font-weight:700;font-size:16px;word-break:break-all;flex:1}
.st{border-radius:999px;padding:5px 12px;font-size:12px;font-weight:800;
background:rgba(255,255,255,.07);color:#93A4B8;white-space:nowrap;
border:1px solid rgba(255,255,255,.09)}
.st.jeda,.st.cooldown,.st.nunggu,.st.penuh{color:#FFC24B;background:rgba(255,194,75,.12);border-color:rgba(255,194,75,.35)}
.st.follow,.st.like,.st.kerja,.st.login{color:#2EE6A8;background:rgba(46,230,168,.12);border-color:rgba(46,230,168,.4)}
.st.antri{color:#5EB1F2;background:rgba(94,177,242,.12);border-color:rgba(94,177,242,.35)}
.st.macet,.st.STOP,.st.ERROR,.st.SESI,.st.FEEDBACK{color:#FF7A7A;background:rgba(255,90,90,.13);border-color:rgba(255,90,90,.38)}
.st.SUSPEND{color:#FFB84D;background:rgba(255,184,77,.13);border-color:rgba(255,184,77,.42)}
.ulang{background:rgba(94,177,242,.16);color:#5EB1F2;border:1px solid rgba(94,177,242,.4)!important}
.card.suspendcard{border-color:rgba(255,184,77,.55);background:linear-gradient(180deg,rgba(255,184,77,.08),rgba(18,26,38,.68))}
.tabs{overflow-x:auto;scrollbar-width:none}.tabs::-webkit-scrollbar{display:none}.tabs button{white-space:nowrap}
@media(max-width:560px){.stats{grid-template-columns:repeat(5,1fr);gap:6px}.stat{padding:9px 2px;border-radius:13px}.stat b{font-size:17px}.stat span{font-size:9px}.controls{gap:6px;padding:8px}.controls button{font-size:12px;padding:12px 0}.card{padding:12px;margin-bottom:9px;border-radius:16px}.avatar{width:44px;height:44px;flex-basis:44px;border-radius:13px;font-size:19px}}
.st.dimatikan{color:#93A4B8}
.sesibadge{display:inline-block;margin-top:8px;padding:4px 11px;border-radius:999px;font-size:11px;font-weight:900;letter-spacing:.5px;color:#fff;background:linear-gradient(135deg,#E5484D,#B4232A);box-shadow:0 6px 16px rgba(229,72,77,.35)}
.card.sesimati{border-color:rgba(229,72,77,.55)}
.cardbtns .repair{background:linear-gradient(135deg,#FFD166,#FFB84D);color:#2A1D00;border:0}
.wdbadge{display:inline-block;margin-top:8px;padding:4px 11px;border-radius:999px;
font-size:11px;font-weight:900;letter-spacing:.5px;color:#2A1D00;
background:linear-gradient(135deg,#FFD166,#FFB84D);
box-shadow:0 6px 16px rgba(255,209,102,.3)}
.bar{height:7px;background:rgba(255,255,255,.08);border-radius:99px;margin:12px 0 4px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:99px;
background:linear-gradient(90deg,#2EE6A8,#37C8E6);transition:width .6s ease}
.prog{text-align:right;color:#93A4B8;font-size:13px;font-weight:700}
.meta{color:#A9BACD;font-size:14px;margin-top:6px}
.meta .bal{color:#2EE6A8;font-weight:800}
.target{color:#2EE6A8;font-size:14px;margin-top:4px;word-break:break-all}
.info{color:#FF9A9A;font-size:14px;margin-top:6px;word-break:break-all;
background:rgba(255,90,90,.08);border:1px solid rgba(255,90,90,.18);
border-radius:11px;padding:7px 10px}
.settings{background:rgba(18,26,38,.66);backdrop-filter:blur(14px);
border:1px solid rgba(255,255,255,.08);border-radius:20px;padding:18px;
margin-top:16px;box-shadow:0 14px 34px rgba(0,0,0,.32)}
.settings h2{margin:0 0 12px;font-size:17px;letter-spacing:-.2px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label{color:#93A4B8;font-size:13px;display:block}
input,textarea{width:100%;margin-top:5px;padding:11px;border-radius:12px;
border:1px solid rgba(255,255,255,.1);background:rgba(10,17,28,.78);
color:#F2F6FA;font-size:16px;outline:none}
textarea{font-size:14px;min-height:70px}
input:focus,textarea:focus{border-color:#2EE6A8;box-shadow:0 0 0 3px rgba(46,230,168,.16)}
input[type=checkbox]{width:20px;height:20px;accent-color:#2EE6A8;margin:0}
.save{width:100%;margin-top:12px;padding:13px;border:0;cursor:pointer;
border-radius:13px;background:rgba(38,50,66,.9);color:#F2F6FA;font-weight:800;
transition:filter .15s,transform .08s}
.save:hover{filter:brightness(1.12)}.save:active{transform:scale(.98)}
.save:disabled{opacity:.55}
#msg{color:#2EE6A8;font-size:14px;min-height:20px;margin:4px 0 10px;font-weight:600}
.empty{color:#93A4B8;text-align:center;padding:34px 0;grid-column:1/-1;
background:rgba(18,26,38,.6);border:1px dashed rgba(255,255,255,.14);border-radius:20px}
.warn{color:#FFC24B;font-size:13px}
.cardbtns{display:flex;gap:8px;margin-top:10px}
.cardbtns button{flex:1;padding:9px 0;border:1px solid rgba(255,255,255,.08);
border-radius:11px;background:rgba(38,50,66,.8);color:#F2F6FA;font-size:13px;
font-weight:700;cursor:pointer;transition:filter .15s,transform .08s}
.cardbtns button:hover{filter:brightness(1.15)}
.cardbtns button:active{transform:scale(.96)}
.cardbtns .on{background:linear-gradient(135deg,#2EE6A8,#25C98F);color:#05231A;border:0}
.cardbtns .offbtn{background:rgba(255,90,90,.13);color:#FF7A7A;border-color:rgba(255,90,90,.3)}
.cardbtns .del{background:transparent;color:#FF7A7A;border-color:rgba(255,90,90,.25)}
.ev{display:flex;gap:10px;align-items:flex-start;color:#A9BACD;font-size:13px;
padding:8px 2px;border-bottom:1px solid rgba(255,255,255,.06);word-break:break-word}
.ev:last-child{border-bottom:0}
.ev .dot{flex:0 0 8px;width:8px;height:8px;border-radius:50%;margin-top:5px;
background:#2EE6A8;box-shadow:0 0 10px rgba(46,230,168,.7)}
.ev b{color:#5EB1F2;font-weight:700;white-space:nowrap;font-variant-numeric:tabular-nums}
.wdtot{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 12px}
.wdtot div{flex:1;min-width:130px;background:rgba(255,209,102,.07);
border:1px solid rgba(255,209,102,.25);border-radius:14px;padding:11px 13px}
.wdtot b{display:block;font-size:20px;color:#FFD166}
.wdtot span{color:#93A4B8;font-size:12px;font-weight:700}
.wdfilter{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 10px}
.wdfilter button{padding:8px 13px;border-radius:999px;cursor:pointer;
border:1px solid rgba(255,255,255,.12);background:rgba(38,50,66,.8);
color:#A9BACD;font-size:13px;font-weight:700}
.wdfilter button.on{background:linear-gradient(135deg,#FFD166,#FFB84D);
color:#2A1D00;border:0}
.wdrow{display:flex;gap:10px;align-items:flex-start;color:#A9BACD;
font-size:13px;padding:9px 2px;border-bottom:1px solid rgba(255,255,255,.06);
word-break:break-word}
.wdrow:last-child{border-bottom:0}
.wdrow b{color:#5EB1F2;white-space:nowrap;font-variant-numeric:tabular-nums}
.wdst{flex:0 0 auto;padding:3px 10px;border-radius:999px;font-size:11px;
font-weight:900;letter-spacing:.4px}
.wdst.submitted{color:#05231A;background:#2EE6A8}
.wdst.repeated{color:#2A1D00;background:#FFD166}
.wdst.error{color:#FF7A7A;background:rgba(255,90,90,.16)}
.wdst.skipped{color:#93A4B8;background:rgba(255,255,255,.08)}
.wdamt{color:#FFD166;font-weight:800;white-space:nowrap}
@media(max-width:560px){
 .stats{grid-template-columns:repeat(5,1fr);gap:6px}
 .stat{padding:10px 2px;border-radius:14px}.stat b{font-size:18px}
 .stat span{font-size:9px}
 .totalbal{font-size:33px}h1{font-size:23px}
 .controls button{font-size:13px;padding:13px 0}
}
@media(min-width:900px){#cards{grid-template-columns:1fr}}
/* === UI demo: tab + list ringkas full width === */
.wrap{max-width:760px}
.hero{padding:18px}
.brandsub{color:#93A4B8;font-size:13px;margin-top:2px}
.saldolabel{color:#93A4B8;font-size:12px;font-weight:800;letter-spacing:1.2px;margin-top:16px}
.totalbal{font-size:46px;color:#fff;background:none;-webkit-text-fill-color:#fff}
.stats{margin:16px 0 0;gap:0;background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.07);border-radius:16px;padding:12px 4px}
.stat{background:none;border:0;box-shadow:none;padding:0 2px;border-radius:0}
.stat b{font-size:19px}.stat span{font-size:10px}
.dotc{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:1px}
.tabs{display:flex;gap:6px;margin:0 0 14px;background:rgba(18,26,38,.8);border:1px solid rgba(255,255,255,.09);border-radius:18px;padding:6px}
.tabs button{flex:1;padding:12px 2px;border-radius:13px;cursor:pointer;border:0;background:transparent;color:#A9BACD;font-size:14px;font-weight:800}
.tabs button.on{background:rgba(46,230,168,.16);color:#2EE6A8;box-shadow:inset 0 0 0 1px rgba(46,230,168,.35)}
.tabpanel{display:none!important}.tabpanel.on{display:block!important}
.searchbar{margin:0 0 12px}.searchbar input{border-radius:16px;padding:14px 16px;margin:0}
.chips{display:flex;gap:8px;flex-wrap:nowrap;overflow-x:auto;margin:0 0 14px;padding-bottom:2px;scrollbar-width:none}
.chips button{flex:0 0 auto;padding:10px 16px;border-radius:999px;cursor:pointer;border:1px solid rgba(255,255,255,.12);background:rgba(18,26,38,.85);color:#D7E2EE;font-size:14px;font-weight:700}
.chips button.on{background:linear-gradient(135deg,#2EE6A8,#25C98F);color:#05231A;border:0}
#cards{display:flex!important;flex-direction:column;gap:10px;grid-template-columns:none!important}
#cards .card{width:100%;margin:0;padding:14px 16px;border-radius:18px;cursor:pointer;height:auto}
#cards .card:hover{transform:none}
#cards .avatar{width:48px;height:48px;flex:0 0 48px;font-size:20px;border-radius:50%}
#cards .row{gap:12px}
.rowmain{flex:1;min-width:0}
.nameline{display:flex;align-items:center;gap:8px;min-width:0}
#cards .name{font-size:15px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;word-break:normal;flex:0 1 auto}
.rowmeta{color:#93A4B8;font-size:12px;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rowright{text-align:right;flex:0 0 auto}
.rowq{color:#93A4B8;font-size:13px;font-weight:700;margin-right:10px}
.rowbal{color:#2EE6A8;font-weight:900;font-size:16px;white-space:nowrap}
.chev{color:#93A4B8;font-size:16px;flex:0 0 auto;transition:transform .2s}
.card.open .chev{transform:rotate(90deg)}
#cards .bar{margin:10px 0 0;height:5px}
.detail{margin-top:12px;cursor:default}
#cards .cardbtns{display:flex;flex-wrap:nowrap;gap:8px;margin-top:12px;padding-top:0}
#cards .cardbtns button{flex:1 1 0;padding:11px 2px;font-size:13px;border-radius:13px;white-space:nowrap}
.card.stopcard{border-color:rgba(229,72,77,.6);background:linear-gradient(180deg,rgba(229,72,77,.10),rgba(18,26,38,.68))}
.controls{position:fixed;left:50%;transform:translateX(-50%);bottom:12px;width:min(760px,calc(100vw - 20px));z-index:80;margin:0;background:rgba(10,17,28,.92);backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.1);border-radius:20px;padding:10px;box-shadow:0 18px 44px rgba(0,0,0,.55)}
body{padding-bottom:110px}
@media(max-width:560px){.tabs button{font-size:12.5px;padding:11px 1px}#cards .name{font-size:13.5px}.rowq{display:none}.totalbal{font-size:38px}}
</style></head><body><div class="wrap">
<div class="stickyhead"><div class="hero">
<div class="head"><div class="brand"><div class="logo">P</div>
<div><h1>Panel Tugas</h1><div class="brandsub">Kelola &amp; pantau semua akun</div><div class="clock" id="clock">…</div></div></div>
<span class="pill" id="aktif">…</span></div>
<div class="saldolabel">TOTAL SALDO</div><div class="totalrow" style="margin-top:4px"><div class="totalbal" id="totalbal">$0.0000</div></div>
<p class="sub" id="sub">memuat…</p>
<div class="stats">
<div class="stat mint"><b><i class="dotc" style="background:#2EE6A8"></i><span id="st_aktif">0</span></b><span>AKTIF</span></div>
<div class="stat amber"><b><i class="dotc" style="background:#FFC24B"></i><span id="st_jeda">0</span></b><span>JEDA</span></div>
<div class="stat red"><b><i class="dotc" style="background:#FF7A7A"></i><span id="st_stop">0</span></b><span>STOP</span></div>
<div class="stat blue"><b><i class="dotc" style="background:#5EB1F2"></i><span id="st_macet">0</span></b><span>MACET</span></div>
<div class="stat gold"><b><i class="dotc" style="background:#37C8E6"></i><span id="st_wd">0</span></b><span>SIAP WD</span></div>
</div></div>
<div class="controls">
<button class="jalan" onclick="control('jalan')">▶ JALANKAN SEMUA</button>
<button class="ulang" onclick="control('ulang')">↻ JALANKAN ULANG</button>
<button class="cek" onclick="control('cek')">CEK</button>
<button class="stop" onclick="control('stop')">■ STOP SEMUA</button>
</div>
<div id="msg"></div></div>
<div class="tabs" id="tabs"><button class="on" data-tab="akun" onclick="showTab('akun',this)">👤 Akun</button><button data-tab="feedback" onclick="showTab('feedback',this)">🚫 Feedback <span id="fb_count"></span></button><button data-tab="suspend" onclick="showTab('suspend',this)">⛔ Suspend <span id="susp_count"></span></button><button data-tab="logwd" onclick="showTab('logwd',this)">💸 Log WD</button><button data-tab="riwayat" onclick="showTab('riwayat',this)">🔔 Riwayat</button><button data-tab="setting" onclick="showTab('setting',this)">⚙️ Setting</button></div>
<div class="tabpanel on" id="tab-akun"><div class="searchbar"><input id="akun_search" placeholder="Cari akun..." autocomplete="off" oninput="akunSearch(this.value)"></div><div class="chips" id="akun_chips"><button class="on" onclick="akunFilter('semua',this)">Semua</button><button onclick="akunFilter('jeda',this)"><i class="dotc" style="background:#FFC24B"></i>Jeda</button><button onclick="akunFilter('stop',this)"><i class="dotc" style="background:#FF7A7A"></i>STOP</button><button onclick="akunFilter('macet',this)"><i class="dotc" style="background:#B18CFF"></i>Macet</button><button onclick="akunFilter('siapwd',this)"><i class="dotc" style="background:#37C8E6"></i>Siap WD</button><button onclick="akunFilter('sesimati',this)">Sesi Mati</button></div><div id="cards"></div></div>
<div class="tabpanel" id="tab-feedback"><p class="sub">Akun kena FeedbackRequired Instagram: aksi dibekukan, istirahat sampai cooldown selesai, lalu dicek otomatis 1x. Kalau sudah lepas, akun balik sendiri ke tab Akun dan jalan lagi. Kalau masih kena, istirahat lagi lebih lama.</p><div id="fb_cards"></div></div>
<div class="tabpanel" id="tab-suspend"><p class="sub">Akun kena suspend/checkpoint Instagram: istirahat total, dicek otomatis 1x tiap 1 jam. Kalau sudah lepas, akun balik sendiri ke tab Akun dan jalan lagi. Perbaiki manual di Ig Hub kalau tetap kena.</p><div id="susp_cards"></div></div>
<div class="tabpanel" id="tab-setting">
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
<div class="settings" id="sessionid_box"><h2>Tambah / Perbaiki Akun via Sessionid</h2>
<p class="sub" style="margin:0 0 10px">Dari Ig Hub/browser yang
sudah login, tanpa password. Buat akun baru dan buat memperbaiki
akun SESI MATI / checkpoint yang sudah lepas: tempel sessionid
baru, cookie pr.social lama tetap dipakai (kolom cookie
kosongkan saja). Sesudah berhasil, akun otomatis coba jalan lagi.
Jangan jalankan akun yang sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @)<input id="sid_user" autocomplete="off">
</label>
<label style="margin-top:10px">Sessionid / cookie string lengkap
(kolom tersembunyi)
<input id="sid_input" type="password" autocomplete="new-password"
placeholder="Tempel &lt;&lt;&lt;SESSIONID&gt;&gt;&gt; di sini"></label>
<label style="margin-top:10px">Cookie layanan OPSIONAL (JSON
cookie-editor, door/token/kd; KOSONGKAN kalau memperbaiki akun
lama, cookie lama tetap dipakai; akun baru tanpa cookie jadi
BELUM COOKIE)
<textarea id="sid_cookie"></textarea></label>
<p class="warn">Sessionid itu akses login akun. Kolomnya
tersembunyi, isinya tidak disimpan mentah dan tidak dicatat.
Jangan dikirim ke siapa pun, jangan login beruntun.</p>
<button class="save" id="sid_btn" onclick="tambahSessionid()"
style="background:#2EE6A8;color:#05231A">LOGIN SESSIONID</button>
</div>
<div class="settings" id="import_sesi_box"><h2>Import Sesi (instagrapi JSON)</h2>
<p class="sub" style="margin:0 0 10px">Buat akun baru dan buat
memperbaiki akun SESI MATI / IG terblokir: cukup import session IG
baru, cookie pr.social lama tetap dipakai (kolom cookie kosongkan
saja). Tanpa login password. Sesudah import, akun otomatis coba
jalan lagi. Jangan jalankan akun yang sama di HP dan VPS
bersamaan.</p>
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
door/token/kd; KOSONGKAN kalau memperbaiki sesi mati, cookie lama
tetap dipakai)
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
</div><div class="tabpanel" id="tab-logwd"><div class="settings"><h2>💸 Log Withdraw</h2>
<div class="wdtot">
<div><b id="wd_today">$0.00</b><span>TERKIRIM HARI INI</span></div>
<div><b id="wd_all">$0.00</b><span>TOTAL TERKIRIM</span></div>
</div>
<div class="wdfilter" id="wd_filter">
<button class="on" onclick="wdFilter('semua',this)">Semua</button>
<button onclick="wdFilter('submitted',this)">Terkirim</button>
<button onclick="wdFilter('repeated',this)">Sudah diajukan</button>
<button onclick="wdFilter('error',this)">Error</button>
<button onclick="wdFilter('skipped',this)">Dilewati</button>
</div>
<div id="wdlog"><div class="ev">Belum ada catatan withdraw.</div></div>
<button class="save" onclick="exportWdLog()">EXPORT LOG WD
(download JSON, wallet tersamar)</button></div>
</div><div class="tabpanel" id="tab-riwayat"><div class="settings"><h2>Riwayat</h2>
<div id="events"><div class="ev">Belum ada riwayat.</div></div></div></div>
</div><script>
const CSRF="__CSRF__";
const COLORS=["#4f7ddf","#2ea86b","#c94f7c","#7c5cd6","#d98a2b",
"#2b9fd9","#d94f4f","#5c8a2b"];
function color(n){let h=0;for(const c of n)h=(h*31+c.charCodeAt(0))>>>0;
return COLORS[h%COLORS.length]}
function esc(s){return String(s??"").replace(/[&<>"']/g,
c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
let settingsLoaded=false;
let lastData=null,searchQuery="",filterAkun="semua";
const expandedAkun=new Set();
function showTab(name,btn){
 document.querySelectorAll(".tabpanel").forEach(el=>
  el.classList.toggle("on",el.id==="tab-"+name));
 document.querySelectorAll("#tabs button").forEach(b=>
  b.classList.toggle("on",b.dataset.tab===name));
}
function akunSearch(v){searchQuery=v.trim().toLowerCase();
 if(lastData)renderAccounts(lastData);}
function akunFilter(f,btn){filterAkun=f;
 document.querySelectorAll("#akun_chips button").forEach(b=>
  b.classList.toggle("on",b===btn));
 if(lastData)renderAccounts(lastData);}
function toggleAkun(nama){
 expandedAkun.has(nama)?expandedAkun.delete(nama)
  :expandedAkun.add(nama);
 if(lastData)renderAccounts(lastData);}
function sesiMatiAkun(a){return a.state==="SESI MATI"||a.status==="SESI MATI"}
function rankAkun(a){
 if(sesiMatiAkun(a))return 0;
 if(["STOP","ERROR"].includes(a.status))return 1;
 if(a.status==="macet")return 2;
 if(!a.enabled)return 3;
 return 4;}
function lolosFilter(a){
 if(a.feedback||a.suspend)return false;
 if(searchQuery&&!a.nama.toLowerCase().includes(searchQuery))
  return false;
 switch(filterAkun){
  case "jeda":return["jeda","cooldown","nunggu","penuh"].includes(a.status);
  case "stop":return["STOP","ERROR"].includes(a.status)||!a.enabled;
  case "macet":return a.status==="macet";
  case "siapwd":return a.balance!=null&&a.balance>0.10;
  case "sesimati":return sesiMatiAkun(a);
  default:return true;}}
function renderAccounts(d){
  const box=document.getElementById("cards");
  if(!d.accounts.filter(a=>!a.feedback&&!a.suspend).length){box.innerHTML=
   '<div class="empty">Belum ada akun. Buka tab Setting, isi form Tambah Akun.</div>';
   return;}
  const list=d.accounts.filter(lolosFilter)
   .slice().sort((x,y)=>rankAkun(x)-rankAkun(y)
    ||x.nama.localeCompare(y.nama));
  if(!list.length){box.innerHTML=
   '<div class="empty">Tidak ada akun cocok dengan cari/filter ini.</div>';
   return;}
  box.innerHTML=list.map(a=>{
   const pct=a.max_hari?Math.min(100,a.tugas/a.max_hari*100):0;
   const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
   const jeda=a.jeda_sisa>0?" • ◷ "+a.jeda_sisa+"s":"";
   const active=["follow","like","kerja","login"].includes(a.status);
   const wd=a.balance!=null&&a.balance>0.10;
   const sesiMati=sesiMatiAkun(a);
   const open=expandedAkun.has(a.nama);
   const nm=esc(a.nama);
   return `<div class="card${active?" active":""}${a.enabled?"":" off"}${wd?" wdready":""}${sesiMati?" sesimati":""}${["STOP","ERROR"].includes(a.status)?" stopcard":""}${open?" open":""}" onclick="toggleAkun('${nm}')">
    <div class="row"><div class="avatar"
     style="background:linear-gradient(135deg,${color(a.nama)},#37C8E6)">${esc(a.nama[0].toUpperCase())}
     </div><div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
     <span class="st ${esc(a.status)}">● ${esc(a.status)}</span></div>
     <div class="rowmeta">A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"} • ${a.tugas}/${a.max_hari}${jeda}</div></div>
     <span class="rowq">Q${a.q}</span>
     <span class="rowbal">${bal}</span><span class="chev">›</span></div>
    <div class="bar"><i style="width:${pct}%"></i></div>
    ${open?`<div class="detail" onclick="event.stopPropagation()">
    ${sesiMati?'<span class="sesibadge">⚠ SESI MATI</span> ':""}
    ${wd?'<span class="wdbadge">SIAP WD</span>':""}
    <div class="target">${esc(a.status)} → ${esc(a.target)}${jeda}</div>
    ${a.info?`<div class="info" title="${esc(a.info)}">${esc(a.info)}</div>`:""}
    <div class="cardbtns">
     ${sesiMati?`<button class="repair" onclick="perbaikiSesi('${nm}')">🔧 PERBAIKI SESI</button>`:""}
     ${!a.enabled
      ?`<button class="on" onclick="akunControl('${nm}','jalan')">▶ JALANKAN AKUN</button>`
      :["STOP","ERROR","SELESAI"].includes(a.status)
       ?`<button class="on" onclick="akunControl('${nm}','jalan')">▶ COBA LAGI</button>`
       :`<button class="offbtn" onclick="akunControl('${nm}','stop')">■ STOP AKUN</button>`}
     <button onclick="akunControl('${nm}','ganti-ip')">🌐 GANTI IP</button>
     <button onclick="pasangCookie('${nm}')">🍪 Cookie</button>
     <button class="del" onclick="hapusAkun('${nm}')">🗑 Hapus</button>
    </div></div>`:""}
   </div>`}).join("");
}
function fmtWaktu(ts){
 if(!ts)return"-";
 return new Date(ts*1000).toLocaleString("id-ID",
  {weekday:"short",day:"numeric",month:"short",
   hour:"2-digit",minute:"2-digit"});}
function fmtSisa(sec){
 if(sec<=0)return"waktunya recheck otomatis";
 const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60);
 return h>=24?Math.floor(h/24)+" hari "+(h%24)+" jam lagi"
  :h>0?h+" jam "+m+" menit lagi":m+" menit lagi";}
function renderFeedback(d){
 const box=document.getElementById("fb_cards");
 const list=d.accounts.filter(a=>a.feedback)
  .slice().sort((x,y)=>x.feedback_until-y.feedback_until);
 document.getElementById("fb_count").textContent=
  list.length?"("+list.length+")":"";
 if(!list.length){box.innerHTML=
  '<div class="empty">Tidak ada akun kena FeedbackRequired. Semua di tab Akun.</div>';
  return;}
 box.innerHTML=list.map(a=>{
  const nm=esc(a.nama);
  const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
  return `<div class="card stopcard">
   <div class="row"><div class="avatar"
    style="background:linear-gradient(135deg,${color(a.nama)},#FF7A7A)">${esc(a.nama[0].toUpperCase())}
    </div><div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
    <span class="st FEEDBACK">● FEEDBACK</span></div>
    <div class="rowmeta">A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"} • ${a.tugas}/${a.max_hari} • Q${a.q}</div></div>
    <span class="rowbal">${bal}</span></div>
   <div class="detail" style="display:block">
   <div class="target">Kena sejak ${fmtWaktu(a.feedback_since)}${a.feedback_action?" • aksi dibekukan: "+esc(a.feedback_action):""}${a.feedback_count>1?" • ke-"+a.feedback_count:""}</div>
   <div class="target">Selesai / recheck otomatis: <b>${fmtWaktu(a.feedback_until)}</b> (${fmtSisa(a.jeda_sisa)})</div>
   ${a.feedback_message?`<div class="info" title="${esc(a.feedback_message)}">${esc(a.feedback_message)}</div>`:""}
   <div class="cardbtns">
    <button class="on" onclick="akunControl('${nm}','jalan')">▶ COBA LAGI SEKARANG</button>
    <button onclick="pasangCookie('${nm}')">🍪 Cookie</button>
    <button class="del" onclick="hapusAkun('${nm}')">🗑 Hapus</button>
   </div></div></div>`}).join("");
}
function renderSuspend(d){
 const box=document.getElementById("susp_cards");
 const list=d.accounts.filter(a=>a.suspend)
  .slice().sort((x,y)=>x.suspend_until-y.suspend_until);
 document.getElementById("susp_count").textContent=
  list.length?"("+list.length+")":"";
 if(!list.length){box.innerHTML=
  '<div class="empty">Tidak ada akun suspend/checkpoint. Semua di tab Akun.</div>';
  return;}
 box.innerHTML=list.map(a=>{
  const nm=esc(a.nama);
  const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
  return `<div class="card suspendcard">
   <div class="row"><div class="avatar"
    style="background:linear-gradient(135deg,${color(a.nama)},#FFB84D)">${esc(a.nama[0].toUpperCase())}
    </div><div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
    <span class="st SUSPEND">● SUSPEND</span></div>
    <div class="rowmeta">A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"} • ${a.tugas}/${a.max_hari} • Q${a.q}</div></div>
    <span class="rowbal">${bal}</span></div>
   <div class="detail" style="display:block">
   ${a.suspend_since?`<div class="target">Kena sejak ${fmtWaktu(a.suspend_since)}</div>`:""}
   <div class="target">Recheck otomatis: <b>${fmtWaktu(a.suspend_until)}</b> (${fmtSisa(a.jeda_sisa)})</div>
   ${a.suspend_info?`<div class="info" title="${esc(a.suspend_info)}">${esc(a.suspend_info)}</div>`:""}
   <div class="cardbtns">
    <button class="on" onclick="akunControl('${nm}','jalan')">▶ COBA LAGI SEKARANG</button>
    <button onclick="pasangCookie('${nm}')">🍪 Cookie</button>
    <button class="del" onclick="hapusAkun('${nm}')">🗑 Hapus</button>
   </div></div></div>`}).join("");
}
async function refresh(){
 try{
  const r=await fetch("/api/status");
  if(r.status===401){location.href="/login";return}
  const d=await r.json();
  lastData=d;
  const aktif=document.getElementById("aktif");
  aktif.textContent=d.running?"● AKTIF":"BERHENTI";
  aktif.className="pill"+(d.running?"":" off");
  document.getElementById("totalbal").textContent=
   "$"+d.total_balance.toFixed(4);
  document.getElementById("sub").textContent=
   d.accounts.length+" akun • follow + like • auto WD > $0.10";
  const cnt=f=>d.accounts.filter(f).length;
  document.getElementById("st_aktif").textContent=
   cnt(a=>a.enabled&&!a.feedback&&!a.suspend&&!["STOP","ERROR","SESI MATI"].includes(a.status));
  document.getElementById("st_jeda").textContent=
   cnt(a=>!a.feedback&&!a.suspend&&["jeda","cooldown","nunggu","penuh"].includes(a.status));
  document.getElementById("st_stop").textContent=
   cnt(a=>!a.feedback&&!a.suspend&&(["STOP","ERROR","SESI MATI"].includes(a.status)||!a.enabled));
  document.getElementById("st_macet").textContent=
   cnt(a=>!a.feedback&&!a.suspend&&a.status==="macet");
  document.getElementById("st_wd").textContent=
   cnt(a=>a.balance!=null&&a.balance>0.10);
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
  renderAccounts(d);
  renderFeedback(d);
  renderSuspend(d);
  renderWdLog(d.wd_log);
  const ev=document.getElementById("events");
  ev.innerHTML=d.events&&d.events.length?d.events.map(e=>{
   const t=new Date(e.time*1000).toLocaleTimeString("id-ID");
   return `<div class="ev"><span class="dot"></span><b>${t}</b><span>${esc(e.text)}</span></div>`}).join("")
   :'<div class="ev">Belum ada riwayat.</div>';
 }catch(e){}
}
let wdLogData=null,wdFilterStatus="semua";
const WD_LABEL={submitted:"TERKIRIM",repeated:"SUDAH DIAJUKAN",
error:"ERROR",skipped:"DILEWATI"};
function wdFilter(st,btn){wdFilterStatus=st;
 document.querySelectorAll("#wd_filter button").forEach(b=>
  b.classList.toggle("on",b===btn));
 renderWdLog(wdLogData);}
function renderWdLog(wl){
 if(wl)wdLogData=wl;
 const box=document.getElementById("wdlog");
 if(!wdLogData){return}
 const t=wdLogData.totals||{};
 document.getElementById("wd_today").textContent=
  "$"+(t.today||0).toFixed(2)+" ("+(t.today_count||0)+"x)";
 document.getElementById("wd_all").textContent=
  "$"+(t.all||0).toFixed(2)+" ("+(t.all_count||0)+"x)";
 const rows=(wdLogData.records||[]).filter(r=>
  wdFilterStatus==="semua"||r.status===wdFilterStatus);
 box.innerHTML=rows.length?rows.map(r=>{
  const w=new Date(r.time*1000);
  const jam=w.toLocaleDateString("id-ID",{day:"numeric",month:"short"})
   +" "+w.toLocaleTimeString("id-ID",{hour:"2-digit",minute:"2-digit"});
  const amt=r.amount>0?'<span class="wdamt">$'+r.amount.toFixed(2)
   +"</span> ":"";
  const id=r.withdrawal_id?" • ID "+esc(r.withdrawal_id):"";
  const wal=r.wallet_masked?" • "+esc(r.wallet_masked):"";
  const code=r.code&&r.status==="error"?" • "+esc(r.code):"";
  return `<div class="wdrow"><b>${jam}</b>
   <span class="wdst ${esc(r.status)}">${WD_LABEL[r.status]||esc(r.status)}</span>
   <span>${amt}<b style="color:#F2F6FA">${esc(r.account)}</b>${id}${wal}${code}
   <br>${esc(r.message)}</span></div>`}).join("")
  :'<div class="ev">Tidak ada catatan dengan filter ini.</div>';
}
async function exportWdLog(){
 const r=await fetch("/api/wd-log/export",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({csrf:CSRF})});
 if(!r.ok){document.getElementById("msg").textContent=
  "Export log WD gagal ("+r.status+")";return}
 const blob=await r.blob();
 const a=document.createElement("a");
 a.href=URL.createObjectURL(blob);a.download="panel-tugas-wd-log.json";
 a.click();URL.revokeObjectURL(a.href);
 document.getElementById("msg").textContent=
  "Log WD terdownload (wallet cuma ujung tersamar).";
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
async function tambahSessionid(){
 const btn=document.getElementById("sid_btn");
 btn.disabled=true;btn.textContent="LOGIN SESSIONID... tunggu";
 const body={username:document.getElementById("sid_user").value.trim(),
  sessionid:document.getElementById("sid_input").value.trim(),
  cookie:document.getElementById("sid_cookie").value.trim()};
 document.getElementById("sid_input").value="";
 document.getElementById("sid_cookie").value="";
 await post("/api/sessionid",body);
 btn.disabled=false;btn.textContent="LOGIN SESSIONID";
}
function sesiFileDipilih(inp){
 const f=inp.files[0];if(!f)return;
 document.getElementById("i_user").value=
  f.name.replace(/[.]json$/i,"");
}
function perbaikiSesi(nama){
 showTab("setting");
 document.getElementById("sid_user").value=nama;
 document.getElementById("sid_cookie").value="";
 document.getElementById("i_user").value=nama;
 document.getElementById("i_cookie").value="";
 document.getElementById("msg").textContent=
  "Perbaiki sesi "+nama+": tempel sessionid baru dari Ig Hub, "+
  "cookie kosongkan saja biar cookie pr.social lama tetap dipakai, "+
  "lalu tekan LOGIN SESSIONID. (Atau import file session JSON di "+
  "kotak bawahnya.) Akun otomatis coba lagi.";
 document.getElementById("sessionid_box")
  .scrollIntoView({behavior:"smooth",block:"start"});
 setTimeout(()=>document.getElementById("sid_input").focus(),400);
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
function tickClock(){const n=new Date();
 document.getElementById("clock").textContent=
  n.toLocaleDateString("id-ID",{weekday:"long",day:"numeric",
   month:"long",year:"numeric"})+" • "+
  n.toLocaleTimeString("id-ID");}
tickClock();setInterval(tickClock,1000);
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
                elif action == "ulang":
                    msg = engine.restart_idle()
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
            elif path == "/api/sessionid":
                self._json(200,
                           {"message": tambah_sessionid(engine, body)})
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
            elif path == "/api/wd-log/export":
                data = engine.store.wd_log_export_json().encode()
                record_event("Export log withdraw dari dashboard.")
                self._send(200, data, "application/json", {
                    "Content-Disposition":
                        'attachment; filename="panel-tugas-wd-log.json"'})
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


def tambah_sessionid(engine, body):
    """Tambah/perbaiki akun via sessionid (Ig Hub/browser), tanpa
    password. Sessionid dipakai sesaat buat verifikasi, tidak
    pernah dicatat/ditampilkan; error sudah di-scrub di ig.py.
    Akun lama: cookie pr.social kosong = cookie lama dipertahankan.
    Akun baru tanpa cookie = BELUM COOKIE. Gagal = tidak ada akun
    kosong tertinggal, sesi lama tidak ditimpa."""
    username = (body.get("username") or "").strip().lstrip("@")
    raw = (body.get("sessionid") or "").strip()
    cookie = (body.get("cookie") or "").strip()
    if not username:
        return "Isi username IG dulu."
    if not raw:
        return ("Tempel sessionid / cookie string lengkap dulu "
                "(dari Ig Hub yang sudah login).")
    store = engine.store
    a = store.find(username)
    akun_lama = a is not None
    was_sesi_mati = bool(a and (a.get("sesi_mati")
                         or (a.get("_rt") or {}).get("status")
                         == "SESI MATI"))
    was_enabled = bool(a and a.get("enabled", True) is not False)
    if a is None:
        # Belum dimasukkan ke store: kalau gagal, tidak ada akun
        # kosong tertinggal.
        a = eng.normalize_account({"nama": username})
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
    out = ig.login_sessionid_account(
        username, raw, a,
        proxy=eng.proxy_url(store.settings, username,
                            a.get("proxy_salt", 0)))
    raw = ""
    if not out.get("ok"):
        msg = ("Login sessionid GAGAL: "
               + str(out.get("error"))[:400])
        record_event(f"[{username}] {msg}")
        return msg
    if not akun_lama:
        store.accounts.append(a)
    a["settings"] = out.get("settings") or a["settings"]
    a["sessionid"] = out.get("sessionid") or a["sessionid"]
    a["ds_user_id"] = out.get("ds_user_id") or a["ds_user_id"]
    a["csrftoken"] = out.get("csrftoken") or a.get("csrftoken", "")
    a["auth_token"] = out.get("auth_token") or a.get("auth_token", "")
    a["mid"] = out.get("mid") or a.get("mid", "")
    a["sesi_mati"] = False
    a["checkpoint_info"] = ""
    a["checkpoint_since"] = 0
    a["checkpoint_recheck_at"] = 0
    rt = a.setdefault("_rt", {"status": "antri", "target": "-",
                              "info": "", "jeda_sampai": 0,
                              "macet_count": 0})
    if rt.get("status") in ("SESI MATI", "STOP", "ERROR", "macet"):
        rt.update(status="antri", info="", macet_count=0,
                  jeda_sampai=0)
    store.save()
    # Cookie kosong = cookie pr.social lama dipertahankan apa
    # adanya; hanya cookie terisi yang dipasang.
    if cookie:
        hasil = engine.pasang_cookie(a, cookie)
        msg = (f"OK sesi @{a['nama']} terverifikasi hidup. "
               f"{hasil}")
    elif eng.account_state(a) == "LENGKAP":
        msg = (f"OK sesi @{a['nama']} terverifikasi hidup, cookie "
               "pr.social lama tetap dipakai, status LENGKAP.")
    else:
        msg = (f"OK sesi @{a['nama']} terverifikasi hidup, status "
               "BELUM COOKIE. Pasangkan cookie pr.social di kartu "
               "akunnya.")
    if eng.account_state(a) == "LENGKAP" and \
            (was_sesi_mati or was_enabled or akun_lama):
        hasil_jalan = engine.start_account(a["nama"])
        msg += f" Otomatis coba lagi: {hasil_jalan}"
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
    akun_lama = a is not None
    was_sesi_mati = bool(a and (a.get("sesi_mati")
                         or (a.get("_rt") or {}).get("status")
                         == "SESI MATI"))
    was_enabled = bool(a and a.get("enabled", True) is not False)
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
    rt = a.setdefault("_rt", {"status": "antri", "target": "-",
                              "info": "", "jeda_sampai": 0,
                              "macet_count": 0})
    if rt.get("status") in ("SESI MATI", "STOP", "ERROR", "macet"):
        rt.update(status="antri", info="", macet_count=0,
                  jeda_sampai=0)
    store.save()
    # Cookie kosong = cookie pr.social lama dipertahankan apa
    # adanya (tidak ditimpa); hanya cookie terisi yang dipasang.
    if cookie:
        hasil = engine.pasang_cookie(a, cookie)
        msg = f"Sesi {a['nama']} tersimpan. {hasil}"
    elif eng.account_state(a) == "LENGKAP":
        msg = (f"Sesi {a['nama']} tersimpan, cookie pr.social lama "
               "tetap dipakai, status LENGKAP.")
    else:
        msg = (f"Sesi {a['nama']} tersimpan, BELUM COOKIE. Tekan "
               "tombol Pasang/Ganti Cookie di kartunya.")
    # Perbaikan sesi (akun lama / sesi mati / akun menyala):
    # langsung coba lagi tanpa nunggu tombol COBA LAGI.
    if eng.account_state(a) == "LENGKAP" and \
            (was_sesi_mati or was_enabled or akun_lama):
        hasil_jalan = engine.start_account(a["nama"])
        msg += f" Otomatis coba lagi: {hasil_jalan}"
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
