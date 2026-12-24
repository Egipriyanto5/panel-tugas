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
<title>Panel Tugas - Login</title><style>*{box-sizing:border-box}body{margin:0;color:#edf2f7;
font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;
justify-content:center;min-height:100vh;padding:16px;
background:radial-gradient(900px 420px at 85% -120px,rgba(52,211,153,.10),transparent 60%),#0d1117}
.card{background:#151b25;border:1px solid #273142;border-radius:18px;
padding:32px 28px;width:min(92vw,380px);
box-shadow:0 24px 60px rgba(0,0,0,.5)}
.logo{width:54px;height:54px;border-radius:16px;display:flex;
align-items:center;justify-content:center;font-size:26px;font-weight:900;
color:#34d399;background:#0d2b21;border:1px solid rgba(52,211,153,.35);margin-bottom:16px}
h1{margin:0 0 4px;font-size:28px;letter-spacing:-.5px}.sub{color:#9aa8ba;margin:0 0 20px;
font-size:14px}
input{width:100%;padding:14px;border-radius:14px;border:1px solid #273142;background:#11161f;color:#edf2f7;font-size:16px;outline:none}
input:focus{border-color:#2EE6A8;box-shadow:0 0 0 3px rgba(46,230,168,.18)}
button{width:100%;margin-top:14px;padding:14px;border:0;cursor:pointer;
border-radius:11px;background:#34d399;color:#06281c;font-size:16px;
font-weight:800;box-shadow:0 10px 24px rgba(46,230,168,.28)}
button:active{transform:scale(.98)}
.err{color:#fb7185;font-size:14px;margin:12px 0 0}
</style></head><body><form class="card" method="post" action="/login">
<div class="logo">P</div>
<h1>Panel Tugas</h1><p class="sub">Masukkan password dashboard</p>
<input type="password" name="password" autofocus
autocomplete="current-password" placeholder="Password">
<button type="submit">MASUK</button>
__ERR__
</form></body></html>"""

DASH_HTML = """<!doctype html><html lang="id"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark"><title>Panel Tugas</title><style>
:root{--bg:#0d1117;--bg2:#11161f;--panel:#151b25;--panel2:#1a212e;--panel3:#202938;--line:#273142;--line2:#323f55;--text:#edf2f7;--muted:#9aa8ba;--faint:#6f7f95;--mint:#34d399;--mint-dark:#0d2b21;--mint-ink:#06281c;--amber:#fbbf24;--amber-bg:#2b2110;--red:#fb7185;--red-bg:#2d1620;--blue:#60a5fa;--blue-bg:#14253d;--orange:#fb923c;--orange-bg:#2c1c0e;--radius:14px;--shadow:0 18px 50px rgba(0,0,0,.28)}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:radial-gradient(900px 420px at 85% -120px,rgba(52,211,153,.10),transparent 60%),var(--bg);color:var(--text);font-family:"Avenir Next","Segoe UI",system-ui,-apple-system,BlinkMacSystemFont,sans-serif;font-size:15px;line-height:1.5;padding:0 0 112px}
button,input,select,textarea{font:inherit}button{cursor:pointer}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible,a:focus-visible{outline:2px solid var(--mint);outline-offset:2px}
.wrap{max-width:1180px;margin:0 auto;padding:22px 18px 10px}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:18px}
.brand{display:flex;align-items:center;gap:12px;min-width:0}
.brand-mark{width:42px;height:42px;border-radius:12px;flex:0 0 auto;display:grid;place-items:center;background:var(--mint-dark);border:1px solid rgba(52,211,153,.35);color:var(--mint);font-weight:800}
.brand h1{font-size:19px;line-height:1.2;margin:0}.brand p{margin:2px 0 0;color:var(--muted);font-size:13px}
.clock{color:var(--faint);font-size:12.5px;margin-top:1px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:8px 13px;border-radius:999px;background:var(--mint-dark);border:1px solid rgba(52,211,153,.35);color:#a7f3d0;font-size:13px;font-weight:600;white-space:nowrap}
.pill.off{background:var(--amber-bg);border-color:rgba(251,191,36,.4);color:#fde68a}
.hero{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:18px;padding:22px;box-shadow:var(--shadow)}
.hero-grid{display:grid;grid-template-columns:1.35fr 1fr;gap:22px;align-items:end}
.eyebrow{color:var(--muted);font-size:13px;font-weight:600;margin:0 0 6px}
.totalbal{font-size:clamp(38px,6vw,54px);line-height:1.02;font-weight:750;letter-spacing:-.03em;margin:0;font-variant-numeric:tabular-nums}
.sub{color:var(--muted);margin:10px 0 0;font-size:14px}
.hero-actions{display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap}
.btn{min-height:42px;padding:10px 16px;border-radius:11px;border:1px solid var(--line2);background:var(--panel3);color:var(--text);font-weight:650;font-size:14px;display:inline-flex;align-items:center;justify-content:center;gap:8px;text-decoration:none}
.btn:hover{background:#263248}.btn.primary{background:var(--mint);border-color:var(--mint);color:var(--mint-ink)}
.btn.danger{background:transparent;border-color:rgba(251,113,133,.5);color:#fda4af}
.btn.small{min-height:36px;padding:7px 12px;font-size:13px;border-radius:9px}
.alert{margin-top:18px;display:none;gap:13px;align-items:flex-start;background:var(--amber-bg);border:1px solid rgba(251,191,36,.38);border-radius:var(--radius);padding:15px 16px}
.alert.show{display:flex}.alert.suspendalert{background:var(--orange-bg);border-color:rgba(251,146,60,.42)}
.alert h2{font-size:15px;margin:0 0 2px}.alert p{margin:0;color:#e7d9b8;font-size:13.5px}.alert .btn{margin-left:auto;flex:0 0 auto}
.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-top:14px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:15px 16px;text-align:left;color:var(--text);width:100%}
.stat:hover{border-color:var(--line2);background:var(--panel2)}
.stat .k{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:13px;font-weight:600}
.stat b{display:block;font-size:29px;font-weight:750;line-height:1.15;margin-top:4px}
.stat .d{display:block;color:var(--faint);font-size:12.5px;margin-top:2px}
.dotc{width:8px;height:8px;border-radius:50%;flex:0 0 auto;display:inline-block}
#msg{color:#a7f3d0;font-size:14px;min-height:20px;margin:12px 2px 0;font-weight:600}
.tabs{position:sticky;top:0;z-index:30;margin:20px -18px 0;padding:10px 18px;background:rgba(13,17,23,.92);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.tabs-inner{display:grid;grid-template-columns:repeat(6,1fr);gap:6px;max-width:1144px;margin:0 auto}
.tabs button{min-height:44px;border:1px solid transparent;background:transparent;color:var(--muted);border-radius:11px;font-weight:650;font-size:14px;padding:8px 6px;display:flex;align-items:center;justify-content:center;gap:7px}
.tabs button:hover{color:var(--text);background:var(--panel2)}
.tabs button.on{background:var(--panel3);color:var(--text);border-color:var(--line2)}
.tabs .count{font-size:11.5px;font-weight:700;padding:1px 7px;border-radius:999px;background:var(--amber-bg);color:var(--amber);border:1px solid rgba(251,191,36,.35)}
.tabs .count:empty{display:none}
.tabpanel{display:none!important}.tabpanel{padding-top:20px}.tabpanel.on{display:block!important}
.panel-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:14px;flex-wrap:wrap}
.panel-head h2{font-size:21px;margin:0}.panel-head p{margin:3px 0 0;color:var(--muted);font-size:13.5px}
.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
.searchbar{position:relative;flex:1 1 240px;max-width:420px}
.searchbar input,.toolbar select{width:100%;min-height:42px;background:var(--panel);border:1px solid var(--line);border-radius:11px;color:var(--text);padding:10px 13px;font-size:14px}
.toolbar select{width:auto;min-width:170px}
.chips{display:flex;gap:8px;flex-wrap:wrap}
.chips button{min-height:38px;padding:7px 13px;border-radius:999px;border:1px solid var(--line);background:var(--panel);color:var(--muted);font-size:13px;font-weight:650;display:inline-flex;align-items:center;gap:6px}
.chips button.on{background:var(--mint-dark);border-color:rgba(52,211,153,.45);color:#a7f3d0}
#cards{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:16px}
.card:hover{border-color:var(--line2)}
#cards .card{cursor:pointer}.card.off{opacity:.55}
.card.wdready{border-color:rgba(96,165,250,.5)}
.card.sesimati,.card.stopcard{border-color:rgba(251,113,133,.5)}
.card.suspendcard{border-color:rgba(251,146,60,.55)}
.row{display:flex;align-items:flex-start;gap:12px}
.avatar{width:40px;height:40px;border-radius:50%;flex:0 0 auto;display:grid;place-items:center;background:var(--panel3);border:1px solid var(--line2);color:#c7d2e0;font-size:15px;font-weight:750}
.rowmain{min-width:0;flex:1}.nameline{display:flex;align-items:center;gap:8px;min-width:0;flex-wrap:wrap}
.name{font-weight:700;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.rowmeta{color:var(--faint);font-size:12.5px;margin-top:1px}
.rowbal{text-align:right;flex:0 0 auto;font-weight:750;font-size:16px;font-variant-numeric:tabular-nums}
.rowbal small{display:block;color:var(--faint);font-size:11.5px;font-weight:500}
.chev{color:var(--faint);transition:transform .2s}.card.open .chev{transform:rotate(90deg)}
.st{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:700;padding:3px 10px;border-radius:999px;border:1px solid var(--line2);background:#1d2532;color:#b7c2d2;white-space:nowrap}
.st.jeda,.st.cooldown,.st.nunggu,.st.penuh,.st.FEEDBACK{background:var(--amber-bg);border-color:rgba(251,191,36,.4);color:#fde68a}
.st.follow,.st.like,.st.kerja,.st.login,.st.antri{background:var(--mint-dark);border-color:rgba(52,211,153,.4);color:#a7f3d0}
.st.macet,.st.STOP,.st.ERROR,.st.SESI{background:var(--red-bg);border-color:rgba(251,113,133,.4);color:#fecdd3}
.st.SUSPEND{background:var(--orange-bg);border-color:rgba(251,146,60,.45);color:#fed7aa}
.progress-row{display:flex;justify-content:space-between;gap:10px;margin:15px 0 7px;font-size:13px;color:var(--muted)}
.bar{height:8px;border-radius:999px;background:#232d3d;overflow:hidden}.bar i{display:block;height:100%;border-radius:999px;background:var(--mint);transition:width .6s}
.meta-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px}
.meta{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:9px 11px}
.meta .k{color:var(--faint);font-size:11.5px;font-weight:600}.meta .v{font-size:14px;font-weight:700;margin-top:1px}
.detail{margin-top:14px;cursor:default}
.target{color:var(--muted);font-size:13.5px;margin-top:6px;word-break:break-word}.target b{color:var(--text)}
.info{color:#fecdd3;font-size:13.5px;margin-top:8px;word-break:break-word;background:var(--red-bg);border:1px solid rgba(251,113,133,.3);border-radius:11px;padding:9px 11px}
.sesibadge,.wdbadge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:11.5px;font-weight:800;margin-right:6px}
.sesibadge{background:var(--red-bg);color:#fecdd3;border:1px solid rgba(251,113,133,.45)}
.wdbadge{background:var(--blue-bg);color:#bfdbfe;border:1px solid rgba(96,165,250,.45)}
.cardbtns{display:flex;gap:8px;margin-top:14px;flex-wrap:wrap}
.cardbtns button{flex:1 1 auto;min-height:38px;padding:8px 10px;border-radius:10px;border:1px solid var(--line2);background:var(--panel3);color:var(--text);font-size:13px;font-weight:700}
.cardbtns .on{background:var(--mint);border-color:var(--mint);color:var(--mint-ink)}
.cardbtns .repair{background:var(--amber);border-color:var(--amber);color:#2b2110}
.cardbtns .offbtn,.cardbtns .del{background:transparent;color:#fda4af;border-color:rgba(251,113,133,.4)}
.empty{grid-column:1/-1;text-align:center;color:var(--muted);padding:38px 18px;border:1px dashed var(--line2);border-radius:var(--radius);background:var(--panel)}
.summary-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:14px}
.summary{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:16px}
.summary .k{color:var(--muted);font-size:13px;font-weight:600}.summary .v{font-size:24px;font-weight:750;margin-top:3px}.summary .d{color:var(--faint);font-size:12.5px;margin-top:2px}
#fb_cards,#susp_cards{display:grid;gap:12px}
.note{display:flex;gap:10px;background:var(--blue-bg);border:1px solid rgba(96,165,250,.32);color:#c9defc;border-radius:11px;padding:12px 14px;font-size:13px;margin-top:14px}
.note.warn{background:var(--amber-bg);border-color:rgba(251,191,36,.35);color:#f3e3bb}
.settings{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:19px;margin-bottom:14px;scroll-margin-top:84px}
.settings h2{margin:0;font-size:16.5px}.settings .desc{margin:4px 0 0;color:var(--muted);font-size:13.5px}
.setting-nav{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
.setting-nav a{color:var(--muted);text-decoration:none;font-size:13px;font-weight:650;padding:8px 12px;border:1px solid var(--line);border-radius:999px;background:var(--panel)}
.setting-nav a:hover{color:var(--text);border-color:var(--line2)}
.segmented{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;background:var(--bg2);border:1px solid var(--line);border-radius:12px;padding:5px;margin:16px 0}
.segmented button{min-height:42px;border:1px solid transparent;background:transparent;color:var(--muted);border-radius:9px;font-weight:700;font-size:13.5px;padding:8px 6px}
.segmented button[aria-pressed="true"]{background:var(--panel3);color:var(--text);border-color:var(--line2)}
.method-form{display:none}.method-form.active{display:block}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:13px}
label{color:#d5dee9;font-size:13px;font-weight:650;display:block}
input,textarea{width:100%;margin-top:6px;min-height:42px;padding:10px 13px;border-radius:11px;border:1px solid var(--line);background:var(--panel);color:var(--text);font-size:15px;outline:none}
.settings input,.settings textarea{background:var(--bg2)}
textarea{min-height:76px;resize:vertical;font-size:13.5px}
input:focus,textarea:focus{border-color:var(--mint);box-shadow:0 0 0 3px rgba(52,211,153,.15)}
input[type=checkbox]{width:20px;height:20px;min-height:20px;accent-color:var(--mint);margin:0}
.checkrow{display:flex;align-items:center;gap:10px;margin-top:14px}
.save{width:100%;margin-top:14px;min-height:44px;padding:11px 16px;border-radius:11px;border:1px solid var(--line2);background:var(--panel3);color:var(--text);font-weight:700;cursor:pointer}
.save.primary{background:var(--mint);border-color:var(--mint);color:var(--mint-ink)}
.save:disabled{opacity:.55}
.warn{color:#f3e3bb;font-size:13px;background:var(--amber-bg);border:1px solid rgba(251,191,36,.3);border-radius:11px;padding:11px 13px}
.listcard{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.ev,.wdrow{display:flex;gap:12px;align-items:flex-start;color:var(--muted);font-size:13.5px;padding:14px 16px;border-top:1px solid var(--line);word-break:break-word}
.ev:first-child,.wdrow:first-child{border-top:0}
.ev .dot{flex:0 0 8px;width:8px;height:8px;border-radius:50%;margin-top:6px;background:var(--mint)}
.ev b,.wdrow>b{color:var(--blue);font-weight:700;white-space:nowrap;font-variant-numeric:tabular-nums}
.wdfilter{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.wdfilter button{min-height:38px;padding:7px 13px;border-radius:999px;border:1px solid var(--line);background:var(--panel);color:var(--muted);font-size:13px;font-weight:650}
.wdfilter button.on{background:var(--mint-dark);border-color:rgba(52,211,153,.45);color:#a7f3d0}
.wdst{flex:0 0 auto;padding:3px 10px;border-radius:999px;font-size:11.5px;font-weight:800;border:1px solid}
.wdst.submitted{background:var(--mint-dark);color:#a7f3d0;border-color:rgba(52,211,153,.4)}
.wdst.repeated{background:var(--amber-bg);color:#fde68a;border-color:rgba(251,191,36,.4)}
.wdst.error{background:var(--red-bg);color:#fecdd3;border-color:rgba(251,113,133,.4)}
.wdst.skipped{background:#1d2532;color:#b7c2d2;border-color:var(--line2)}
.wdamt{color:var(--mint);font-weight:800;white-space:nowrap}
.controls{position:fixed;left:0;right:0;bottom:0;z-index:40;background:rgba(15,20,28,.94);backdrop-filter:blur(12px);border-top:1px solid var(--line);padding:11px 16px calc(11px + env(safe-area-inset-bottom,0px))}
.controls-inner{max-width:1144px;margin:0 auto;display:flex;gap:10px;align-items:center}
.action-state{color:var(--muted);font-size:13px;margin-right:auto;min-width:0}.action-state strong{color:var(--text)}
.controls button{min-height:44px;padding:10px 15px;border-radius:11px;border:1px solid var(--line2);background:var(--panel3);color:var(--text);font-weight:700;font-size:13.5px;white-space:nowrap}
.controls .jalan{background:var(--mint);border-color:var(--mint);color:var(--mint-ink)}
.controls .ulang{background:var(--blue-bg);border-color:rgba(96,165,250,.45);color:#bfdbfe}
.controls .stop{background:transparent;border-color:rgba(251,113,133,.5);color:#fda4af}
@media(max-width:900px){.hero-grid{grid-template-columns:1fr}.hero-actions{justify-content:flex-start}#cards{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}}
@media(max-width:620px){.wrap{padding:16px 13px 8px}.brand p{display:none}.hero{padding:18px 16px}.alert{flex-wrap:wrap}.alert .btn{margin-left:0;width:100%}.stats{grid-template-columns:repeat(2,1fr)}.stat:last-child{grid-column:span 2}.tabs{margin-left:-13px;margin-right:-13px;padding-left:13px;padding-right:13px}.tabs-inner{grid-template-columns:repeat(3,1fr)}.tabs button{font-size:13px}.summary-grid{grid-template-columns:1fr}.grid{grid-template-columns:1fr}.toolbar select{flex:1 1 100%}.searchbar{max-width:none}.action-state{display:none}.controls{padding-left:10px;padding-right:10px}.controls-inner{gap:6px}.controls button{flex:1;padding:10px 2px;font-size:11.5px}.meta-grid{gap:8px}.meta{padding:8px}.segmented button{font-size:12px}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}*{transition:none!important}}
</style></head><body>
<div class="wrap">
<header class="topbar"><div class="brand"><div class="brand-mark" aria-hidden="true">▦</div>
<div><h1>Panel Tugas</h1><p>Kelola &amp; pantau semua akun</p><div class="clock" id="clock">…</div></div></div>
<span class="pill" id="aktif">…</span></header>

<section class="hero" aria-label="Ringkasan saldo">
<div class="hero-grid"><div>
<p class="eyebrow">TOTAL SALDO</p>
<p class="totalbal" id="totalbal">$0.0000</p>
<p class="sub" id="sub">memuat…</p></div>
<div class="hero-actions">
<button class="btn" type="button" onclick="gotoTab('logwd')">Lihat penarikan</button>
<button class="btn primary" type="button" onclick="gotoTambah()">+ Tambah akun</button>
</div></div>

<div class="alert" id="fb_alert" role="status"><div>
<h2 id="fb_alert_title"></h2><p id="fb_alert_text"></p></div>
<button class="btn small" type="button" onclick="gotoTab('feedback')">Tinjau Feedback</button></div>
<div class="alert suspendalert" id="susp_alert" role="status"><div>
<h2 id="susp_alert_title"></h2><p id="susp_alert_text"></p></div>
<button class="btn small" type="button" onclick="gotoTab('suspend')">Tinjau Suspend</button></div>

<div class="stats" aria-label="Statistik akun">
<button class="stat" type="button" onclick="statFilter('semua')"><span class="k"><span class="dotc" style="background:#34d399"></span>Aktif</span><b><span id="st_aktif">0</span></b><span class="d">Sedang berjalan / antri</span></button>
<button class="stat" type="button" onclick="statFilter('jeda')"><span class="k"><span class="dotc" style="background:#fbbf24"></span>Jeda</span><b><span id="st_jeda">0</span></b><span class="d">Istirahat antar tugas</span></button>
<button class="stat" type="button" onclick="statFilter('stop')"><span class="k"><span class="dotc" style="background:#fb7185"></span>STOP</span><b><span id="st_stop">0</span></b><span class="d">Berhenti / sesi mati</span></button>
<button class="stat" type="button" onclick="statFilter('macet')"><span class="k"><span class="dotc" style="background:#60a5fa"></span>Macet</span><b><span id="st_macet">0</span></b><span class="d">Perlu dijalankan ulang</span></button>
<button class="stat" type="button" onclick="statFilter('siapwd')"><span class="k"><span class="dotc" style="background:#60a5fa"></span>Siap WD</span><b><span id="st_wd">0</span></b><span class="d">Saldo lewat $0.10</span></button>
</div></section>
<div id="msg" role="status"></div>

<nav class="tabs" aria-label="Bagian panel"><div class="tabs-inner" id="tabs" role="tablist">
<button class="on" type="button" role="tab" aria-selected="true" data-tab="akun" onclick="showTab('akun',this)">Akun</button>
<button type="button" role="tab" aria-selected="false" data-tab="feedback" onclick="showTab('feedback',this)">Feedback <span class="count" id="fb_count"></span></button>
<button type="button" role="tab" aria-selected="false" data-tab="suspend" onclick="showTab('suspend',this)">Suspend <span class="count" id="susp_count"></span></button>
<button type="button" role="tab" aria-selected="false" data-tab="logwd" onclick="showTab('logwd',this)">Log WD</button>
<button type="button" role="tab" aria-selected="false" data-tab="riwayat" onclick="showTab('riwayat',this)">Riwayat</button>
<button type="button" role="tab" aria-selected="false" data-tab="setting" onclick="showTab('setting',this)">Setting</button>
</div></nav>

<section class="tabpanel on" id="tab-akun">
<div class="panel-head"><div><h2>Akun</h2><p id="accountSummary">Memuat akun…</p></div>
<button class="btn primary" type="button" onclick="gotoTambah()">+ Tambah akun</button></div>
<div class="toolbar">
<div class="searchbar"><input id="akun_search" type="search" placeholder="Cari akun…" autocomplete="off" aria-label="Cari akun" oninput="akunSearch(this.value)"></div>
<div class="chips" id="akun_chips" aria-label="Filter status akun">
<button class="on" type="button" onclick="akunFilter('semua',this)">Semua</button>
<button type="button" onclick="akunFilter('jeda',this)"><span class="dotc" style="background:#fbbf24"></span>Jeda</button>
<button type="button" onclick="akunFilter('stop',this)"><span class="dotc" style="background:#fb7185"></span>STOP</button>
<button type="button" onclick="akunFilter('macet',this)"><span class="dotc" style="background:#60a5fa"></span>Macet</button>
<button type="button" onclick="akunFilter('siapwd',this)"><span class="dotc" style="background:#60a5fa"></span>Siap WD</button>
<button type="button" onclick="akunFilter('sesimati',this)">Sesi Mati</button></div>
<select id="akun_sort" aria-label="Urutkan akun" onchange="akunSort(this.value)">
<option value="status">Urutkan: Status</option><option value="saldo-desc">Saldo tertinggi</option>
<option value="saldo-asc">Saldo terendah</option><option value="progres">Progres tertinggi</option>
<option value="nama">Nama A–Z</option></select></div>
<div id="cards"></div></section>

<section class="tabpanel" id="tab-feedback">
<div class="panel-head"><div><h2>Feedback</h2>
<p>Akun kena FeedbackRequired: aksi dibekukan, istirahat sampai cooldown selesai, lalu dicek otomatis 1x. Lepas = balik ke tab Akun dan jalan lagi. Masih kena = istirahat lebih lama.</p></div></div>
<div class="summary-grid">
<div class="summary"><div class="k">Akun dibatasi</div><div class="v" id="fb_sum_count">0</div><div class="d">Menunggu cooldown</div></div>
<div class="summary"><div class="k">Saldo tertahan</div><div class="v" id="fb_sum_balance">$0.00</div><div class="d">Di akun Feedback</div></div>
<div class="summary"><div class="k">Recheck berikutnya</div><div class="v" id="fb_sum_next" style="font-size:19px;padding-top:5px">-</div><div class="d">Otomatis 1x percobaan</div></div></div>
<div id="fb_cards"></div>
<div class="note warn"><span><strong>COBA LAGI SEKARANG</strong> melewati cooldown. Terlalu cepat bisa memperpanjang pembatasan — pilihan aman biarkan recheck otomatis.</span></div>
</section>

<section class="tabpanel" id="tab-suspend">
<div class="panel-head"><div><h2>Suspend</h2>
<p>Akun kena suspend/checkpoint: istirahat total, dicek otomatis 1x tiap 1 jam. Lepas = balik ke tab Akun. Tetap kena = perbaiki manual di Ig Hub.</p></div></div>
<div class="summary-grid">
<div class="summary"><div class="k">Akun suspend</div><div class="v" id="susp_sum_count">0</div><div class="d">Checkpoint / suspend</div></div>
<div class="summary"><div class="k">Saldo tertahan</div><div class="v" id="susp_sum_balance">$0.00</div><div class="d">Di akun Suspend</div></div>
<div class="summary"><div class="k">Recheck berikutnya</div><div class="v" id="susp_sum_next" style="font-size:19px;padding-top:5px">-</div><div class="d">Otomatis tiap 1 jam</div></div></div>
<div id="susp_cards"></div></section>

<section class="tabpanel" id="tab-logwd">
<div class="panel-head"><div><h2>Log Withdraw</h2>
<p>Auto WD jalan sendiri saat saldo lewat $0.10, tanpa tombol manual. Wallet cuma ujung tersamar.</p></div></div>
<div class="summary-grid">
<div class="summary"><div class="k">Siap WD</div><div class="v" id="wd_ready">0 akun</div><div class="d">Saldo lewat $0.10</div></div>
<div class="summary"><div class="k">Terkirim hari ini</div><div class="v" id="wd_today">$0.00</div><div class="d">Submitted, belum tentu paid</div></div>
<div class="summary"><div class="k">Total terkirim</div><div class="v" id="wd_all">$0.00</div><div class="d">Semua catatan log</div></div></div>
<div class="wdfilter" id="wd_filter">
<button class="on" type="button" onclick="wdFilter('semua',this)">Semua</button>
<button type="button" onclick="wdFilter('submitted',this)">Terkirim</button>
<button type="button" onclick="wdFilter('repeated',this)">Sudah diajukan</button>
<button type="button" onclick="wdFilter('error',this)">Error</button>
<button type="button" onclick="wdFilter('skipped',this)">Dilewati</button></div>
<div class="listcard" id="wdlog"><div class="ev">Belum ada catatan withdraw.</div></div>
<button class="save" type="button" onclick="exportWdLog()">EXPORT LOG WD (download JSON, wallet tersamar)</button>
</section>

<section class="tabpanel" id="tab-riwayat">
<div class="panel-head"><div><h2>Riwayat</h2><p>Aktivitas terakhir panel.</p></div></div>
<div class="listcard" id="events"><div class="ev">Belum ada riwayat.</div></div>
</section>

<section class="tabpanel" id="tab-setting">
<div class="panel-head"><div><h2>Setting</h2><p>Tambah akun, backup, batas tugas, proxy, dan Auto WD.</p></div></div>
<nav class="setting-nav" aria-label="Bagian setting">
<a href="#tambah-akun">Tambah akun</a><a href="#backup">Backup</a><a href="#tugas-batas">Tugas &amp; batas</a>
<a href="#proxy">Proxy</a><a href="#auto-wd">Auto WD</a></nav>

<div class="settings" id="tambah-akun"><h2>Tambah akun</h2>
<p class="desc">Pilih satu metode. Hanya form metode terpilih yang tampil.</p>
<div class="segmented" role="group" aria-label="Metode tambah akun">
<button type="button" data-method="password" aria-pressed="true" onclick="setMethod('password')">Password + TOTP</button>
<button type="button" data-method="sessionid" aria-pressed="false" onclick="setMethod('sessionid')">Sessionid</button>
<button type="button" data-method="json" aria-pressed="false" onclick="setMethod('json')">Import JSON</button></div>

<div class="method-form active" id="method-password">
<div class="grid">
<label>Username IG (tanpa @)<input id="t_user" autocomplete="off"></label>
<label>Password IG<input id="t_pass" type="password" autocomplete="new-password"></label></div>
<label style="margin-top:12px">Kunci TOTP 2FA (kode rahasia authenticator, bukan 6 digit; kosongkan kalau tanpa 2FA)
<input id="t_totp" type="password" autocomplete="off"></label>
<label style="margin-top:12px">Cookie layanan (JSON cookie-editor, door/token/kd; boleh kosong, pasang belakangan)
<textarea id="t_cookie"></textarea></label>
<p class="warn">Password &amp; kunci TOTP hanya dipakai buat login saat itu juga, tidak disimpan, tidak dicatat. Login bisa 1 menit (nunggu kode TOTP segar). Jangan login beruntun cepat.</p>
<button class="save primary" id="t_btn" type="button" onclick="tambahAkun()">LOGIN + TAMBAH AKUN</button></div>

<div class="method-form" id="sessionid_box">
<h2 style="font-size:15px">Tambah / Perbaiki Akun via Sessionid</h2>
<p class="desc" style="margin-bottom:12px">Dari Ig Hub/browser yang sudah login, tanpa password. Buat akun baru dan memperbaiki SESI MATI/checkpoint yang sudah lepas: tempel sessionid baru, cookie pr.social lama tetap dipakai (kolom cookie kosongkan). Sesudah berhasil akun otomatis coba jalan lagi. Jangan jalankan akun sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @)<input id="sid_user" autocomplete="off"></label>
<label style="margin-top:12px">Sessionid / cookie string lengkap (kolom tersembunyi)
<input id="sid_input" type="password" autocomplete="new-password" placeholder="Tempel &lt;&lt;&lt;SESSIONID&gt;&gt;&gt; di sini"></label>
<label style="margin-top:12px">Cookie layanan OPSIONAL (JSON cookie-editor, door/token/kd; KOSONGKAN kalau memperbaiki akun lama, cookie lama tetap dipakai; akun baru tanpa cookie jadi BELUM COOKIE)
<textarea id="sid_cookie"></textarea></label>
<p class="warn">Sessionid itu akses login akun. Kolomnya tersembunyi, isinya tidak disimpan mentah dan tidak dicatat. Jangan dikirim ke siapa pun, jangan login beruntun.</p>
<button class="save primary" id="sid_btn" type="button" onclick="tambahSessionid()">LOGIN SESSIONID</button></div>

<div class="method-form" id="import_sesi_box">
<h2 style="font-size:15px">Import Sesi (instagrapi JSON)</h2>
<p class="desc" style="margin-bottom:12px">Buat akun baru dan memperbaiki SESI MATI/IG terblokir: import session IG baru, cookie pr.social lama tetap dipakai (kolom cookie kosongkan). Tanpa login password. Sesudah import akun otomatis coba jalan lagi. Jangan jalankan akun sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @; kosongkan kalau pilih file, otomatis dari nama file)
<input id="i_user" autocomplete="off" placeholder="otomatis dari nama file .json"></label>
<label style="margin-top:12px">Tempel isi file session JSON
<textarea id="i_json" placeholder="tempel session JSON di sini"></textarea></label>
<label style="margin-top:12px">Atau pilih file session .json
<input id="i_file" type="file" accept=".json,application/json" onchange="sesiFileDipilih(this)"></label>
<label style="margin-top:12px">Cookie layanan (JSON cookie-editor, door/token/kd; KOSONGKAN kalau memperbaiki sesi mati, cookie lama tetap dipakai)
<textarea id="i_cookie"></textarea></label>
<p class="warn">File session JSON itu akses login akun. Jangan dikirim ke siapa pun, jangan di-screenshot isinya.</p>
<button class="save primary" id="i_btn" type="button" onclick="importSesi()">IMPORT SESI</button></div>
</div>

<div class="settings" id="backup"><h2>Backup Semua Akun</h2>
<p class="warn">File export isinya akses login SEMUA akun. Jangan dikirim ke siapa pun. Wallet WD tidak ikut export, demi keamanan.</p>
<button class="save" type="button" onclick="exportAkun()">EXPORT SEMUA AKUN (download file)</button>
<label style="margin-top:14px">Import file backup (dari aplikasi Panel Tugas / VPS lain)
<input id="imp_file" type="file" accept=".json,application/json"></label>
<button class="save" type="button" onclick="importAkun()">IMPORT FILE ITU</button></div>

<div class="settings" id="tugas-batas"><h2>Tugas &amp; batas</h2>
<p class="desc">Follow + like, batas rolling per akun. Jeda submit tugas minimal 5 detik, target sisa tugas di atas 500.</p>
<div class="grid" style="margin-top:14px">
<label>Paralel akun<input id="s_paralel" type="number" min="1" max="50"></label>
<label>Batas per jam<input id="s_max_jam" type="number" min="1"></label>
<label>Batas per hari<input id="s_max_hari" type="number" min="1"></label>
<label>Jeda antar tugas (menit)<input id="s_jeda_menit" type="number" min="1"></label></div></div>

<div class="settings" id="proxy"><h2>Proxy Instagram (residential)</h2>
<p class="desc">IP VPS sering kena rate-limit Instagram (429). Proxy sticky per akun: tiap akun dapat IP sendiri yang tetap ±60 menit, GANTI IP dan rotasi otomatis saat 429/koneksi gagal. Hanya trafik Instagram lewat proxy, layanan tugas tetap langsung. Berlaku mulai akun dijalankan berikutnya.</p>
<label class="checkrow"><input id="s_proxy_on" type="checkbox">Proxy NYALA</label>
<div class="grid" style="margin-top:12px">
<label>Host proxy<input id="s_proxy_host" placeholder="gw.dataimpulse.com" autocomplete="off"></label>
<label>Port proxy<input id="s_proxy_port" type="number" min="1" max="65535"></label>
<label>Username proxy<input id="s_proxy_user" autocomplete="off" placeholder="username__cr.id"></label>
<label>Password proxy<input id="s_proxy_pass" type="password" autocomplete="new-password" placeholder="isi password proxy"></label></div>
<p class="warn" id="proxy_pass_note">Password proxy hanya disimpan di server, tidak pernah ditampilkan lagi. Kosongkan kalau tidak mau mengganti yang sudah tersimpan.</p>
<button class="save" id="proxy_test_btn" type="button" onclick="tesProxy()">SIMPAN + TES PROXY (cek IP keluar)</button></div>

<div class="settings" id="auto-wd"><h2>Auto WD (USDT BEP20)</h2>
<p class="desc">Balance akun lewat $0.10, panel langsung otomatis withdraw (dibulatkan ke bawah ke sen), tanpa tombol manual. Wallet tujuan diambil otomatis dari wallet terdaftar di akun pr.social itu sendiri. Dicek tiap balance diperbarui, sesudah tugas, tiap CEK, dan berkala tiap 5 menit.</p>
<label class="checkrow"><input id="s_wd_auto" type="checkbox">Auto WD NYALA</label>
<label style="margin-top:12px">Wallet override (OPSIONAL, kosong = pakai wallet pr.social tiap akun; isi HAPUS buat menghapus override)
<input id="s_wd_wallet" autocomplete="off" placeholder="kosong = wallet pr.social tiap akun"></label>
<p class="warn" id="wd_wallet_note">Override hanya disimpan di server, yang ditampilkan cuma ujungnya, dan tidak ikut file export. Pastikan jaringan BEP20, salah wallet dana bisa hilang.</p>
<button class="save primary" type="button" onclick="saveSettings()">SIMPAN SETTING</button></div>
</section>
</div>

<div class="controls"><div class="controls-inner">
<div class="action-state" id="actionState">Memuat status…</div>
<button class="jalan" type="button" onclick="control('jalan')">▶ JALANKAN SEMUA</button>
<button class="ulang" type="button" onclick="control('ulang')">↻ JALANKAN ULANG</button>
<button type="button" onclick="control('cek')">CEK</button>
<button class="stop" type="button" onclick="control('stop')">■ STOP SEMUA</button>
</div></div>
<script>
const CSRF="__CSRF__";
const COLORS=["#4f7ddf","#2ea86b","#c94f7c","#7c5cd6","#d98a2b",
"#2b9fd9","#d94f4f","#5c8a2b"];
function color(n){let h=0;for(const c of n)h=(h*31+c.charCodeAt(0))>>>0;
return COLORS[h%COLORS.length]}
function esc(s){return String(s??"").replace(/[&<>"']/g,
c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
let settingsLoaded=false;
let lastData=null,searchQuery="",filterAkun="semua",sortAkun="status";
const expandedAkun=new Set();
function showTab(name,btn){
 document.querySelectorAll(".tabpanel").forEach(el=>
  el.classList.toggle("on",el.id==="tab-"+name));
 document.querySelectorAll("#tabs button").forEach(b=>{
  const on=b.dataset.tab===name;
  b.classList.toggle("on",on);b.setAttribute("aria-selected",on);});
}
function gotoTab(name){showTab(name);
 document.querySelector(".tabs").scrollIntoView({behavior:"smooth",block:"start"});}
function setMethod(m){
 document.querySelectorAll("[data-method]").forEach(b=>
  b.setAttribute("aria-pressed",b.dataset.method===m));
 document.getElementById("method-password").classList.toggle("active",m==="password");
 document.getElementById("sessionid_box").classList.toggle("active",m==="sessionid");
 document.getElementById("import_sesi_box").classList.toggle("active",m==="json");}
function gotoTambah(){showTab("setting");setMethod("password");
 document.getElementById("tambah-akun").scrollIntoView({behavior:"smooth",block:"start"});}
function statFilter(f){showTab("akun");
 const btn=[...document.querySelectorAll("#akun_chips button")]
  .find(b=>(b.getAttribute("onclick")||"").includes("'"+f+"'"));
 akunFilter(f,btn||document.querySelector("#akun_chips button"));
 document.querySelector(".tabs").scrollIntoView({behavior:"smooth",block:"start"});}
function akunSort(v){sortAkun=v;if(lastData)renderAccounts(lastData);}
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
  const sehat=d.accounts.filter(a=>!a.feedback&&!a.suspend);
  if(!sehat.length){box.innerHTML=
   '<div class="empty">Belum ada akun di tab Akun. Buka tab Setting, isi form Tambah Akun.</div>';
   document.getElementById("accountSummary").textContent=
    "0 akun di tab Akun (Feedback/Suspend di tab sendiri).";return;}
  const list=d.accounts.filter(lolosFilter).slice().sort((x,y)=>{
   if(sortAkun==="saldo-desc")return (y.balance||0)-(x.balance||0);
   if(sortAkun==="saldo-asc")return (x.balance||0)-(y.balance||0);
   if(sortAkun==="progres")return y.tugas-x.tugas;
   if(sortAkun==="nama")return x.nama.localeCompare(y.nama);
   return rankAkun(x)-rankAkun(y)||x.nama.localeCompare(y.nama);});
  document.getElementById("accountSummary").textContent=
   "Menampilkan "+list.length+" dari "+sehat.length+
   " akun. Feedback/Suspend di tab sendiri.";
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
   const sisa=Math.max(0,(a.max_hari||0)-a.tugas);
   const note=sesiMati?"Sesi mati — perbaiki sesi":wd?"Siap WD, auto withdraw jalan":
    a.jeda_sisa>0?"Jeda, lanjut dalam "+a.jeda_sisa+" detik":
    active?"Mengerjakan tugas":a.status==="nunggu"?"Nunggu tugas/slot kosong":
    a.status==="penuh"?"Tugas penuh, cari tugas lain":"Status "+a.status;
   return `<article class="card${active?" active":""}${a.enabled?"":" off"}${wd?" wdready":""}${sesiMati?" sesimati":""}${["STOP","ERROR"].includes(a.status)?" stopcard":""}${open?" open":""}" onclick="toggleAkun('${nm}')">
    <div class="row"><div class="avatar">${esc(a.nama[0].toUpperCase())}</div>
     <div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
     <span class="st ${esc(a.status)}">● ${esc(a.status)}</span></div>
     <div class="rowmeta">${esc(note)}</div></div>
     <span class="rowbal">${bal}<small>saldo</small></span><span class="chev">›</span></div>
    <div class="progress-row"><span>Tugas 24 jam <strong>${a.tugas}/${a.max_hari}</strong></span><span>${Math.round(pct)}%</span></div>
    <div class="bar"><i style="width:${pct}%"></i></div>
    <div class="meta-grid">
     <div class="meta"><div class="k">Antrean Q</div><div class="v">${a.q} tugas</div></div>
     <div class="meta"><div class="k">Sisa target</div><div class="v">${sisa} tugas</div></div>
     <div class="meta"><div class="k">Disetujui / Review</div><div class="v">A${a.a>=0?a.a:"-"} / R${a.r>=0?a.r:"-"}</div></div>
    </div>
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
   </article>`}).join("");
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
 document.getElementById("fb_count").textContent=list.length||"";
 document.getElementById("fb_sum_count").textContent=list.length;
 document.getElementById("fb_sum_balance").textContent="$"+
  list.reduce((s,a)=>s+(a.balance||0),0).toFixed(2);
 document.getElementById("fb_sum_next").textContent=
  list.length?fmtWaktu(list[0].feedback_until):"-";
 if(!list.length){box.innerHTML=
  '<div class="empty">Tidak ada akun kena FeedbackRequired. Semua di tab Akun.</div>';
  return;}
 box.innerHTML=list.map(a=>{
  const nm=esc(a.nama);
  const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
  return `<div class="card stopcard">
   <div class="row"><div class="avatar"
    >${esc(a.nama[0].toUpperCase())}
    </div><div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
    <span class="st FEEDBACK">● FEEDBACK</span></div>
    <div class="rowmeta">A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"} • ${a.tugas}/${a.max_hari} • Q${a.q}</div></div>
    <span class="rowbal">${bal}<small>saldo</small></span></div>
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
 document.getElementById("susp_count").textContent=list.length||"";
 document.getElementById("susp_sum_count").textContent=list.length;
 document.getElementById("susp_sum_balance").textContent="$"+
  list.reduce((s,a)=>s+(a.balance||0),0).toFixed(2);
 document.getElementById("susp_sum_next").textContent=
  list.length?fmtWaktu(list[0].suspend_until):"-";
 if(!list.length){box.innerHTML=
  '<div class="empty">Tidak ada akun suspend/checkpoint. Semua di tab Akun.</div>';
  return;}
 box.innerHTML=list.map(a=>{
  const nm=esc(a.nama);
  const bal=a.balance==null?"$-":"$"+a.balance.toFixed(4);
  return `<div class="card suspendcard">
   <div class="row"><div class="avatar"
    >${esc(a.nama[0].toUpperCase())}
    </div><div class="rowmain"><div class="nameline"><span class="name">${nm}</span>
    <span class="st SUSPEND">● SUSPEND</span></div>
    <div class="rowmeta">A${a.a>=0?a.a:"-"} • R${a.r>=0?a.r:"-"} • ${a.tugas}/${a.max_hari} • Q${a.q}</div></div>
    <span class="rowbal">${bal}<small>saldo</small></span></div>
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
  aktif.textContent=d.running?"● Sistem aktif":"Sistem berhenti";
  aktif.className="pill"+(d.running?"":" off");
  document.getElementById("totalbal").textContent=
   "$"+d.total_balance.toFixed(4);
  const nFb=d.accounts.filter(a=>a.feedback).length;
  const nSusp=d.accounts.filter(a=>a.suspend).length;
  const nWd=d.accounts.filter(a=>a.balance!=null&&a.balance>0.10).length;
  document.getElementById("sub").textContent=
   d.accounts.length+" akun • follow + like • auto WD > $0.10"+
   (nFb?" • "+nFb+" Feedback":"")+(nSusp?" • "+nSusp+" Suspend":"");
  const fa=document.getElementById("fb_alert");
  fa.classList.toggle("show",nFb>0);
  if(nFb){document.getElementById("fb_alert_title").textContent=
    nFb+" akun sedang dibatasi (Feedback)";
   document.getElementById("fb_alert_text").textContent=
    "Istirahat sampai cooldown selesai, recheck otomatis 1x. Akun lain tetap jalan.";}
  const sa=document.getElementById("susp_alert");
  sa.classList.toggle("show",nSusp>0);
  if(nSusp){document.getElementById("susp_alert_title").textContent=
    nSusp+" akun suspend / checkpoint";
   document.getElementById("susp_alert_text").textContent=
    "Istirahat total, recheck otomatis tiap 1 jam. Perbaiki manual di Ig Hub kalau tetap kena.";}
  document.getElementById("wd_ready").textContent=nWd+" akun";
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
  document.getElementById("actionState").innerHTML=
   "<strong>"+document.getElementById("st_aktif").textContent+
   " akun aktif</strong> • "+nFb+" Feedback • "+nSusp+" Suspend • "+
   nWd+" siap WD";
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
 return d;
}
function control(action){post("/api/control",{action})}
function akunControl(nama,action){
 post("/api/akun/"+encodeURIComponent(nama)+"/"+action,{});
}
async function saveSettings(){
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
 return post("/api/settings",body);
}
async function tesProxy(){
 const btn=document.getElementById("proxy_test_btn");
 btn.disabled=true;btn.textContent="SIMPAN + TES PROXY... tunggu";
 await saveSettings();
 await post("/api/proxy-test",{});
 btn.disabled=false;btn.textContent="SIMPAN + TES PROXY (cek IP keluar)";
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
 showTab("setting");setMethod("sessionid");
 document.getElementById("sid_user").value=nama;
 document.getElementById("sid_cookie").value="";
 document.getElementById("i_user").value=nama;
 document.getElementById("i_cookie").value="";
 document.getElementById("msg").textContent=
  "Perbaiki sesi "+nama+": tempel sessionid baru dari Ig Hub, "+
  "cookie kosongkan saja biar cookie pr.social lama tetap dipakai, "+
  "lalu tekan LOGIN SESSIONID. (Atau import file session JSON di "+
  "kotak bawahnya.) Akun otomatis coba lagi.";
 document.getElementById("tambah-akun")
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
                            "bisa dipakai: " + ", ".join(
                                eng.proxy_missing(store.settings))
                            + ".")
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
        kurang = eng.proxy_missing(engine.store.settings)
        return ("Proxy belum bisa dipakai: " + ", ".join(kurang)
                + ". Perbaiki di Setting > Proxy, lalu tekan "
                  "SIMPAN + TES PROXY.")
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
