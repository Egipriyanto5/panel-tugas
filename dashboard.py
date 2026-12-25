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
import re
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
SESSION_TTL = 7 * 86400        # absolute session lifetime
SESSION_IDLE_TTL = 12 * 3600   # idle timeout
SESSION_MAX = 5                # oldest session revoked beyond this
TELEGRAM_ON = False
EVENTS = deque(maxlen=50)   # (timestamp, text), newest last
EVENTS_LOCK = threading.Lock()
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
# Login brute-force guard: per-IP + global exponential lockout.
LOGIN_LOCK = threading.Lock()
LOGIN_FAILS = {"ips": {}, "global": [0, 0.0, 0.0]}  # fails, locked_until, last
BODY_LIMITS = {"/login": 4096, "/api/import": 32 * 1024 * 1024,
               "/api/import-sesi": 2 * 1024 * 1024,
               "/api/tambah": 512 * 1024, "/api/sessionid": 512 * 1024,
               "/api/cookie": 512 * 1024}
BODY_LIMIT_DEFAULT = 256 * 1024


def valid_username(u):
    return isinstance(u, str) and bool(USERNAME_RE.match(u)) \
        and not u.startswith(".") and not u.endswith(".") \
        and ".." not in u


def _login_locked(ip, now=None):
    """Seconds left on per-IP/global login lockout (0 = free)."""
    now = now or time.time()
    with LOGIN_LOCK:
        wait = max(0.0, LOGIN_FAILS["global"][1] - now)
        rec = LOGIN_FAILS["ips"].get(ip)
        if rec:
            wait = max(wait, rec[1] - now)
        return int(wait + 0.999) if wait > 0 else 0


def _login_failed(ip, now=None):
    now = now or time.time()
    with LOGIN_LOCK:
        ips = LOGIN_FAILS["ips"]
        if len(ips) > 1000:      # prune stale entries
            for k in [k for k, v in ips.items() if now - v[2] > 3600]:
                ips.pop(k, None)
        rec = ips.setdefault(ip, [0, 0.0, 0.0])
        if now - rec[2] > 3600:
            rec[0] = 0
        rec[0] += 1
        rec[2] = now
        if rec[0] >= 5:
            rec[1] = now + min(30 * 2 ** (rec[0] - 5), 900)
        g = LOGIN_FAILS["global"]
        if now - g[2] > 3600:
            g[0] = 0
        g[0] += 1
        g[2] = now
        if g[0] >= 20:
            g[1] = now + min(60 * 2 ** ((g[0] - 20) // 10), 600)


def _login_success(ip):
    with LOGIN_LOCK:
        LOGIN_FAILS["ips"].pop(ip, None)


def _password_ok(given, password):
    """Constant-time compare as UTF-8 bytes: compare_digest on
    str raises TypeError for non-ASCII, which would crash the
    handler (and lock out a correct non-ASCII password)."""
    if not isinstance(given, str) or not isinstance(password, str):
        return False
    return hmac.compare_digest(given.encode("utf-8"),
                               password.encode("utf-8"))


# Re-auth (export/import/hapus/wallet) brute-force guard, same
# per-IP exponential lockout shape as login.
REAUTH_FAILS = {}


def _reauth_locked(ip, now=None):
    now = now or time.time()
    with LOGIN_LOCK:
        rec = REAUTH_FAILS.get(ip)
        wait = max(0.0, rec[1] - now) if rec else 0.0
        return int(wait + 0.999) if wait > 0 else 0


def _reauth_failed(ip, now=None):
    now = now or time.time()
    with LOGIN_LOCK:
        if len(REAUTH_FAILS) > 1000:
            for k in [k for k, v in REAUTH_FAILS.items()
                      if now - v[2] > 3600]:
                REAUTH_FAILS.pop(k, None)
        rec = REAUTH_FAILS.setdefault(ip, [0, 0.0, 0.0])
        if now - rec[2] > 3600:
            rec[0] = 0
        rec[0] += 1
        rec[2] = now
        if rec[0] >= 5:
            rec[1] = now + min(30 * 2 ** (rec[0] - 5), 900)


def _reauth_success(ip):
    with LOGIN_LOCK:
        REAUTH_FAILS.pop(ip, None)


def _s(body, key, maxlen=100000):
    """String field or '' (type/length validation for JSON body)."""
    v = body.get(key)
    return v[:maxlen] if isinstance(v, str) else ""


def validate_import_text(text):
    """Validate backup import before engine touches it: usernames
    strict (anti stored-XSS), account cap, sensitive settings
    (proxy_pass/wd_wallet) stripped. Returns (clean_text,
    usernames, error)."""
    if not isinstance(text, str) or not text.strip():
        return None, [], "file kosong"
    try:
        root = json.loads(text)
    except Exception:
        return None, [], "file bukan JSON valid"
    rows = root.get("accounts") if isinstance(root, dict) else root
    if not isinstance(rows, list):
        return None, [], "format file tidak dikenal"
    if len(rows) > 500:
        return None, [], "terlalu banyak akun (maks 500)"
    names = []
    for row in rows:
        if not isinstance(row, dict):
            return None, [], "ada baris akun tidak valid"
        nama = row.get("nama") or row.get("username") or ""
        if not valid_username(nama):
            return None, [], f"username tidak valid di file: {nama!r:.40}"
        names.append(nama)
    if isinstance(root, dict) and isinstance(root.get("settings"), dict):
        for k in ("proxy_pass", "wd_wallet"):
            root["settings"].pop(k, None)
        text = json.dumps(root)
    return text, names, ""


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
            "proxy_ip": eng.proxy_ip_cache(a),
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
.ipline{margin-top:8px;font-size:12.5px;color:var(--muted);font-weight:600}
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
<span class="pill" id="aktif">…</span>
<button class="btn small" type="button" data-act="logout">Logout</button></header>

<section class="hero" aria-label="Ringkasan saldo">
<div class="hero-grid"><div>
<p class="eyebrow">TOTAL SALDO</p>
<p class="totalbal" id="totalbal">$0.0000</p>
<p class="sub" id="sub">memuat…</p></div>
<div class="hero-actions">
<button class="btn" type="button" data-act="gotoTab" data-arg="logwd">Lihat penarikan</button>
<button class="btn primary" type="button" data-act="gotoTambah">+ Tambah akun</button>
</div></div>

<div class="alert" id="fb_alert" role="status"><div>
<h2 id="fb_alert_title"></h2><p id="fb_alert_text"></p></div>
<button class="btn small" type="button" data-act="gotoTab" data-arg="feedback">Tinjau Feedback</button></div>
<div class="alert suspendalert" id="susp_alert" role="status"><div>
<h2 id="susp_alert_title"></h2><p id="susp_alert_text"></p></div>
<button class="btn small" type="button" data-act="gotoTab" data-arg="suspend">Tinjau Suspend</button></div>

<div class="stats" aria-label="Statistik akun">
<button class="stat" type="button" data-act="statFilter" data-arg="semua"><span class="k"><span class="dotc" style="background:#34d399"></span>Aktif</span><b><span id="st_aktif">0</span></b><span class="d">Sedang berjalan / antri</span></button>
<button class="stat" type="button" data-act="statFilter" data-arg="jeda"><span class="k"><span class="dotc" style="background:#fbbf24"></span>Jeda</span><b><span id="st_jeda">0</span></b><span class="d">Istirahat antar tugas</span></button>
<button class="stat" type="button" data-act="statFilter" data-arg="stop"><span class="k"><span class="dotc" style="background:#fb7185"></span>STOP</span><b><span id="st_stop">0</span></b><span class="d">Berhenti / sesi mati</span></button>
<button class="stat" type="button" data-act="statFilter" data-arg="macet"><span class="k"><span class="dotc" style="background:#60a5fa"></span>Macet</span><b><span id="st_macet">0</span></b><span class="d">Perlu dijalankan ulang</span></button>
<button class="stat" type="button" data-act="statFilter" data-arg="siapwd"><span class="k"><span class="dotc" style="background:#60a5fa"></span>Siap WD</span><b><span id="st_wd">0</span></b><span class="d">Saldo lewat $0.10</span></button>
</div></section>
<div id="msg" role="status"></div>

<nav class="tabs" aria-label="Bagian panel"><div class="tabs-inner" id="tabs" role="tablist">
<button class="on" type="button" role="tab" aria-selected="true" data-tab="akun" data-act="showTab" data-arg="akun">Akun</button>
<button type="button" role="tab" aria-selected="false" data-tab="feedback" data-act="showTab" data-arg="feedback">Feedback <span class="count" id="fb_count"></span></button>
<button type="button" role="tab" aria-selected="false" data-tab="suspend" data-act="showTab" data-arg="suspend">Suspend <span class="count" id="susp_count"></span></button>
<button type="button" role="tab" aria-selected="false" data-tab="logwd" data-act="showTab" data-arg="logwd">Log WD</button>
<button type="button" role="tab" aria-selected="false" data-tab="riwayat" data-act="showTab" data-arg="riwayat">Riwayat</button>
<button type="button" role="tab" aria-selected="false" data-tab="setting" data-act="showTab" data-arg="setting">Setting</button>
</div></nav>

<section class="tabpanel on" id="tab-akun">
<div class="panel-head"><div><h2>Akun</h2><p id="accountSummary">Memuat akun…</p></div>
<button class="btn primary" type="button" data-act="gotoTambah">+ Tambah akun</button></div>
<div class="toolbar">
<div class="searchbar"><input id="akun_search" type="search" placeholder="Cari akun…" autocomplete="off" aria-label="Cari akun"></div>
<div class="chips" id="akun_chips" aria-label="Filter status akun">
<button class="on" type="button" data-act="akunFilter" data-arg="semua" data-filter="semua">Semua</button>
<button type="button" data-act="akunFilter" data-arg="jeda" data-filter="jeda"><span class="dotc" style="background:#fbbf24"></span>Jeda</button>
<button type="button" data-act="akunFilter" data-arg="stop" data-filter="stop"><span class="dotc" style="background:#fb7185"></span>STOP</button>
<button type="button" data-act="akunFilter" data-arg="macet" data-filter="macet"><span class="dotc" style="background:#60a5fa"></span>Macet</button>
<button type="button" data-act="akunFilter" data-arg="siapwd" data-filter="siapwd"><span class="dotc" style="background:#60a5fa"></span>Siap WD</button>
<button type="button" data-act="akunFilter" data-arg="sesimati" data-filter="sesimati">Sesi Mati</button></div>
<select id="akun_sort" aria-label="Urutkan akun">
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
<button class="on" type="button" data-act="wdFilter" data-arg="semua">Semua</button>
<button type="button" data-act="wdFilter" data-arg="submitted">Terkirim</button>
<button type="button" data-act="wdFilter" data-arg="repeated">Sudah diajukan</button>
<button type="button" data-act="wdFilter" data-arg="error">Error</button>
<button type="button" data-act="wdFilter" data-arg="skipped">Dilewati</button></div>
<div class="listcard" id="wdlog"><div class="ev">Belum ada catatan withdraw.</div></div>
<button class="save" type="button" data-act="exportWdLog">EXPORT LOG WD (download JSON, wallet tersamar)</button>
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
<button type="button" data-method="password" aria-pressed="true" data-act="setMethod" data-arg="password">Password + TOTP</button>
<button type="button" data-method="sessionid" aria-pressed="false" data-act="setMethod" data-arg="sessionid">Sessionid</button>
<button type="button" data-method="json" aria-pressed="false" data-act="setMethod" data-arg="json">Import JSON</button></div>

<div class="method-form active" id="method-password">
<div class="grid">
<label>Username IG (tanpa @)<input id="t_user" autocomplete="off"></label>
<label>Password IG<input id="t_pass" type="password" autocomplete="new-password"></label></div>
<label style="margin-top:12px">Kunci TOTP 2FA (kode rahasia authenticator, bukan 6 digit; kosongkan kalau tanpa 2FA)
<input id="t_totp" type="password" autocomplete="off"></label>
<label style="margin-top:12px">Cookie layanan (JSON cookie-editor, door/token/kd; boleh kosong, pasang belakangan)
<textarea id="t_cookie"></textarea></label>
<p class="warn">Password &amp; kunci TOTP hanya dipakai buat login saat itu juga, tidak disimpan, tidak dicatat. Login bisa 1 menit (nunggu kode TOTP segar). Jangan login beruntun cepat.</p>
<button class="save primary" id="t_btn" type="button" data-act="tambahAkun">LOGIN + TAMBAH AKUN</button></div>

<div class="method-form" id="sessionid_box">
<h2 style="font-size:15px">Tambah / Perbaiki Akun via Sessionid</h2>
<p class="desc" style="margin-bottom:12px">Dari Ig Hub/browser yang sudah login, tanpa password. Buat akun baru dan memperbaiki SESI MATI/checkpoint yang sudah lepas: tempel sessionid baru, cookie pr.social lama tetap dipakai (kolom cookie kosongkan). Sesudah berhasil akun otomatis coba jalan lagi. Jangan jalankan akun sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @)<input id="sid_user" autocomplete="off"></label>
<label style="margin-top:12px">Sessionid / cookie string lengkap (kolom tersembunyi)
<input id="sid_input" type="password" autocomplete="new-password" placeholder="Tempel &lt;&lt;&lt;SESSIONID&gt;&gt;&gt; di sini"></label>
<label style="margin-top:12px">Cookie layanan OPSIONAL (JSON cookie-editor, door/token/kd; KOSONGKAN kalau memperbaiki akun lama, cookie lama tetap dipakai; akun baru tanpa cookie jadi BELUM COOKIE)
<textarea id="sid_cookie"></textarea></label>
<p class="warn">Sessionid itu akses login akun. Kolomnya tersembunyi, isinya tidak disimpan mentah dan tidak dicatat. Jangan dikirim ke siapa pun, jangan login beruntun.</p>
<button class="save primary" id="sid_btn" type="button" data-act="tambahSessionid">LOGIN SESSIONID</button></div>

<div class="method-form" id="import_sesi_box">
<h2 style="font-size:15px">Import Sesi (instagrapi JSON)</h2>
<p class="desc" style="margin-bottom:12px">Buat akun baru dan memperbaiki SESI MATI/IG terblokir: import session IG baru, cookie pr.social lama tetap dipakai (kolom cookie kosongkan). Tanpa login password. Sesudah import akun otomatis coba jalan lagi. Jangan jalankan akun sama di HP dan VPS bersamaan.</p>
<label>Username IG (tanpa @; kosongkan kalau pilih file, otomatis dari nama file)
<input id="i_user" autocomplete="off" placeholder="otomatis dari nama file .json"></label>
<label style="margin-top:12px">Tempel isi file session JSON
<textarea id="i_json" placeholder="tempel session JSON di sini"></textarea></label>
<label style="margin-top:12px">Atau pilih file session .json
<input id="i_file" type="file" accept=".json,application/json"></label>
<label style="margin-top:12px">Cookie layanan (JSON cookie-editor, door/token/kd; KOSONGKAN kalau memperbaiki sesi mati, cookie lama tetap dipakai)
<textarea id="i_cookie"></textarea></label>
<p class="warn">File session JSON itu akses login akun. Jangan dikirim ke siapa pun, jangan di-screenshot isinya.</p>
<button class="save primary" id="i_btn" type="button" data-act="importSesi">IMPORT SESI</button></div>
</div>

<div class="settings" id="backup"><h2>Backup Semua Akun</h2>
<p class="warn">File export isinya akses login SEMUA akun. Jangan dikirim ke siapa pun. Wallet WD tidak ikut export, demi keamanan.</p>
<button class="save" type="button" data-act="exportAkun">EXPORT SEMUA AKUN (download file)</button>
<button class="save primary" type="button" data-act="exportAktif">EXPORT AKUN AKTIF KE PANEL STEEL (tanpa Feedback/Suspend/STOP/macet/sesi mati)</button>
<label style="margin-top:14px">Import file backup (dari aplikasi Panel Tugas / VPS lain)
<input id="imp_file" type="file" accept=".json,application/json"></label>
<button class="save" type="button" data-act="importAkun">IMPORT FILE ITU</button></div>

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
<button class="save" id="proxy_test_btn" type="button" data-act="tesProxy">SIMPAN + TES PROXY (cek IP keluar)</button></div>

<div class="settings" id="auto-wd"><h2>Auto WD (USDT BEP20)</h2>
<p class="desc">Balance akun lewat $0.10, panel langsung otomatis withdraw (dibulatkan ke bawah ke sen), tanpa tombol manual. Wallet tujuan diambil otomatis dari wallet terdaftar di akun pr.social itu sendiri. Dicek tiap balance diperbarui, sesudah tugas, tiap CEK, dan berkala tiap 5 menit.</p>
<label class="checkrow"><input id="s_wd_auto" type="checkbox">Auto WD NYALA</label>
<label style="margin-top:12px">Wallet override (OPSIONAL, kosong = pakai wallet pr.social tiap akun; isi HAPUS buat menghapus override)
<input id="s_wd_wallet" autocomplete="off" placeholder="kosong = wallet pr.social tiap akun"></label>
<p class="warn" id="wd_wallet_note">Override hanya disimpan di server, yang ditampilkan cuma ujungnya, dan tidak ikut file export. Pastikan jaringan BEP20, salah wallet dana bisa hilang.</p>
<button class="save primary" type="button" data-act="saveSettings">SIMPAN SETTING</button></div>
</section>
</div>

<div id="reauth" style="display:none;position:fixed;inset:0;z-index:60;background:rgba(0,0,0,.65);align-items:center;justify-content:center;padding:16px">
<div style="background:var(--panel);border:1px solid var(--line2);border-radius:16px;padding:22px;width:min(92vw,360px)">
<h2 id="reauth_title" style="margin:0 0 6px;font-size:17px">Konfirmasi password</h2>
<p style="margin:0;color:var(--muted);font-size:13.5px">Aksi sensitif: masukkan ulang password dashboard.</p>
<input id="reauth_pw" type="password" autocomplete="current-password" placeholder="Password dashboard" style="margin-top:14px">
<div style="display:flex;gap:10px;margin-top:14px">
<button class="btn" type="button" data-act="reauthCancel" style="flex:1">Batal</button>
<button class="btn primary" type="button" data-act="reauthOk" style="flex:1">Lanjut</button>
</div></div></div>
<div class="controls"><div class="controls-inner">
<div class="action-state" id="actionState">Memuat status…</div>
<button class="jalan" type="button" data-act="control" data-arg="jalan">▶ JALANKAN SEMUA</button>
<button class="ulang" type="button" data-act="control" data-arg="ulang">↻ JALANKAN ULANG</button>
<button type="button" data-act="control" data-arg="cek">CEK</button>
<button class="stop" type="button" data-act="control" data-arg="stop">■ STOP SEMUA</button>
</div></div>
<script nonce="__NONCE__">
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
  .find(b=>b.dataset.filter===f);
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
   return `<article class="card${active?" active":""}${a.enabled?"":" off"}${wd?" wdready":""}${sesiMati?" sesimati":""}${["STOP","ERROR"].includes(a.status)?" stopcard":""}${open?" open":""}" data-act="toggleAkun" data-nama="${nm}">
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
    <div class="ipline">🌐 IP proxy: ${a.proxy_ip?esc(a.proxy_ip):"belum dicek"}</div>
    ${open?`<div class="detail">
    ${sesiMati?'<span class="sesibadge">⚠ SESI MATI</span> ':""}
    ${wd?'<span class="wdbadge">SIAP WD</span>':""}
    <div class="target">${esc(a.status)} → ${esc(a.target)}${jeda}</div>
    ${a.info?`<div class="info" title="${esc(a.info)}">${esc(a.info)}</div>`:""}
    <div class="cardbtns">
     ${sesiMati?`<button class="repair" data-act="perbaikiSesi" data-nama="${nm}">🔧 PERBAIKI SESI</button>`:""}
     ${!a.enabled
      ?`<button class="on" data-act="akunControl" data-nama="${nm}" data-arg="jalan">▶ JALANKAN AKUN</button>`
      :["STOP","ERROR","SELESAI"].includes(a.status)
       ?`<button class="on" data-act="akunControl" data-nama="${nm}" data-arg="jalan">▶ COBA LAGI</button>`
       :`<button class="offbtn" data-act="akunControl" data-nama="${nm}" data-arg="stop">■ STOP AKUN</button>`}
     <button data-act="akunControl" data-nama="${nm}" data-arg="ganti-ip">🌐 GANTI IP</button>
     <button data-act="pasangCookie" data-nama="${nm}">🍪 Cookie</button>
     <button class="del" data-act="hapusAkun" data-nama="${nm}">🗑 Hapus</button>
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
    <button class="on" data-act="akunControl" data-nama="${nm}" data-arg="jalan">▶ COBA LAGI SEKARANG</button>
    <button data-act="pasangCookie" data-nama="${nm}">🍪 Cookie</button>
    <button class="del" data-act="hapusAkun" data-nama="${nm}">🗑 Hapus</button>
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
    <button class="on" data-act="akunControl" data-nama="${nm}" data-arg="jalan">▶ COBA LAGI SEKARANG</button>
    <button data-act="pasangCookie" data-nama="${nm}">🍪 Cookie</button>
    <button class="del" data-act="hapusAkun" data-nama="${nm}">🗑 Hapus</button>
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
    "Istirahat total 48 jam, tanpa auto-recheck. Perbaiki manual di Ig Hub / COBA LAGI sesudahnya.";}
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
async function logout(){
 await fetch("/logout",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({csrf:CSRF})}).catch(()=>{});
 location.reload();}
function akunControl(nama,action){
 post("/api/akun/"+encodeURIComponent(nama)+"/"+action,{});
}
let reauthResolve=null;
function mintaPassword(judul){
 document.getElementById("reauth_title").textContent=judul;
 const box=document.getElementById("reauth"),pw=document.getElementById("reauth_pw");
 pw.value="";box.style.display="flex";setTimeout(()=>pw.focus(),50);
 return new Promise(res=>{reauthResolve=res;});}
function tutupReauth(v){
 document.getElementById("reauth").style.display="none";
 document.getElementById("reauth_pw").value="";
 if(reauthResolve){reauthResolve(v);reauthResolve=null;}}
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
 if(body.wd_wallet){
  const pw=await mintaPassword("Ganti wallet override");
  if(pw==null){document.getElementById("msg").textContent=
   "Ganti wallet dibatalkan.";return{message:""};}
  body.reauth_password=pw;}
 return post("/api/settings",body);
}
async function tesProxy(){
 // Endpoint khusus proxy: hanya field proxy yang disimpan+ dites,
 // setting lain & Auto WD tidak disentuh.
 const btn=document.getElementById("proxy_test_btn");
 btn.disabled=true;btn.textContent="SIMPAN + TES PROXY... tunggu";
 const body={proxy_on:document.getElementById("s_proxy_on").checked,
  proxy_host:document.getElementById("s_proxy_host").value.trim(),
  proxy_port:parseInt(document.getElementById("s_proxy_port").value,10),
  proxy_user:document.getElementById("s_proxy_user").value.trim(),
  proxy_pass:document.getElementById("s_proxy_pass").value};
 document.getElementById("s_proxy_pass").value="";
 await post("/api/proxy-save-test",body);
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
async function hapusAkun(nama){
 if(!confirm("Hapus akun "+nama+" permanen?"))return;
 const pw=await mintaPassword("Hapus akun "+nama);
 if(pw==null)return;
 post("/api/hapus",{username:nama,reauth_password:pw});
}
async function exportAkun(){
 const pw=await mintaPassword("Export semua akun");
 if(pw==null)return;
 const r=await fetch("/api/export",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({csrf:CSRF,reauth_password:pw})});
 if(!r.ok){const d=await r.json().catch(()=>({}));
  document.getElementById("msg").textContent=
  d.message||("Export gagal ("+r.status+")");return}
 const blob=await r.blob();
 const a=document.createElement("a");
 a.href=URL.createObjectURL(blob);a.download="panel-tugas-backup.json";
 a.click();URL.revokeObjectURL(a.href);
 document.getElementById("msg").textContent=
  "Export terdownload. File itu akses login semua akun, simpan aman.";
}
async function exportAktif(){
 const pw=await mintaPassword("Export akun aktif ke Panel Steel");
 if(pw==null)return;
 const r=await fetch("/api/export-aktif",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({csrf:CSRF,reauth_password:pw})});
 if(!r.ok){const d=await r.json().catch(()=>({}));
  document.getElementById("msg").textContent=
  d.message||("Export gagal ("+r.status+")");return}
 const blob=await r.blob();
 const a=document.createElement("a");
 a.href=URL.createObjectURL(blob);
 a.download="panel-steel-akun-aktif.json";
 a.click();URL.revokeObjectURL(a.href);
 document.getElementById("msg").textContent=
  "Export akun aktif terdownload. Import file itu di Panel Steel > Setting. File = akses login, simpan aman.";
}
async function importAkun(){
 const f=document.getElementById("imp_file").files[0];
 if(!f){document.getElementById("msg").textContent=
  "Pilih file backup dulu.";return}
 const pw=await mintaPassword("Import file backup");
 if(pw==null)return;
 post("/api/import",{text:await f.text(),reauth_password:pw});
}
document.addEventListener("click",e=>{
 const el=e.target.closest("[data-act]");
 if(!el)return;
 const act=el.dataset.act,arg=el.dataset.arg,nama=el.dataset.nama;
 if(act==="toggleAkun"&&e.target.closest(".detail"))return;
 const fn={gotoTab:()=>gotoTab(arg),gotoTambah,statFilter:()=>statFilter(arg),
  showTab:()=>showTab(arg,el),akunFilter:()=>akunFilter(arg,el),
  wdFilter:()=>wdFilter(arg,el),setMethod:()=>setMethod(arg),
  control:()=>control(arg),logout,exportWdLog,tambahAkun,tambahSessionid,
  importSesi,exportAkun,exportAktif,importAkun,tesProxy,saveSettings,
  toggleAkun:()=>toggleAkun(nama),perbaikiSesi:()=>perbaikiSesi(nama),
  akunControl:()=>akunControl(nama,arg),
  pasangCookie:()=>pasangCookie(nama),hapusAkun:()=>hapusAkun(nama),
  reauthOk:()=>tutupReauth(document.getElementById("reauth_pw").value),
  reauthCancel:()=>tutupReauth(null)}[act];
 if(fn)fn();});
document.getElementById("akun_search").addEventListener("input",
 e=>akunSearch(e.target.value));
document.getElementById("akun_sort").addEventListener("change",
 e=>akunSort(e.target.value));
document.getElementById("i_file").addEventListener("change",
 e=>sesiFileDipilih(e.target));
document.getElementById("reauth_pw").addEventListener("keydown",e=>{
 if(e.key==="Enter")tutupReauth(e.target.value);
 if(e.key==="Escape")tutupReauth(null);});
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
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if not headers or "Content-Security-Policy" not in headers:
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; frame-ancestors 'none'; "
                    "base-uri 'none'")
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
                        now = time.time()
                        if s and now - s["created"] < SESSION_TTL \
                                and now - s.get("last_seen",
                                                s["created"]) \
                                < SESSION_IDLE_TTL:
                            s["last_seen"] = now
                            return token, s
                        SESSIONS.pop(token, None)
            return None, None

        def _body(self, limit):
            """Read body with size cap. None = error already sent."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                self.close_connection = True
                self._json(400, {"error": "Content-Length tidak valid",
                                 "message": "Request tidak valid."})
                return None
            if n > limit:
                self.close_connection = True
                self._json(413, {"error": "body terlalu besar",
                                 "message": "File/data terlalu besar "
                                            f"(maks {limit // 1024} KB)."})
                return None
            return self.rfile.read(n) if n else b""

        def _is_https(self):
            if os.environ.get("DASHBOARD_COOKIE_SECURE", "") \
                    .strip().lower() in ("1", "true", "yes"):
                return True
            proto = (self.headers.get("X-Forwarded-Proto") or "")
            return proto.split(",")[0].strip().lower() == "https"

        def _cookie(self, token, clear=False):
            c = (f"panel_session={token}; Path=/; HttpOnly; "
                 "SameSite=Lax")
            if clear:
                c += "; Max-Age=0"
            else:
                c += f"; Max-Age={SESSION_TTL}"
            if self._is_https():
                c += "; Secure"
            return c

        def _client_ip(self):
            # X-Forwarded-For only trusted behind own reverse proxy
            # (DASHBOARD_TRUST_PROXY=1), else spoofable.
            if os.environ.get("DASHBOARD_TRUST_PROXY", "") \
                    .strip().lower() in ("1", "true", "yes"):
                xff = self.headers.get("X-Forwarded-For") or ""
                if xff.strip():
                    return xff.split(",")[0].strip()
            return self.client_address[0] if self.client_address else "?"

        def _reauth_ok(self, body):
            ip = self._client_ip()
            self._reauth_wait = _reauth_locked(ip)
            if self._reauth_wait:
                return False
            given = body.get("reauth_password")
            if isinstance(given, str) and given and \
                    _password_ok(given, password):
                _reauth_success(ip)
                return True
            _reauth_failed(ip)
            self._reauth_wait = _reauth_locked(ip)
            return False

        def _reauth_fail(self, what):
            wait = getattr(self, "_reauth_wait", 0)
            record_event(f"Re-auth GAGAL buat {what} dari "
                         f"{self._client_ip()}.")
            if wait:
                self._json(429, {"error": "reauth dikunci",
                                 "message":
                                 "Terlalu banyak password salah. "
                                 f"Coba lagi dalam {wait} detik."},
                           headers={"Retry-After": str(wait)})
                return
            self._json(403, {"error": "reauth gagal", "message":
                             "Password dashboard salah/kosong, "
                             f"{what} dibatalkan."})

        # -- routes --
        def do_GET(self):
            path = urlparse(self.path).path
            token, sess = self._session()
            if path == "/login":
                if sess:
                    self._send(302, "", headers={"Location": "/"})
                else:
                    self._send(200, LOGIN_HTML.replace("__ERR__", ""),
                               headers={"Content-Security-Policy":
                                        "default-src 'none'; "
                                        "style-src 'unsafe-inline'; "
                                        "form-action 'self'; "
                                        "frame-ancestors 'none'; "
                                        "base-uri 'none'"})
            elif path == "/":
                if not sess:
                    self._send(302, "", headers={"Location": "/login"})
                else:
                    nonce = secrets.token_urlsafe(16)
                    self._send(200, DASH_HTML.replace(
                        "__CSRF__", sess["csrf"]).replace(
                        "__NONCE__", nonce),
                        headers={"Content-Security-Policy":
                                 "default-src 'self'; "
                                 f"script-src 'nonce-{nonce}'; "
                                 "style-src 'unsafe-inline'; "
                                 "img-src 'self' data:; "
                                 "connect-src 'self'; "
                                 "form-action 'self'; "
                                 "frame-ancestors 'none'; "
                                 "base-uri 'none'"})
            elif path == "/api/status":
                if not sess:
                    self._json(401, {"error": "login dulu"})
                else:
                    self._json(200, status_dict(engine))
            elif path == "/logout":
                # POST+CSRF only: a GET logout is CSRF-able by
                # any page the owner visits.
                self._json(405, {"error": "logout lewat POST"})
            else:
                self._json(404, {"error": "tidak ada"})

        def do_POST(self):
            path = urlparse(self.path).path
            raw = self._body(BODY_LIMITS.get(path, BODY_LIMIT_DEFAULT))
            if raw is None:
                return
            if path == "/login":
                ip = self._client_ip()
                wait = _login_locked(ip)
                if wait:
                    self._send(429, LOGIN_HTML.replace(
                        "__ERR__",
                        f'<p class="err">Terlalu banyak percobaan. '
                        f'Coba lagi dalam {wait} detik.</p>'),
                        headers={"Retry-After": str(wait),
                                 "Content-Security-Policy":
                                 "default-src 'none'; "
                                 "style-src 'unsafe-inline'; "
                                 "form-action 'self'; "
                                 "frame-ancestors 'none'; "
                                 "base-uri 'none'"})
                    return
                form = parse_qs(raw.decode("utf-8", "ignore"))
                given = (form.get("password") or [""])[0]
                if _password_ok(given, password):
                    _login_success(ip)
                    token = secrets.token_urlsafe(32)
                    with SESSION_LOCK:
                        now = time.time()
                        for old in [k for k, v in SESSIONS.items()
                                    if now - v["created"]
                                    >= SESSION_TTL]:
                            SESSIONS.pop(old, None)
                        while len(SESSIONS) >= SESSION_MAX:
                            oldest = min(
                                SESSIONS,
                                key=lambda k: SESSIONS[k]["created"])
                            SESSIONS.pop(oldest, None)
                        SESSIONS[token] = {
                            "csrf": secrets.token_urlsafe(24),
                            "created": now, "last_seen": now}
                    self._send(302, "", headers={
                        "Location": "/",
                        "Set-Cookie": self._cookie(token)})
                else:
                    _login_failed(ip)
                    record_event(f"Login dashboard GAGAL dari {ip}.")
                    time.sleep(0.5)
                    self._send(401, LOGIN_HTML.replace(
                        "__ERR__",
                        '<p class="err">Password salah.</p>'),
                        headers={"Content-Security-Policy":
                                 "default-src 'none'; "
                                 "style-src 'unsafe-inline'; "
                                 "form-action 'self'; "
                                 "frame-ancestors 'none'; "
                                 "base-uri 'none'"})
                return
            token, sess = self._session()
            if not sess:
                self._json(401, {"error": "login dulu"})
                return
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "body harus JSON object",
                                 "message": "Data tidak valid."})
                return
            if not _password_ok(str(body.get("csrf") or ""),
                                sess["csrf"]):
                self._json(403, {"error": "csrf tidak cocok"})
                return
            if path == "/logout":
                with SESSION_LOCK:
                    SESSIONS.pop(token, None)
                self._json(200, {"message": "Logout."}, headers={
                    "Set-Cookie": self._cookie("", clear=True)})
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
                # Ganti/hapus wallet override = aksi sensitif.
                if isinstance(body.get("wd_wallet"), str) and \
                        body["wd_wallet"].strip() and \
                        not self._reauth_ok(body):
                    self._reauth_fail("ganti wallet")
                    return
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
            elif path == "/api/proxy-save-test":
                # Simpan HANYA field proxy lalu tes. Setting lain
                # dan Auto WD tidak disentuh sama sekali.
                store = engine.store
                if isinstance(body.get("proxy_on"), bool):
                    store.settings["proxy_on"] = body["proxy_on"]
                for k in ("proxy_host", "proxy_user"):
                    if isinstance(body.get(k), str):
                        store.settings[k] = eng._clean_field(body[k][:255])
                v = body.get("proxy_port")
                if isinstance(v, int) and 0 < v < 65536:
                    store.settings["proxy_port"] = v
                if isinstance(body.get("proxy_pass"), str) \
                        and body["proxy_pass"].strip():
                    store.settings["proxy_pass"] = \
                        body["proxy_pass"].strip()[:512]
                store.save()
                msg = "Proxy disimpan. " + tes_proxy(engine)
                record_event(msg)
                self._json(200, {"message": msg})
            elif path == "/api/tambah":
                self._json(200, {"message": tambah_akun(engine, body)})
            elif path == "/api/sessionid":
                self._json(200,
                           {"message": tambah_sessionid(engine, body)})
            elif path == "/api/import-sesi":
                self._json(200, {"message": import_sesi(engine, body)})
            elif path == "/api/cookie":
                a = engine.store.find(_s(body, "username", 30))
                if a is None:
                    self._json(200, {"message": "Akun tidak ada."})
                else:
                    hasil = engine.pasang_cookie(
                        a, _s(body, "cookie", 200000))
                    record_event(hasil)
                    self._json(200, {"message": hasil})
            elif path == "/api/hapus":
                if not self._reauth_ok(body):
                    self._reauth_fail("hapus akun")
                    return
                a = engine.store.find(_s(body, "username", 30))
                if a is None:
                    self._json(200, {"message": "Akun tidak ada."})
                else:
                    # Canonical name + clean timeout/save errors.
                    msg = engine.delete_account(a["nama"])
                    record_event(msg)
                    self._json(200, {"message": msg})
            elif path == "/api/export":
                if not self._reauth_ok(body):
                    self._reauth_fail("export akun")
                    return
                data = engine.store.export_json().encode()
                record_event("Export semua akun dari dashboard.")
                self._send(200, data, "application/json", {
                    "Content-Disposition":
                        'attachment; filename="panel-tugas-backup.json"'})
            elif path == "/api/export-aktif":
                if not self._reauth_ok(body):
                    self._reauth_fail("export akun aktif")
                    return
                data = engine.store.export_aktif_steel_json().encode()
                record_event("Export akun aktif ke Panel Steel.")
                self._send(200, data, "application/json", {
                    "Content-Disposition":
                        'attachment; filename="panel-steel-akun-aktif.json"'})
            elif path == "/api/wd-log/export":
                data = engine.store.wd_log_export_json().encode()
                record_event("Export log withdraw dari dashboard.")
                self._send(200, data, "application/json", {
                    "Content-Disposition":
                        'attachment; filename="panel-tugas-wd-log.json"'})
            elif path == "/api/import":
                if not self._reauth_ok(body):
                    self._reauth_fail("import akun")
                    return
                clean, names, err = validate_import_text(
                    body.get("text"))
                if err:
                    record_event(f"Import ditolak: {err}")
                    self._json(200, {"message":
                                     f"Import GAGAL: {err}."})
                    return
                # Stop worker akun yang akan diganti dulu.
                for nama in names:
                    if engine.store.find(nama) is not None:
                        try:
                            engine.stop_account(nama)
                        except Exception:
                            pass
                try:
                    baru, ganti = engine.store.import_json(clean)
                    msg = (f"Import OK: {baru} akun baru, {ganti} "
                           "akun diganti. Tekan JALANKAN buat mulai.")
                except TimeoutError as e:
                    msg = (f"Import GAGAL: {e}. Akun lama tidak "
                           "berubah, coba lagi sebentar.")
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


def _pasang_cookie(engine, a, cookie, guarded=False):
    try:
        return engine.pasang_cookie(a, cookie, _guarded=guarded)
    except TypeError:
        return engine.pasang_cookie(a, cookie)


def _replace_wrap(engine, body, inner):
    """Akun lama: stop worker + tunggu keluar sebelum sesi/
    cookie diganti (replace_guard), biar worker lama tidak
    menimpa sesi baru. Akun baru jalan langsung."""
    username = _s(body, "username", 64).strip().lstrip("@")
    if not username:
        username = eng.username_from_filename(
            _s(body, "filename", 255))
    if not username and _s(body, "text", 2 * 1024 * 1024).strip():
        # Import sesi tanpa username form/filename: username
        # dari isi session JSON jadi hint guard, biar akun
        # berjalan tidak diganti tanpa worker dihentikan (v3).
        try:
            username = eng.parse_session_json(
                _s(body, "text", 2 * 1024 * 1024)).get(
                    "username") or ""
        except Exception:
            username = ""
    guard = getattr(engine, "replace_guard", None)
    lama = engine.store.find(username) if username else None
    if guard is not None and lama is not None:
        # Canonical stored name, whatever capitalisation the
        # form/filename used, so the live worker really stops.
        username = lama["nama"]
        body["username"] = username
        try:
            with guard(username):
                msg = inner(engine, body, _guarded=True)
            auto = body.pop("_auto_start", None)
            if auto:
                msg += (f" Otomatis coba lagi: "
                        f"{engine.start_account(auto)}")
            return msg
        except TimeoutError as e:
            msg = f"GAGAL {e}"
            record_event(f"[{username}] {msg}")
            return msg
    return inner(engine, body)


def tambah_akun(engine, body):
    return _replace_wrap(engine, body, _tambah_akun_inner)


def tambah_sessionid(engine, body):
    return _replace_wrap(engine, body, _tambah_sessionid_inner)


def import_sesi(engine, body):
    return _replace_wrap(engine, body, _import_sesi_inner)


def _tambah_akun_inner(engine, body, _guarded=False):
    """Same login+pair flow as Telegram /tambah. Password/TOTP are
    used in memory only, never stored or logged."""
    username = _s(body, "username", 64).strip().lstrip("@")
    password = _s(body, "password", 512)
    totp = _s(body, "totp", 128).replace(" ", "")
    cookie = _s(body, "cookie", 200000).strip()
    if not username or not password:
        return "Username dan password wajib diisi."
    if not valid_username(username):
        return "Username IG tidak valid (huruf/angka/titik/_ saja)."
    store = engine.store
    a = store.find(username)
    akun_baru = a is None
    if akun_baru:
        # Belum masuk store: login gagal tidak meninggalkan
        # akun kosong.
        a = eng.normalize_account({"nama": username})
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
    kurang = eng.proxy_blocked(store.settings)
    if kurang:
        return ("Login ditahan (fail-closed): Proxy NYALA tapi "
                + ", ".join(kurang)
                + ". Lengkapi proxy di Setting dulu, panel tidak "
                  "login direct IP VPS.")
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
    if akun_baru:
        store.accounts.append(a)
    a["settings"] = out.get("settings") or a["settings"]
    a["sessionid"] = out.get("sessionid") or a["sessionid"]
    a["ds_user_id"] = out.get("ds_user_id") or a["ds_user_id"]
    a["csrftoken"] = out.get("csrftoken") or a.get("csrftoken", "")
    a["auth_token"] = out.get("auth_token") or a.get("auth_token", "")
    a["mid"] = out.get("mid") or a.get("mid", "")
    a["sesi_mati"] = False
    store.save()
    if cookie:
        hasil = _pasang_cookie(engine, a, cookie, _guarded)
        msg = f"Login OK. {hasil}"
    elif eng.account_state(a) == "LENGKAP":
        msg = f"Login OK, {a['nama']} sudah LENGKAP. Tekan JALANKAN."
    else:
        msg = (f"Login OK, {a['nama']} BELUM COOKIE. Tekan tombol "
               "Pasang/Ganti Cookie di kartunya.")
    record_event(msg)
    return msg


def _tambah_sessionid_inner(engine, body, _guarded=False):
    """Tambah/perbaiki akun via sessionid (Ig Hub/browser), tanpa
    password. Sessionid dipakai sesaat buat verifikasi, tidak
    pernah dicatat/ditampilkan; error sudah di-scrub di ig.py.
    Akun lama: cookie pr.social kosong = cookie lama dipertahankan.
    Akun baru tanpa cookie = BELUM COOKIE. Gagal = tidak ada akun
    kosong tertinggal, sesi lama tidak ditimpa."""
    username = _s(body, "username", 64).strip().lstrip("@")
    raw = _s(body, "sessionid", 200000).strip()
    cookie = _s(body, "cookie", 200000).strip()
    if not username:
        return "Isi username IG dulu."
    if not valid_username(username):
        return "Username IG tidak valid (huruf/angka/titik/_ saja)."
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
    kurang = eng.proxy_blocked(store.settings)
    if kurang:
        return ("Perbaiki sesi ditahan (fail-closed): Proxy "
                "NYALA tapi " + ", ".join(kurang)
                + ". Lengkapi proxy di Setting dulu.")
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
        hasil = _pasang_cookie(engine, a, cookie, _guarded)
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
        if _guarded:
            body["_auto_start"] = a["nama"]
        else:
            hasil_jalan = engine.start_account(a["nama"])
            msg += f" Otomatis coba lagi: {hasil_jalan}"
    record_event(msg)
    return msg


def _import_sesi_inner(engine, body, _guarded=False):
    """Import one instagrapi session JSON, no password login.

    Mirrors Android IgPy.importSesi: full JSON saved as settings so
    the exact device/session is reused. Session content is never
    logged or echoed back.
    """
    username = _s(body, "username", 64).strip().lstrip("@")
    if not username:
        username = eng.username_from_filename(
            _s(body, "filename", 255))
    teks = _s(body, "text", 2 * 1024 * 1024)
    cookie = _s(body, "cookie", 200000).strip()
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
    if not valid_username(username):
        return "Username IG tidak valid (huruf/angka/titik/_ saja)."
    if sesi.get("username") and \
            sesi["username"].lower() != username.lower():
        msg = (f"Import sesi GAGAL: sesi di file milik "
               f"@{sesi['username']}, bukan @{username}. "
               "Sesi lama tidak ditimpa.")
        record_event(f"[{username}] {msg}")
        return msg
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
    # Verifikasi sesi dulu (hook ig.check_account / engine bila
    # ada) sebelum menimpa sesi lama. Sesi terbukti mati = tolak,
    # sesi lama utuh. Macet jaringan = simpan, tandai belum
    # terverifikasi (worker yang menilai berikutnya).
    verify_note = ""
    kurang = eng.proxy_blocked(store.settings)
    if kurang:
        return ("Import sesi ditahan (fail-closed): Proxy NYALA "
                "tapi " + ", ".join(kurang)
                + ". Lengkapi proxy di Setting dulu.")
    checker = getattr(engine, "verify_session", None) or \
        getattr(ig, "check_account", None)
    if checker is not None and sesi.get("sessionid"):
        kandidat = dict(a)
        kandidat.update(settings=sesi["settings"],
                        sessionid=sesi["sessionid"],
                        ds_user_id=sesi["ds_user_id"] or
                        a.get("ds_user_id", ""),
                        csrftoken=sesi["csrftoken"],
                        auth_token=sesi["auth_token"],
                        mid=sesi["mid"])
        try:
            hasil_cek = checker(
                kandidat,
                proxy=eng.proxy_url(store.settings, username,
                                    a.get("proxy_salt", 0)))
            status_cek = (hasil_cek or {}).get("status", "")
            username_cek = str(
                (hasil_cek or {}).get("username") or "")
        except Exception:
            status_cek = "macet"
            username_cek = ""
        if username_cek and \
                username_cek.lower() != username.lower():
            msg = (f"Import sesi GAGAL: sesi terverifikasi milik "
                   f"@{username_cek}, bukan @{username}. "
                   "Sesi lama tidak ditimpa.")
            record_event(f"[{username}] {msg}")
            return msg
        if status_cek != "mati" and not username_cek:
            # Identitas sesi belum terbukti (macet/suspend/tanpa
            # username dari IG): jangan simpan di bawah username
            # form. Sesi lama utuh, coba lagi saat jaringan pulih.
            msg = ("Import sesi GAGAL: username pemilik sesi "
                   "belum terverifikasi dari IG (cek: "
                   f"{status_cek or 'tidak ada hasil'}). Sesi lama "
                   "tidak ditimpa, coba lagi sebentar.")
            record_event(f"[{username}] {msg}")
            return msg
        if status_cek == "mati":
            msg = ("Import sesi GAGAL: sesi di file sudah mati "
                   "(LoginRequired). Sesi lama tidak ditimpa. "
                   "Ambil session JSON baru dari Ig Hub.")
            record_event(f"[{username}] {msg}")
            return msg
        if status_cek == "macet":
            verify_note = (" (belum terverifikasi: jaringan/proxy "
                           "macet saat cek, worker menilai ulang)")
        elif status_cek == "suspend":
            verify_note = " (sinyal suspend/checkpoint terdeteksi)"
    if not akun_lama:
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
        hasil = _pasang_cookie(engine, a, cookie, _guarded)
        msg = f"Sesi {a['nama']} tersimpan{verify_note}. {hasil}"
    elif eng.account_state(a) == "LENGKAP":
        msg = (f"Sesi {a['nama']} tersimpan{verify_note}, cookie "
               "pr.social lama tetap dipakai, status LENGKAP.")
    else:
        msg = (f"Sesi {a['nama']} tersimpan{verify_note}, BELUM "
               "COOKIE. Tekan tombol Pasang/Ganti Cookie di "
               "kartunya.")
    # Perbaikan sesi (akun lama / sesi mati / akun menyala):
    # langsung coba lagi tanpa nunggu tombol COBA LAGI.
    if eng.account_state(a) == "LENGKAP" and \
            (was_sesi_mati or was_enabled or akun_lama):
        if _guarded:
            body["_auto_start"] = a["nama"]
        else:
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
    # Default 0.0.0.0 preserves direct http://IP:port access.
    # Safer: DASHBOARD_BIND=127.0.0.1 + HTTPS reverse proxy /
    # SSH tunnel / Tailscale (see README "Keamanan").
    bind = os.environ.get("DASHBOARD_BIND", "0.0.0.0").strip() \
        or "0.0.0.0"
    server = ThreadingHTTPServer((bind, port),
                                 make_handler(engine, password))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Dashboard web jalan di {bind}:{port} "
          f"(http://IP-VPS:{port})")
    if bind == "0.0.0.0":
        print("PERHATIAN: dashboard HTTP terbuka ke jaringan, "
              "tidak terenkripsi. Pakai HTTPS reverse proxy / "
              "SSH tunnel / Tailscale + DASHBOARD_BIND=127.0.0.1 "
              "kalau bisa (README bagian Keamanan).")
    return server
