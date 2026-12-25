"""Panel Tugas engine: task cabinet API + per-account worker threads.

Mirrors the Android app Engine.java:
- follow+like task lists merged, highest reward first, rows whose
  action is neither follow nor like (Custom Comment) dropped
- /start SLOTS_TAKEN and TASK_IN_PROGRESS = skip to next task
- rolling caps (default 10/hour, 240/day), 6-minute delay + jitter
- macet retry after 60s, STOP exceptions freeze the account + notify
- 429/connection errors: auto-rotate proxy IP + retry same task
  (max 3 rotations/task; FeedbackRequired freezes the account in
  the separate Feedback tab with cooldown + auto-recheck)
- balance/A/R refresh hourly, /cek forces it
- auto-WD pr.social: balance > $0.10 -> withdraw USDT BEP20 to the
  wallet registered on that pr.social account (GET cabinet/wallet;
  toggle default ON; optional override wallet never exported/logged)
- withdraw log terpisah: data/wd-log.json (maks 500 catatan,
  wallet cuma ujung tersamar)
"""
import datetime
import hashlib
import json
import math
import os
import random
import re
import threading
import time
from urllib.parse import quote

import requests

import ig

BASE = "https://pr.social"
UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36")

DEFAULT_SETTINGS = {
    "paralel": 10,
    "max_jam": 10,
    "max_hari": 240,
    "jeda_menit": 6,
    "laporan_jam": 1,      # hourly summary; 0 = off
    "was_running": False,
    # Residential proxy for IG traffic only (VPS datacenter IP gets
    # 429-throttled by Instagram; pr.social API stays direct).
    # Password lives server-side in the store only: never in
    # /api/status, logs, events, or the export file.
    "proxy_on": False,
    "proxy_host": "",
    "proxy_port": 823,
    "proxy_user": "",
    "proxy_pass": "",
    # Auto-WD pr.social (USDT BEP20). Default ON: the wallet is
    # fetched per account from GET /api/cabinet/wallet (the address
    # registered on that pr.social account), no manual fill needed.
    # wd_wallet is an OPTIONAL override for all accounts; it lives
    # server-side only: never in /api/status (masked ending only),
    # logs, events, or the export file. wd_auto_v2 marks the
    # one-time migration that switched existing installs ON.
    "wd_auto": True,
    "wd_wallet": "",
    "wd_auto_v2": False,
}


# ---------- proxy (pure helpers, unit-tested) ----------
# Same DataImpulse sticky scheme as the Android app (Proxy.java):
# per-account sessid = first 5 bytes of SHA-256(lowercase name) hex,
# ";sessid.<id>;sessttl.60" after a __cr. country suffix, else
# "__sessid.<id>;sessttl.60". Same account -> same exit IP ~60 min.
def _clean_field(s):
    return re.sub(r"\s+", "", str(s or ""))


def _salt(v):
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def sessid_for(nama, salt=0):
    # salt 0 = legacy hash, so existing accounts keep their sticky
    # IP. GANTI IP bumps the per-account salt -> new sessid -> new
    # exit IP for that account only.
    kunci = (nama or "").lower()
    if _salt(salt):
        kunci = f"{kunci}#{_salt(salt)}"
    d = hashlib.sha256(kunci.encode()).digest()
    return d[:5].hex()


def sticky_user(base_user, nama, salt=0):
    u = _clean_field(base_user)
    # Drop any sessid/sessttl the user pasted so we never stack two.
    u = re.sub(r"__sess(id|ttl)\.[^;_]*", "", u)
    u = re.sub(r";sess(id|ttl)\.[^;_]*", "", u)
    sid = sessid_for(nama, salt) if nama else "tes"
    if "__cr." in u:
        return f"{u};sessid.{sid};sessttl.60"
    return f"{u}__sessid.{sid};sessttl.60"


def proxy_missing(settings):
    """Labels of what stops the proxy being used (empty = ready).
    Lets the dashboard say exactly what is missing instead of a
    generic 'belum lengkap' when the form was already filled."""
    kurang = []
    if not settings.get("proxy_on"):
        kurang.append("centang Proxy NYALA belum aktif")
    if not _clean_field(settings.get("proxy_host")):
        kurang.append("host kosong")
    try:
        port = int(settings.get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not (0 < port < 65536):
        kurang.append("port tidak valid")
    if not _clean_field(settings.get("proxy_user")):
        kurang.append("username kosong")
    if not str(settings.get("proxy_pass") or "").strip():
        kurang.append("password belum tersimpan")
    return kurang


def proxy_url(settings, nama=None, salt=0):
    """Sticky proxy URL for one account, or None when off/incomplete.
    nama=None -> sessid 'tes' (exit-IP test, never collides).
    salt = per-account proxy generation (GANTI IP bumps it)."""
    if not settings.get("proxy_on"):
        return None
    host = _clean_field(settings.get("proxy_host"))
    user = _clean_field(settings.get("proxy_user"))
    pw = str(settings.get("proxy_pass") or "").strip()
    try:
        port = int(settings.get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not host or not user or not pw or not (0 < port < 65536):
        return None
    return (f"http://{quote(sticky_user(user, nama, salt), safe=';._-')}"
            f":{quote(pw, safe='')}@{host}:{port}")


def proxy_public(settings):
    """Proxy settings safe to show in dashboard/status: no password,
    only whether one is saved."""
    return {
        "proxy_on": bool(settings.get("proxy_on")),
        "proxy_host": settings.get("proxy_host") or "",
        "proxy_port": settings.get("proxy_port") or 823,
        "proxy_user": settings.get("proxy_user") or "",
        "proxy_pass_set": bool(settings.get("proxy_pass")),
    }


MAX_ROTASI_IP = 3   # auto IP rotations per task before macet

# Errors where the exit IP is the problem, not the account: IG
# throttling (429) or the proxy connection itself dying. Retry the
# same task from a fresh sticky IP. FeedbackRequired / suspended /
# challenge are account-level: never rotate, STOP and rest.
_ROTASI_IP = re.compile(
    r"ClientThrottledError|RateLimitError|Too Many Requests|\b429\b"
    r"|ClientConnectionError|ConnectionError|SSLError|SSL Error"
    r"|transport failed|ConnectTimeout|ReadTimeout|timed out",
    re.IGNORECASE)
_JANGAN_ROTASI = re.compile(
    r"FeedbackRequired|AccountSuspended|ChallengeRequired"
    r"|LoginRequired|PleaseWaitFewMinutes|feedback_required"
    r"|challenge_required|checkpoint|account_disabled"
    r"|ditangguhkan|dinonaktifkan", re.IGNORECASE)


def perlu_ganti_ip(info):
    """True when an IG error should auto-rotate the proxy IP."""
    teks = str(info or "")
    return bool(_ROTASI_IP.search(teks)
                and not _JANGAN_ROTASI.search(teks))


# Checkpoint/suspended accounts (Egi, 24 Des): rest a full hour,
# then ONE automatic recheck attempt; still checkpoint = rest
# another hour. Never hammer (AccountSuspended used to fall into
# macet and retry every 60s).
CHECKPOINT_RECHECK = 3600
CEK_SESI_INTERVAL = 180  # pre-claim IG health check throttle
_CHECKPOINT = re.compile(
    r"AccountSuspended|ChallengeRequired|challenge_required"
    r"|checkpoint|account_disabled|disabled_account"
    r"|suspended_account|user_suspended"
    r"|account.{0,30}suspend|suspend.{0,30}account"
    r"|account.{0,30}disabled|disabled.{0,30}account"
    r"|your account has been"
    r"|akun.{0,30}(ditangguhkan|dinonaktifkan|diblokir|suspend)"
    r"|(ditangguhkan|dinonaktifkan).{0,30}akun",
    re.IGNORECASE)


def is_checkpoint(info):
    return bool(_CHECKPOINT.search(str(info or "")))


# FeedbackRequired (instagrapi best practices, Egi 24 Des): inspect
# feedback_message, do NOT repeat the action, freeze the account
# for a cooldown, disable the offending action type. Accounts move
# to the separate Feedback tab; after cooldown ONE staggered
# recheck attempt, still blocked = freeze again (escalating),
# success = back to Akun automatically.
FEEDBACK_DEFAULT = 24 * 3600     # no time in message: estimate 24h
FEEDBACK_MAX = 7 * 86400
_FEEDBACK = re.compile(r"FeedbackRequired|feedback_required",
                       re.IGNORECASE)
_FEEDBACK_WAIT = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*"
    r"(detik|menit|jam|hari|seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|h|d)\b",
    re.IGNORECASE)
_FEEDBACK_UNIT = {"detik": 1, "second": 1, "seconds": 1, "sec": 1,
                  "secs": 1, "menit": 60, "minute": 60,
                  "minutes": 60, "min": 60, "mins": 60,
                  "jam": 3600, "hour": 3600, "hours": 3600,
                  "hr": 3600, "hrs": 3600, "h": 3600,
                  "hari": 86400, "day": 86400, "days": 86400,
                  "d": 86400}


def is_feedback(info):
    return bool(_FEEDBACK.search(str(info or "")))


def parse_feedback_wait(text):
    """Cooldown seconds named in feedback_message, or None.
    Handles ID/EN: '24 jam', '2 hari', '30 menit', '24 hours',
    'try again in 3 days'. Clamped 1h..7d so a stray number in
    the message cannot freeze for seconds or forever."""
    m = _FEEDBACK_WAIT.search(str(text or ""))
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    detik = n * _FEEDBACK_UNIT[m.group(2).lower()]
    return int(min(FEEDBACK_MAX, max(3600, detik)))


def feedback_cooldown(count, message=""):
    """Freeze length: parsed message time wins; else escalating
    estimate 24h -> 48h -> 72h ... cap 7d."""
    parsed = parse_feedback_wait(message)
    if parsed:
        return parsed, True
    return min(FEEDBACK_MAX,
               FEEDBACK_DEFAULT * max(1, int(count or 1))), False


# ---------- auto-WD (pure helpers, unit-tested) ----------
# Proven live: POST /api/wallet/withdraw {amount, method:
# "usdt_bep20", wallet_address, key:""} with door/token/kd cookies.
# key empty is accepted (idempotency marker, not a secret).
WD_MIN = 0.10
WD_ERROR_COOLDOWN = 3600   # auto-WD retry delay after an error
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def clean_wallet(s):
    return _clean_field(s)


def wallet_valid(s):
    return bool(_WALLET_RE.match(clean_wallet(s)))


def mask_wallet(s):
    """Masked ending only, safe for status/kejadian/UI."""
    w = clean_wallet(s)
    return ("..." + w[-6:]) if len(w) >= 6 else ""


def wd_amount(balance):
    """Withdraw amount: floor to cents. Trigger is balance
    strictly over $0.10 (Egi); exactly $0.10 waits."""
    try:
        bal = float(balance)
    except (TypeError, ValueError):
        return None
    if bal <= WD_MIN:
        return None
    amount = math.floor((bal + 1e-9) * 100) / 100
    return amount if amount >= WD_MIN else None


def wd_public(settings):
    """WD settings safe to show: toggle + masked wallet ending."""
    return {
        "wd_auto": bool(settings.get("wd_auto")),
        "wd_wallet_set": bool(clean_wallet(settings.get("wd_wallet"))),
        "wd_wallet_masked": mask_wallet(settings.get("wd_wallet")),
    }


WD_LOG_MAX = 500          # catatan withdraw log yang disimpan
WD_LOG_DEDUPE = 3600      # skip sama per akun tidak dicatat ulang <1 jam
WD_LOG_STATUS = ("submitted", "repeated", "error", "skipped")


def wd_log_record(account, status, amount=0, withdrawal_id="",
                  wallet="", message="", code="", now=None):
    """One withdraw-log record. Wallet masked ending only, ever."""
    try:
        amount = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        amount = 0
    return {
        "time": int(time.time() if now is None else now),
        "account": str(account or ""),
        "amount": amount,
        "status": status if status in WD_LOG_STATUS else "error",
        "withdrawal_id": withdrawal_id if withdrawal_id is not None else "",
        "wallet_masked": wallet if str(wallet).startswith("...")
        else mask_wallet(wallet),
        "message": str(message or "")[:300],
        "code": str(code or "")[:80],
    }


def wd_log_totals(records, now=None):
    """Submitted totals (repeated excluded: same money, no double
    count). "Today" = server local date."""
    now = time.time() if now is None else now
    hari_ini = datetime.date.fromtimestamp(now)
    total = hari = 0.0
    n = n_hari = 0
    for r in records or []:
        if r.get("status") != "submitted":
            continue
        try:
            amount = float(r.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        total += amount
        n += 1
        if datetime.date.fromtimestamp(r.get("time") or 0) == hari_ini:
            hari += amount
            n_hari += 1
    return {"today": round(hari, 2), "today_count": n_hari,
            "all": round(total, 2), "all_count": n}


def _parse_waktu(v):
    """ISO/space datetime -> epoch, or 0. Naive treated as UTC."""
    if not v:
        return 0
    try:
        dt = datetime.datetime.fromisoformat(
            str(v).replace("Z", "+00:00"))
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


# pr.social submit pacing (Egi, 24 Des): task submits must not
# fire back-to-back -- minimum 5s between submits per account
# (/start claim and /api-check submit both count), plus a 1s
# global gap so 18 parallel accounts cannot burst-submit in the
# same second. Rapid submits trigger the per-account COOLDOWN.
SUBMIT_GAP = 5.0
GLOBAL_SUBMIT_GAP = 1.0

# Only claim tasks with plenty of slots left (Egi, 24 Des):
# list rows carry `left` (tersisa); tasks at/under 500 keep
# coming back SLOTS_TAKEN/penuh, so skip them entirely and
# page deeper (up to 9) looking for left > 500.
MIN_LEFT = 500
MAX_TASK_PAGE = 9


def left_ok(row):
    """True only when row['left'] is a number strictly > 500.
    Missing/invalid left = not claimable."""
    try:
        return float(row.get("left")) > MIN_LEFT
    except (TypeError, ValueError, AttributeError):
        return False


def next_submit_slot(last_akun, last_global, now):
    """Earliest allowed submit time given the account's last
    submit, the global last submit, and now (monotonic secs)."""
    return max(now,
               (last_akun or 0) + SUBMIT_GAP if last_akun else now,
               (last_global or 0) + GLOBAL_SUBMIT_GAP
               if last_global else now)


def parse_cooldown_wait(r, default=360, now=None):
    """Seconds to wait from a /start COOLDOWN response, +5s buffer.

    Live 24 Des: Q0 accounts looped nunggu -> cooldown ~30s ->
    not submitted. The wait field name is unproven, so accept
    every plausible shape (sec/min/ms/epoch/ISO until). Minimum
    35s; caller escalates on repeated cooldowns so a too-short
    parsed wait cannot reset pr.social's timer forever."""
    now = time.time() if now is None else now
    r = r or {}
    for k in ("wait_sec", "cooldown_sec", "retry_after_sec",
              "seconds", "wait", "cooldown", "retry_after"):
        try:
            v = float(r.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 1e12:            # epoch ms
            v = v / 1000 - now
        elif v > 1e9:           # epoch sec
            v = v - now
        elif v > 10000:         # duration ms
            v = v / 1000
        if v > 0:
            return max(35, int(v) + 5)
    for k in ("wait_min", "cooldown_min", "retry_after_min"):
        try:
            v = float(r.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return max(35, int(v * 60) + 5)
    for k in ("wait_until", "cooldown_until", "retry_at",
              "until"):
        ts = _parse_waktu(r.get(k))
        if ts > now:
            return max(35, int(ts - now) + 5)
    return max(35, int(default) + 5)


def cabinet_wallet_info(r, now=None):
    """Parse GET /api/cabinet/wallet (proven live shape).

    Returns {balance, wallet, blocked}: wallet = registered
    usdt_bep20 address (addresses.*.address, fallback last.*),
    blocked = reason string when WD must wait (restricted /
    paused / problem / cooldown / email unverified), else "".
    """
    now = time.time() if now is None else now
    r = r if isinstance(r, dict) else {}
    wd = r.get("withdraw") or {}
    addr = ((wd.get("addresses") or {}).get("usdt_bep20") or {})
    wallet = clean_wallet(addr.get("address")
                          or (wd.get("last") or {}).get("usdt_bep20"))
    try:
        bal = float(r.get("balance"))
    except (TypeError, ValueError):
        bal = None
    blocked = ""
    if r.get("restricted"):
        blocked = "akun dibatasi (restricted)"
    elif wd.get("paused"):
        blocked = "withdraw lagi di-pause pr.social"
    elif wd.get("problem"):
        blocked = f"withdraw bermasalah: {str(wd['problem'])[:80]}"
    elif _parse_waktu(wd.get("cooldown_until")) > now:
        blocked = f"cooldown sampai {wd['cooldown_until']}"
    else:
        email = wd.get("email") or {}
        if email.get("required") and not email.get("verified"):
            blocked = "email belum terverifikasi"
    return {"balance": bal, "wallet": wallet, "blocked": blocked}


# ---------- pure helpers (unit-tested) ----------
def parse_cookie(teks):
    """Cookie-editor JSON array, or Netscape tab-separated fallback."""
    cookies = {}
    if not teks:
        return cookies
    teks = teks.strip()
    try:
        data = json.loads(teks)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("name"):
                    cookies[str(item["name"])] = str(item.get("value", ""))
            if cookies:
                return cookies
    except Exception:
        pass
    for baris in teks.splitlines():
        baris = baris.strip()
        if not baris or baris.startswith("#"):
            continue
        kolom = baris.split("\t")
        if len(kolom) >= 7:
            cookies[kolom[5]] = kolom[6]
    return cookies


def parse_session_json(teks):
    """Validate an instagrapi session JSON (Termux/Android import).

    Same acceptance as Android IgPy.importSesi: root object with
    sessionid in authorization_data or cookies. Returns extracted
    fields + the FULL settings dict, so the exact device/session it
    came from is reused. Raises ValueError with a clear message;
    never echoes session content.
    """
    try:
        root = json.loads((teks or "").strip())
    except Exception:
        raise ValueError("JSON tidak bisa dibaca, cek lagi isinya")
    if not isinstance(root, dict):
        raise ValueError("format session JSON tidak dikenal")
    auth = root.get("authorization_data")
    auth = auth if isinstance(auth, dict) else {}
    cookies = root.get("cookies")
    cookies = cookies if isinstance(cookies, dict) else {}
    sessionid = (auth.get("sessionid") or cookies.get("sessionid")
                 or root.get("sessionid") or "")
    if not sessionid:
        raise ValueError("sessionid tidak ketemu di JSON")
    ds = auth.get("ds_user_id") or cookies.get("ds_user_id") or ""
    username = (root.get("username") or auth.get("username")
                or cookies.get("username") or "")
    device = {}
    if isinstance(root.get("uuids"), dict) and root["uuids"]:
        device["uuids"] = root["uuids"]
    if isinstance(root.get("device_settings"), dict) \
            and root["device_settings"]:
        device["device_settings"] = root["device_settings"]
    return {
        "sessionid": str(sessionid),
        "ds_user_id": str(ds),
        "csrftoken": str(cookies.get("csrftoken") or ""),
        "auth_token": str(auth.get("auth_token") or ""),
        "mid": str(cookies.get("mid") or root.get("mid") or ""),
        "username": str(username).strip().lstrip("@"),
        "settings": root,
        "device": device,
    }


def username_from_filename(filename):
    """Username IG dari nama file sesi: 'FatimaLaylaAria899.json'
    -> 'FatimaLaylaAria899' (case persis, ekstensi .json dibuang)."""
    nama = str(filename or "").strip().replace("\\", "/")
    nama = nama.rsplit("/", 1)[-1].strip()
    if nama.lower().endswith(".json"):
        nama = nama[:-5]
    return nama.strip().lstrip("@")


def merge_tasks(follow_rows, like_rows):
    """Merge follow+like rows, dedupe by id, highest reward first.
    Rows with an action other than follow/like are dropped."""
    out, seen = [], set()
    for rows, act_default in ((follow_rows, "follow"), (like_rows, "like")):
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            rid = row.get("id") or 0
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            act = row.get("action") or ""
            if act and act not in ("follow", "like"):
                continue
            out.append({"row": row, "action": act or act_default})
    out.sort(key=lambda t: -(t["row"].get("reward") or 0))
    return out


_LIKE_FIELDS = ("target", "url", "link", "media_url", "post_url", "href")
_LIKE_URL = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_LIKE_NUMERIC = re.compile(r"^\d{10,}$")
_LIKE_CODE = re.compile(r"^[A-Za-z0-9_-]{5,30}$")


def _like_candidates(row, depth=0):
    out = []
    if not isinstance(row, dict) or depth > 1:
        return out
    for f in _LIKE_FIELDS:
        v = row.get(f)
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
        elif isinstance(v, (int, float)):
            out.append(str(int(v)))
    for v in row.values():
        if isinstance(v, dict):
            out += _like_candidates(v, depth + 1)
    return out


def parse_like_target(row):
    """Post URL / numeric media id / shortcode, or None. A bare
    username is not accepted unless it looks like a shortcode."""
    cands = _like_candidates(row)
    for c in cands:
        if _LIKE_URL.search(c) or _LIKE_NUMERIC.match(c):
            return c
    for c in cands:
        if "://" in c or "/" in c or not _LIKE_CODE.match(c):
            continue
        if any(ch.isdigit() for ch in c) or "-" in c or "_" in c \
                or len(c) >= 8:
            return c
    return None


def parse_balance(html):
    m = re.search(r'id="cab-data">(.*?)</script>', html or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        page = data.get("page") or {}
        if page.get("balance") is not None:
            return float(page["balance"])
        return float(data["frame"]["user"]["balance"])
    except Exception:
        return None


def cap_wait(history, now, max_jam, max_hari):
    """Rolling caps. Returns (state, wait_sec):
    'ok' can work, 'hari' day cap full, 'jam' wait wait_sec."""
    hari = [t for t in history if now - t < 86400]
    if len(hari) >= max_hari:
        return "hari", 0
    jam = [t for t in hari if now - t < 3600]
    if len(jam) < max_jam:
        return "ok", 0
    return "jam", max(1, int(min(jam) + 3600 - now))


def account_state(a):
    if a.get("sesi_mati"):
        return "SESI MATI"
    if not a.get("sessionid"):
        return "BELUM LOGIN"
    if not (a.get("cookie_kd") and a.get("cookie_token")):
        return "BELUM COOKIE"
    return "LENGKAP"


def format_status(accounts, settings, running, now=None):
    now = now or time.time()
    total = sum(a.get("balance") or 0 for a in accounts
                if (a.get("balance") or -1) >= 0)
    lines = ["Panel Tugas " + ("AKTIF" if running else "BERHENTI"),
             f"Total balance ${total:.4f} - follow + like - "
             f"paralel {settings['paralel']} - batas "
             f"{settings['max_jam']}/jam {settings['max_hari']}/hari "
             f"jeda {settings['jeda_menit']} mnt"]
    for a in accounts:
        rt = a.get("_rt") or {}
        tugas = len([t for t in a.get("history", []) if now - t < 86400])
        jeda = ""
        if rt.get("jeda_sampai", 0) > now:
            jeda = f" - {int(rt['jeda_sampai'] - now)}s"
        bal = a.get("balance")
        bal_s = f"${bal:.4f}" if bal is not None and bal >= 0 else "$-"
        lines.append(
            f"{a['nama']} [{rt.get('status', account_state(a))}"
            f"{'' if a.get('enabled', True) else ' - dimatikan'}] "
            f"{tugas}/{settings['max_hari']} Q{len(a.get('queue', []))} "
            f"A{a.get('approved', -1) if a.get('approved', -1) >= 0 else '-'} "
            f"R{a.get('review', -1) if a.get('review', -1) >= 0 else '-'}"
            f"{jeda} {bal_s} -> {rt.get('target', '-')}")
        if rt.get("info") and rt.get("status") in (
                "macet", "STOP", "SESI MATI", "ERROR", "dimatikan",
                "FEEDBACK", "SUSPEND"):
            lines.append(f"  ! {rt['info'][:160]}")
    if not accounts:
        lines.append("(belum ada akun, /tambah buat mulai)")
    return "\n".join(lines)


# ---------- store ----------
class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"settings": dict(DEFAULT_SETTINGS), "accounts": []}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    loaded = json.load(f)
                self.data["settings"].update(loaded.get("settings") or {})
                self.data["accounts"] = loaded.get("accounts") or []
            except Exception:
                pass
        if not self.data["settings"].get("wd_auto_v2"):
            # Wallet now comes from the pr.social API per account,
            # so Auto WD defaults ON even on existing installs.
            self.data["settings"]["wd_auto"] = True
            self.data["settings"]["wd_auto_v2"] = True
        # Withdraw log terpisah di samping accounts.json:
        # data/wd-log.json, append + cap, wallet tersamar saja.
        self.wd_log_path = os.path.join(
            os.path.dirname(os.path.abspath(path)), "wd-log.json")
        self.wd_log = []
        if os.path.exists(self.wd_log_path):
            try:
                with open(self.wd_log_path) as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    self.wd_log = [r for r in loaded
                                   if isinstance(r, dict)][-WD_LOG_MAX:]
            except Exception:
                pass
        for a in self.data["accounts"]:
            a.setdefault("enabled", True)
            a["proxy_salt"] = _salt(a.get("proxy_salt"))
            a["_rt"] = {"status": "antri" if a["enabled"] else "dimatikan",
                        "target": "-", "info": "",
                        "jeda_sampai": 0, "macet_count": 0}

    @property
    def settings(self):
        return self.data["settings"]

    @property
    def accounts(self):
        return self.data["accounts"]

    def find(self, nama):
        for a in self.accounts:
            if a["nama"].lower() == (nama or "").lower():
                return a
        return None

    def save(self):
        with self.lock:
            clean = {"settings": self.settings,
                     "accounts": [{k: v for k, v in a.items()
                                   if not k.startswith("_")}
                                  for a in self.accounts]}
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(clean, f)
            os.replace(tmp, self.path)

    def record_wd(self, account, status, amount=0, withdrawal_id="",
                  wallet="", message="", code="", now=None):
        """Append one WD record to data/wd-log.json (cap 500).
        Identical skipped reason per account within an hour is
        not re-logged, so the 5-minute sweep cannot flood it.
        Returns the record, or None when deduped."""
        rec = wd_log_record(account, status, amount, withdrawal_id,
                            wallet, message, code, now)
        with self.lock:
            if rec["status"] == "skipped":
                for lama in reversed(self.wd_log):
                    if lama.get("account") == rec["account"] \
                            and lama.get("status") == "skipped" \
                            and lama.get("message") == rec["message"] \
                            and rec["time"] - (lama.get("time") or 0) \
                            < WD_LOG_DEDUPE:
                        return None
            self.wd_log.append(rec)
            del self.wd_log[:-WD_LOG_MAX]
            try:
                os.makedirs(os.path.dirname(self.wd_log_path),
                            exist_ok=True)
                tmp = self.wd_log_path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.wd_log, f)
                os.replace(tmp, self.wd_log_path)
            except Exception:
                pass    # log gagal tulis tidak boleh ganggu WD
        return rec

    def wd_log_public(self, limit=50):
        """Latest-first records + totals, safe for dashboard."""
        with self.lock:
            records = list(self.wd_log)
        return {"records": list(reversed(records[-limit:])),
                "totals": wd_log_totals(records),
                "total_records": len(records)}

    def wd_log_export_json(self):
        """Full log download (masked wallets only)."""
        with self.lock:
            records = list(self.wd_log)
        return json.dumps({
            "app": "Panel Tugas", "kind": "wd-log",
            "exportedAt": int(time.time() * 1000),
            "totals": wd_log_totals(records),
            "records": records}, indent=2)

    def export_json(self):
        with self.lock:
            # Proxy password and WD wallet never leave the server,
            # even in backup.
            settings = {k: v for k, v in self.settings.items()
                        if k not in ("proxy_pass", "wd_wallet")}
            return json.dumps({
                "app": "Panel Tugas", "backupVersion": 1,
                "exportedAt": int(time.time() * 1000),
                "settings": settings,
                "accounts": [{k: v for k, v in a.items()
                              if not k.startswith("_")}
                             for a in self.accounts],
            }, indent=2)

    def import_json(self, text):
        root = json.loads(text.strip())
        rows = root.get("accounts") if isinstance(root, dict) else root
        if not isinstance(rows, list):
            raise ValueError("format file tidak dikenal")
        baru = ganti = 0
        with self.lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                a = normalize_account(row)
                if not a["nama"]:
                    continue
                lama = self.find(a["nama"])
                if lama:
                    self.accounts.remove(lama)
                    ganti += 1
                else:
                    baru += 1
                a["_rt"] = {"status": "antri", "target": "-", "info": "",
                            "jeda_sampai": 0, "macet_count": 0}
                self.accounts.append(a)
            if isinstance(root, dict) and isinstance(
                    root.get("settings"), dict):
                for k in DEFAULT_SETTINGS:
                    if k in root["settings"]:
                        # Export strips proxy_pass/wd_wallet; an
                        # empty/missing one on import keeps the
                        # saved value.
                        if k in ("proxy_pass", "wd_wallet") \
                                and not root["settings"][k]:
                            continue
                        self.settings[k] = root["settings"][k]
            self.save()
        return baru, ganti


def normalize_account(row):
    """Accept VPS format and Android-app export format."""
    a = {
        "nama": row.get("nama") or row.get("username") or "",
        "sessionid": row.get("sessionid") or "",
        "ds_user_id": str(row.get("ds_user_id") or row.get("dsUserId") or ""),
        "csrftoken": row.get("csrftoken") or "",
        "auth_token": row.get("auth_token") or row.get("authToken") or "",
        "mid": row.get("mid") or "",
        "settings": row.get("settings") or {},
        "device": row.get("device") or {},
        "cookie_door": row.get("cookie_door") or row.get("cookieDoor") or "",
        "cookie_token": row.get("cookie_token") or row.get("cookieToken") or "",
        "cookie_kd": row.get("cookie_kd") or row.get("cookieKd") or "",
        "pr_username": row.get("pr_username") or row.get("prUsername") or "",
        "account_id": row.get("account_id") or row.get("accountId") or 0,
        "queue": row.get("queue") or [],
        "queue_ts": row.get("queue_ts") or {},
        "claimed": row.get("claimed") or [],
        "history": [t / 1000 if t > 10_000_000_000 else t
                    for t in (row.get("history") or [])],
        "balance": row.get("balance", -1),
        "balance_time": row.get("balance_time") or 0,
        "approved": row.get("approved", -1),
        "review": row.get("review", -1),
        "sesi_mati": bool(row.get("sesi_mati") or row.get("sesiMati")),
        # Per-account on/off. Missing (old data/Android export) = on.
        "enabled": row.get("enabled", True) is not False,
        # Proxy IP generation (GANTI IP). Missing/old export = 0,
        # which keeps the legacy sticky IP. Export/import keep it.
        "proxy_salt": _salt(row.get("proxy_salt")
                             or row.get("proxySalt")),
        # Last WD submit (double-submit/cooldown guard). Persisted
        # + exported; holds no wallet address.
        "wd_last_time": row.get("wd_last_time") or 0,
        "wd_last_id": row.get("wd_last_id") or "",
        "wd_last_amount": row.get("wd_last_amount") or 0,
        "wd_error_time": row.get("wd_error_time") or 0,
        # Rearm guard: after a submit, no new auto-WD until the
        # balance is seen back at/below $0.10 (it drops after WD),
        # so a rebuilt balance withdraws immediately, no 6h wait.
        "wd_armed": row.get("wd_armed", True) is not False,
        # Checkpoint rest: hourly auto-recheck schedule.
        "checkpoint_info": row.get("checkpoint_info") or "",
        "checkpoint_since": row.get("checkpoint_since") or 0,
        "checkpoint_recheck_at":
            row.get("checkpoint_recheck_at") or 0,
        # FeedbackRequired freeze (separate Feedback tab):
        # since/until epoch, offending action, repeat count.
        "feedback_info": row.get("feedback_info") or "",
        "feedback_message": row.get("feedback_message") or "",
        "feedback_action": row.get("feedback_action") or "",
        "feedback_since": row.get("feedback_since") or 0,
        "feedback_until": row.get("feedback_until") or 0,
        "feedback_count": int(row.get("feedback_count") or 0),
    }
    if not a["settings"] and row.get("pySettings"):
        try:
            a["settings"] = json.loads(row["pySettings"])
        except Exception:
            pass
    if a["settings"] and not a["sessionid"]:
        auth = a["settings"].get("authorization_data") or {}
        a["sessionid"] = auth.get("sessionid") or ""
        a["ds_user_id"] = str(auth.get("ds_user_id") or a["ds_user_id"])
    if not a["device"]:
        a["device"] = ig.new_device()
    return a


# ---------- engine ----------
class Engine:
    def __init__(self, store, notify):
        self.store = store
        self.notify = notify          # callable(text) -> admin telegram
        self.running = False
        self.stop_flag = threading.Event()
        self.aktif = {}          # nama -> run generation of its worker
        self.threads = {}        # nama -> worker Thread (alive guard)
        self.exec_locks = {}     # nama -> Lock around IG execution
        self.wd_locks = {}       # nama -> Lock around WD submit
        self.stop_akun = {}      # nama -> Event, per-account stop
        self.restart_akun = set()  # nama pending GANTI IP restart
        self.task_inflight = {}  # tid -> nama, anti rebutan antar akun
        self.penuh_cache = {}    # nama -> {tid: expiry} SLOTS_TAKEN
        self.submit_last = {}    # nama -> monotonic last submit slot
        self.submit_global = 0.0  # monotonic last submit, all akun
        self.generation = 0      # bumped on global stop / fresh start
        self.lock = threading.RLock()
        self.sem = threading.Semaphore(store.settings["paralel"])
        self.rnd = random.Random()
        # Periodic auto-WD sweep (in addition to balance refresh /
        # CEK triggers). No-op while wd_auto is off.
        threading.Thread(target=self._wd_loop, daemon=True).start()
        # Hourly checkpoint recheck (1 attempt/account/hour).
        threading.Thread(target=self._checkpoint_loop,
                         daemon=True).start()

    def _tandai_checkpoint(self, a, info):
        """Park a checkpoint/suspended account for 1 hour."""
        a["checkpoint_info"] = str(info or "")[:300]
        a["checkpoint_since"] = time.time()
        a["checkpoint_recheck_at"] = time.time() + CHECKPOINT_RECHECK
        a["_rt"].update(
            status="SUSPEND", target="-",
            info=(str(info or "")[:200]
                  + " | checkpoint: istirahat 1 jam, "
                    "recheck otomatis"),
            jeda_sampai=a["checkpoint_recheck_at"])
        self.store.save()
        self.notify(
            f"[{a['nama']}] suspend/checkpoint, pindah tab Suspend, "
            f"istirahat 1 jam, "
            f"recheck otomatis sesudahnya: "
            f"{str(info or '')[:160]}")

    def _tandai_feedback(self, a, info, action="", message="",
                         now=None):
        """Freeze a FeedbackRequired account (best practices:
        stop repeating the action, cooldown, offending action
        disabled). Moves to Feedback tab until recheck succeeds."""
        now = time.time() if now is None else now
        a["feedback_count"] = int(a.get("feedback_count") or 0) + 1
        pesan = str(message or info or "")[:500]
        tunggu, pasti = feedback_cooldown(a["feedback_count"], pesan)
        a["feedback_info"] = str(info or "")[:300]
        a["feedback_message"] = pesan
        a["feedback_action"] = action or a.get("feedback_action") or ""
        a["feedback_since"] = now
        a["feedback_until"] = now + tunggu
        jam = tunggu / 3600
        label = (f"{jam:g} jam" if pasti
                 else f"perkiraan {jam:g} jam")
        a["_rt"].update(
            status="FEEDBACK", target="-",
            info=(pesan[:200]
                  + f" | feedback: istirahat {label}, "
                    "recheck otomatis sesudahnya"),
            jeda_sampai=a["feedback_until"])
        self.store.save()
        self.notify(
            f"[{a['nama']}] FeedbackRequired"
            f"{' (' + a['feedback_action'] + ')' if a['feedback_action'] else ''}"
            f", pindah tab Feedback, istirahat {label}, "
            f"recheck otomatis sesudahnya: {pesan[:160]}")

    def _bersihkan_feedback(self, a):
        a["feedback_info"] = ""
        a["feedback_message"] = ""
        a["feedback_action"] = ""
        a["feedback_since"] = 0
        a["feedback_until"] = 0
        a["feedback_count"] = 0

    def _recheck_feedback_once(self, now=None):
        """Start at most one due feedback account (stagger).
        The worker's first task is the recheck attempt: success
        clears feedback (back to Akun), FeedbackRequired again
        freezes escalating. feedback_until is kept (in the past)
        until success/freeze so the account stays in Feedback
        tab while the attempt runs."""
        now = time.time() if now is None else now
        if not self.running:
            return []
        for a in list(self.store.accounts):
            if not a.get("enabled", True):
                continue
            if a["nama"] in self.aktif:
                continue
            if account_state(a) != "LENGKAP":
                continue
            due = a.get("feedback_until") or 0
            if not due or due > now:
                continue
            if a["_rt"].get("status") not in ("FEEDBACK", "STOP"):
                continue
            self.notify(
                f"[{a['nama']}] recheck feedback otomatis "
                f"(1x percobaan, aksi {a.get('feedback_action') or '-'} "
                f"tetap dimatikan dulu)")
            self.start_account(a["nama"], _recheck=True)
            return [a["nama"]]
        return []

    def _recheck_checkpoint_once(self, now=None):
        """Start at most one due checkpoint account (stagger, no
        burst). Returns list of names started."""
        now = time.time() if now is None else now
        if not self.running:
            return []
        for a in list(self.store.accounts):
            if not a.get("enabled", True):
                continue
            if a["nama"] in self.aktif:
                continue
            if account_state(a) != "LENGKAP":
                continue
            due = a.get("checkpoint_recheck_at") or 0
            if not due or due > now:
                continue
            if a["_rt"].get("status") not in ("SUSPEND", "STOP",
                                               "macet"):
                continue
            # Keep checkpoint record (due in past) during the
            # attempt so account stays in Suspend tab; success
            # clears it, still-suspended re-parks +1 jam.
            self.notify(
                f"[{a['nama']}] recheck suspend otomatis "
                f"(1x percobaan)")
            self.start_account(a["nama"])
            return [a["nama"]]
        return []

    def _checkpoint_loop(self):
        while True:
            time.sleep(30)
            try:
                # One staggered recheck per scan across both
                # checkpoint and feedback rests: no burst.
                if not self._recheck_checkpoint_once():
                    self._recheck_feedback_once()
            except Exception:
                pass

    def proxy_url_for(self, a):
        """Sticky residential proxy for this account's IG traffic,
        read fresh at each execution so a setting change applies on
        the next task/account start. pr.social stays direct."""
        return proxy_url(self.store.settings, a["nama"],
                         a.get("proxy_salt", 0))

    # pr.social HTTP (always direct, never via proxy)
    def _headers(self, a, html=False, referer=None):
        return {
            "accept": "text/html" if html else "*/*",
            "content-type": "application/json",
            "origin": BASE,
            "referer": BASE + (referer or ("/wallet" if html
                                           else "/tasks")),
            "user-agent": UA,
            "cookie": f"door={a.get('cookie_door') or 'new'}; "
                      f"token={a.get('cookie_token', '')}; "
                      f"kd={a.get('cookie_kd', '')}",
        }

    def _get(self, a, path, referer=None):
        r = requests.get(BASE + path,
                         headers=self._headers(a, referer=referer),
                         timeout=30)
        try:
            return r.json()
        except Exception:
            raise Exception(f"HTTP {r.status_code} bukan JSON: "
                            f"{r.text[:120]!r}")

    def _post(self, a, path, body=None, referer=None):
        r = requests.post(BASE + path,
                          headers=self._headers(a, referer=referer),
                          json=body or {}, timeout=30)
        try:
            return r.json()
        except Exception:
            raise Exception(f"HTTP {r.status_code} bukan JSON: "
                            f"{r.text[:120]!r}")

    def fetch_cabinet_wallet(self, a):
        """Fresh balance + registered wallet + WD blockers."""
        r = self._get(a, "/api/cabinet/wallet", referer="/wallet")
        if not r.get("ok"):
            raise Exception("cabinet/wallet ditolak: "
                            + str(r.get("code") or r.get("error")
                                  or "tidak ok")[:80])
        info = cabinet_wallet_info(r)
        if info["balance"] is not None:
            a["balance"] = info["balance"]
            a["balance_time"] = time.time()
        return info

    def fetch_profile(self, a):
        r = self._get(a, "/api/cabinet/profile")
        accounts = r.get("accounts") or []
        if not accounts:
            raise Exception("profile kosong")
        acc0 = accounts[0]
        a["account_id"] = acc0.get("id") or 0
        uname = acc0.get("username") or acc0.get("name") \
            or r.get("username") or r.get("name") or ""
        stats = r.get("stats") or {}
        if "approved" in stats:
            a["approved"] = stats["approved"]
        if uname:
            a["pr_username"] = uname
        return uname

    def count_review(self, a):
        seen, review, kosong = set(), 0, 0
        r = self._get(a, "/api/cabinet/my-tasks/list?src=manual")
        for _ in range(30):
            rows = r.get("rows") or []
            baru = [x for x in rows if str(x.get("id")) not in seen]
            if not baru:
                break
            n = 0
            for x in baru:
                seen.add(str(x.get("id")))
                if x.get("status") == "pending_review":
                    n += 1
            review += n
            kosong = kosong + 1 if n == 0 else 0
            if not r.get("more") or kosong >= 2:
                break
            cursor = r.get("next") or (rows[-1].get("id") if rows else "")
            nxt = None
            for key in ("cursor", "after", "before", "last", "offset",
                        "next"):
                val = len(seen) if key == "offset" else cursor
                coba = self._get(
                    a, f"/api/cabinet/my-tasks/list?src=manual&{key}={val}")
                if any(str(x.get("id")) not in seen
                       for x in coba.get("rows") or []):
                    nxt = coba
                    break
            if nxt is None:
                break
            r = nxt
        return review

    def ambil_balance(self, a, force=False):
        now = time.time()
        s = self.store.settings
        ttl = 300 if s.get("wd_auto") else 3600
        if a.get("balance", -1) >= 0 and not force \
                and now - a.get("balance_time", 0) < ttl:
            return a["balance"]
        r = requests.get(BASE + "/dashboard",
                         headers=self._headers(a, html=True), timeout=30)
        bal = parse_balance(r.text)
        if bal is None:
            raise Exception("balance tidak ketemu")
        a["balance"] = bal
        a["balance_time"] = now
        self.store.save()
        return bal

    def _prune_queue(self, a):
        """Q = submitted awaiting verification (~60 min). Drop
        entries older than 2h so Q tracks reality instead of
        growing forever until manual CEK."""
        now = time.time()
        ts = a.setdefault("queue_ts", {})
        sisa = []
        for tid in a.get("queue") or []:
            ts.setdefault(str(tid), now)
            if now - ts[str(tid)] < 7200:
                sisa.append(tid)
        a["queue"] = sisa
        a["queue_ts"] = {str(t): ts[str(t)] for t in sisa}

    def show_profile(self, a, force_balance=False):
        self._prune_queue(a)
        for fn in (lambda: self.fetch_profile(a),
                   lambda: a.__setitem__("review", self.count_review(a)),
                   lambda: self.ambil_balance(a, force_balance)):
            try:
                fn()
            except Exception:
                pass
        self.store.save()
        # Fresh balance in hand: auto-WD right away if it qualifies.
        self.maybe_auto_wd(a)

    # ---------- withdraw pr.social ----------
    def _wd_lock(self, nama):
        with self.lock:
            return self.wd_locks.setdefault(nama, threading.Lock())

    def maybe_auto_wd(self, a):
        """Auto-WD trigger after balance refresh / CEK / task.
        Silent skip when off or balance <= $0.10. Wallet itself is
        resolved from the API inside _withdraw."""
        s = self.store.settings
        if not s.get("wd_auto"):
            return None
        if wd_amount(a.get("balance")) is None:
            if not a.get("wd_armed", True):
                a["wd_armed"] = True    # balance dropped: rearm
                self.store.save()
            return None
        return self._withdraw(a)

    def _wd_loop(self):
        """Frequent sweep: prompt submit when an approval pushes
        balance over $0.10, incl. STOP/dimatikan accounts whose
        worker no longer refreshes balance."""
        while True:
            time.sleep(300)
            try:
                s = self.store.settings
                if not s.get("wd_auto"):
                    continue
                for a in list(self.store.accounts):
                    if account_state(a) != "LENGKAP":
                        continue
                    if wd_amount(a.get("balance")):
                        self._withdraw(a)
                    elif time.time() - (a.get("balance_time") or 0) \
                            > 900:
                        try:
                            self.ambil_balance(a, force=True)
                        except Exception:
                            continue
                        self.maybe_auto_wd(a)
            except Exception:
                pass

    def auto_wd_semua(self):
        """Background sweep, e.g. right after Auto WD is switched
        on in Setting. Returns immediately."""
        def run():
            hasil = [self._withdraw(a)
                     for a in list(self.store.accounts)
                     if account_state(a) == "LENGKAP"]
            terkirim = sum(1 for h in hasil if h["status"] == "ok")
            if terkirim:
                self.notify(f"Auto WD: {terkirim} akun terkirim.")
        threading.Thread(target=run, daemon=True).start()
        return "Auto WD dicek buat semua akun."

    def _withdraw(self, a):
        """One auto-WD attempt + catat ke log withdraw terpisah
        (data/wd-log.json). Returns {status, message, amount}.
        status: ok | skip | error. Never logs the full wallet."""
        hasil = self._withdraw_coba(a)
        status = {"ok": "repeated" if hasil.get("repeated")
                  else "submitted",
                  "skip": "skipped"}.get(hasil.get("status"),
                                         "error")
        self.store.record_wd(
            a["nama"], status, hasil.get("amount") or 0,
            hasil.get("withdrawal_id") or "",
            hasil.get("wallet_masked") or "",
            hasil.get("message") or "", hasil.get("code") or "")
        return hasil

    def _withdraw_coba(self, a):
        s = self.store.settings
        override = clean_wallet(s.get("wd_wallet"))
        nama = a["nama"]
        if not s.get("wd_auto"):
            return {"status": "skip", "amount": 0,
                    "message": f"[{nama}] Auto WD mati."}
        if override and not wallet_valid(override):
            return {"status": "skip", "amount": 0, "message":
                    f"[{nama}] WD dilewati: wallet override di "
                    "Setting tidak valid (harus 0x + 40 karakter "
                    "hex); kosongkan buat pakai wallet pr.social."}
        if not (a.get("cookie_kd") and a.get("cookie_token")):
            return {"status": "skip", "amount": 0, "message":
                    f"[{nama}] WD dilewati: cookie belum terpasang."}
        if time.time() - (a.get("wd_error_time") or 0) \
                < WD_ERROR_COOLDOWN:
            return {"status": "skip", "amount": 0, "message":
                    f"[{nama}] WD dilewati: cooldown sesudah "
                    "error terakhir."}
        lock = self._wd_lock(nama)
        if not lock.acquire(blocking=False):
            return {"status": "skip", "amount": 0, "message":
                    f"[{nama}] WD lagi jalan, tidak dobel submit."}
        try:
            try:
                info = self.fetch_cabinet_wallet(a)
            except Exception as e:
                msg = (f"[{nama}] WD gagal cek wallet/balance: "
                       f"{type(e).__name__}: {str(e)[:100]}")
                a["wd_error_time"] = time.time()
                self.store.save()
                self.notify(msg)
                return {"status": "error", "amount": 0,
                        "message": msg,
                        "code": type(e).__name__}
            bal = info["balance"]
            if bal is None:
                bal = a.get("balance") or 0
            if info["blocked"]:
                self.store.save()
                msg = f"[{nama}] WD ditunda: {info['blocked']}."
                self.notify(msg)
                return {"status": "skip", "amount": 0,
                        "message": msg, "code": info["blocked"],
                        "wallet_masked": mask_wallet(
                            override or info["wallet"])}
            wallet = override or info["wallet"]
            if not wallet:
                self.store.save()
                msg = (f"[{nama}] WD dilewati: wallet belum "
                       "terdaftar di pr.social (daftar dulu di "
                       "halaman Dompet akun itu).")
                self.notify(msg)
                return {"status": "skip", "amount": 0,
                        "message": msg}
            if not wallet_valid(wallet):
                self.store.save()
                msg = (f"[{nama}] WD dilewati: wallet terdaftar "
                       "di pr.social tidak valid.")
                self.notify(msg)
                return {"status": "skip", "amount": 0,
                        "message": msg}
            amount = wd_amount(bal)
            if amount is None:
                a["wd_armed"] = True
                self.store.save()
                return {"status": "skip", "amount": 0, "message":
                        f"[{nama}] WD dilewati: balance "
                        f"${bal:.4f} belum lewat $0.10."}
            if not a.get("wd_armed", True):
                # Submitted already and balance never dropped back:
                # do not submit twice for the same money.
                return {"status": "skip", "amount": 0, "message":
                        f"[{nama}] WD dilewati: sudah submit, "
                        "nunggu balance turun dulu."}
            try:
                r = self._post(a, "/api/wallet/withdraw", {
                    "amount": amount, "method": "usdt_bep20",
                    "wallet_address": wallet, "key": "",
                }, referer="/wallet")
            except Exception as e:
                msg = (f"[{nama}] WD gagal kirim: "
                       f"{type(e).__name__}: {str(e)[:120]}")
                a["wd_error_time"] = time.time()
                self.store.save()
                self.notify(msg)
                return {"status": "error", "amount": amount,
                        "message": msg,
                        "code": type(e).__name__,
                        "wallet_masked": mask_wallet(wallet)}
            if r.get("ok"):
                a["wd_last_time"] = time.time()
                a["wd_last_id"] = r.get("withdrawalId") or ""
                a["wd_last_amount"] = r.get("amount") or amount
                a["wd_error_time"] = 0
                a["wd_armed"] = False
                # Refresh balance; fall back to subtracting locally.
                try:
                    self.fetch_cabinet_wallet(a)
                except Exception:
                    a["balance"] = max(0.0, bal - amount)
                    a["balance_time"] = time.time()
                if wd_amount(a.get("balance")) is None:
                    a["wd_armed"] = True
                self.store.save()
                sudah = bool(r.get("repeated"))
                msg = (f"[{nama}] WD "
                       + ("sudah pernah diajukan" if sudah
                          else "terkirim")
                       + f" ${float(a['wd_last_amount']):.2f} ke "
                         f"{mask_wallet(wallet)}"
                       + (f" (ID {a['wd_last_id']})"
                          if a["wd_last_id"] else "")
                       + (f", hold sampai {r['holdUntil']}"
                          if r.get("holdUntil") else ""))
                self.notify(msg)
                return {"status": "ok", "amount": amount,
                        "message": msg, "repeated": sudah,
                        "withdrawal_id": a["wd_last_id"],
                        "wallet_masked": mask_wallet(wallet)}
            code = r.get("code") or r.get("error") or "ditolak"
            if r.get("balance") is not None:
                try:
                    a["balance"] = float(r["balance"])
                    a["balance_time"] = time.time()
                except (TypeError, ValueError):
                    pass
            a["wd_error_time"] = time.time()
            self.store.save()
            msg = f"[{nama}] WD ditolak: {code}"
            if r.get("balance") is not None:
                msg += f" (balance ${a['balance']:.4f})"
            self.notify(msg)
            return {"status": "error", "amount": amount,
                    "message": msg, "code": str(code),
                    "wallet_masked": mask_wallet(wallet)}
        finally:
            lock.release()

    def pasang_cookie(self, a, teks):
        cookies = parse_cookie(teks)
        kd, token = cookies.get("kd", ""), cookies.get("token", "")
        if not kd or not token:
            return "GAGAL kd/token tidak ketemu di cookie"
        old = (a.get("cookie_door"), a.get("cookie_token"),
               a.get("cookie_kd"))
        a["cookie_door"] = cookies.get("door") or "new"
        a["cookie_token"], a["cookie_kd"] = token, kd
        try:
            uname = self.fetch_profile(a)
            self.show_profile(a, True)
            self.store.save()
            if uname and uname.lower() != a["nama"].lower():
                return (f"OK tersimpan. PERINGATAN username pr.social "
                        f"\"{uname}\" beda dengan IG \"{a['nama']}\"")
            return "OK cookie terpasang" + (f" ({uname})" if uname else "")
        except Exception as e:
            a["cookie_door"], a["cookie_token"], a["cookie_kd"] = old
            return f"GAGAL cookie ditolak: {e}"

    # worker
    def _stop_event(self, nama):
        with self.lock:
            return self.stop_akun.setdefault(nama, threading.Event())

    def _berhenti(self, a, gen):
        """True when this worker must stop: global stop (generation
        moved on), per-account stop, or account switched off."""
        return (gen != self.generation
                or self._stop_event(a["nama"]).is_set()
                or not a.get("enabled", True))

    def _sleep(self, sec, a=None, gen=None):
        """Interruptible sleep. False = stop requested meanwhile."""
        akhir = time.time() + max(0, sec)
        while True:
            sisa = akhir - time.time()
            if sisa <= 0:
                return True
            if a is not None and self._berhenti(a, gen):
                return False
            if a is None and self.stop_flag.wait(min(0.5, sisa)):
                return False
            if a is not None:
                time.sleep(min(0.5, sisa))

    def _pace_submit(self, a, gen=None):
        """Reserve a submit slot >=5s after this account's last
        submit (and >=1s after any account's), then wait for it
        interruptibly. Reservation under lock first, so parallel
        workers queue on distinct slots instead of bursting.
        False = stop requested while waiting."""
        with self.lock:
            slot = next_submit_slot(
                self.submit_last.get(a["nama"]),
                self.submit_global, time.monotonic())
            self.submit_last[a["nama"]] = slot
            self.submit_global = slot
        tunggu = slot - time.monotonic()
        if tunggu <= 0:
            return True
        if gen is None:      # CEK manual: no worker generation
            time.sleep(tunggu)
            return True
        return self._sleep(tunggu, a, gen)

    def _ambil_rows(self, a, action, page=1):
        r = self._get(a, f"/api/cabinet/tasks/list?sort=reward&p={page}"
                         f"&net=instagram&action={action}")
        return ((r.get("list") or {}).get("rows")) or []

    def _tugas_terlarang(self, a):
        """Task ids this account must not claim now: already queued
        here, claimed/queued by another of our accounts, in flight
        in another worker, or recently SLOTS_TAKEN/TASK_IN_PROGRESS
        (penuh cache). Live bug 24 Des: all 18 accounts fetched the
        same top-reward page and raced the same ids; losers looped
        start->penuh forever, follow never executed, Q stuck."""
        now = time.time()
        larang = set(a.get("queue") or [])
        with self.lock:
            larang |= {tid for tid, nama in self.task_inflight.items()
                       if nama != a["nama"]}
            cache = self.penuh_cache.get(a["nama"], {})
            larang |= {tid for tid, exp in cache.items() if exp > now}
        for lain in self.store.accounts:
            if lain["nama"] != a["nama"]:
                larang |= set(lain.get("queue") or [])
                larang |= set(lain.get("claimed") or [])
        return larang

    def _ambil_tugas(self, a):
        """Claimable tasks: left > 500 only (Egi, 24 Des), minus
        forbidden ids. Pages deeper (up to 9) while fewer than 5
        clean tasks found; [] when nothing qualifies anywhere --
        caller rests (nunggu) instead of claiming penuh tasks."""
        # Suspend/feedback resting: never even fetch/claim tasks.
        if (a.get("checkpoint_recheck_at") or 0) > time.time() \
                or (a.get("feedback_until") or 0) > time.time():
            return []
        follow, like, gagal = [], [], None
        # Feedback recheck: offending action stays disabled for
        # the first attempt (best practices); only if no other
        # action task exists does the caller fall back below.
        terlarang_aksi = (a.get("feedback_action")
                          if a.get("feedback_until") else "")
        for page in range(1, MAX_TASK_PAGE + 1):
            baru = 0
            for action, acc in (("follow", follow), ("like", like)):
                if action == terlarang_aksi:
                    continue
                try:
                    rows = self._ambil_rows(a, action, page)
                    baru += len(rows)
                    acc.extend(rows)
                except Exception as e:
                    gagal = gagal or e
            merged = merge_tasks(follow, like)
            larang = self._tugas_terlarang(a)
            bersih = [t for t in merged
                      if t["row"].get("id") not in larang
                      and left_ok(t["row"])]
            if len(bersih) >= 5 or page == MAX_TASK_PAGE \
                    or baru == 0:
                if not bersih and terlarang_aksi:
                    # No non-offending task anywhere and cooldown
                    # already passed: one careful retry of the
                    # offending action is the recheck itself.
                    a["_feedback_fallback"] = True
                    try:
                        return self._ambil_tugas_fallback(a)
                    finally:
                        a.pop("_feedback_fallback", None)
                if not bersih and gagal and not merged:
                    raise gagal
                return bersih
        return []

    def _ambil_tugas_fallback(self, a):
        aksi = a.get("feedback_action")
        a["feedback_action"] = ""
        try:
            return self._ambil_tugas(a)
        finally:
            a["feedback_action"] = aksi

    def _exec_lock(self, nama):
        with self.lock:
            return self.exec_locks.setdefault(nama, threading.Lock())

    def _kerjakan(self, a, tugas, target, gen=None):
        """Returns (hasil, executed). executed=True once the IG
        action itself succeeded, whatever api-check says after:
        the follow already happened, so the caller MUST record
        progress/queue and take the full jeda. (Live bug 23 Des:
        follow OK but check not queued -> only 60s macet, next
        follow, Q/progress stayed 0, 3 follows in a row.)"""
        row, tid = tugas["row"], tugas["row"].get("id")
        executed = False
        # Parked while a task was pending: do NOT claim (/start)
        # or follow. Berhenti total sampai recheck/manual.
        if (a.get("checkpoint_recheck_at") or 0) > time.time():
            a["_rt"]["info"] = (a.get("checkpoint_info")
                                or "AccountSuspended")
            return "suspend", False
        if (a.get("feedback_until") or 0) > time.time():
            a["_rt"]["info"] = (a.get("feedback_message")
                                or "FeedbackRequired")
            return "stop", False
        with self.lock:
            pemilik = self.task_inflight.get(tid)
            if pemilik and pemilik != a["nama"]:
                return "penuh", False   # akun kita lain lagi kerjain
            self.task_inflight[tid] = a["nama"]
        try:
            try:
                soc_id = int(a.get("account_id") or 0)
            except Exception:
                soc_id = 0
            if not soc_id:
                # start without social_account_id claims the task
                # but api-check never queues it (Tugas saya kosong)
                self.fetch_profile(a)
                soc_id = int(a.get("account_id") or 0)
                self.store.save()
            if not self._pace_submit(a, gen):
                a["_rt"]["info"] = "berhenti saat jeda submit 5s"
                return "macet", False
            r = self._post(a, f"/api/tasks/{tid}/start",
                           {"social_account_id": soc_id})
            self.notify(f"[{a['nama']}] start tugas {tid} "
                        f"{tugas['action']} {target}: ok={r.get('ok')} "
                        f"code={r.get('code')} soc_id={soc_id}")
            if not r.get("ok"):
                kode = r.get("code") or ""
                if kode == "COOLDOWN":
                    # pr.social cooldown between task starts (live
                    # 23-24 Des after claiming several tasks fast:
                    # penuh loop -> COOLDOWN ~30s -> retry too
                    # early resets the timer, Q never moves).
                    # Wait parsed seconds + buffer, escalating on
                    # repeats (35/70/140... cap 600); caller keeps
                    # this task pending and retries THE SAME task.
                    rt = a["_rt"]
                    rt["cooldown_count"] = \
                        rt.get("cooldown_count", 0) + 1
                    dasar = parse_cooldown_wait(
                        r, self.store.settings["jeda_menit"] * 60)
                    tunggu = min(600, max(
                        dasar,
                        35 * 2 ** (rt["cooldown_count"] - 1)))
                    rt["cooldown_wait"] = tunggu
                    rt["info"] = ("cooldown pr.social, tunggu "
                                  f"{tunggu}s lalu retry tugas sama")
                    self.notify(
                        f"[{a['nama']}] COOLDOWN tugas {tid}: "
                        f"tunggu {tunggu}s "
                        f"(ke-{rt['cooldown_count']}), "
                        f"retry tugas sama, keys="
                        f"{sorted(r.keys())}")
                    return "cooldown", False
                if kode == "TASK_IN_PROGRESS" \
                        and tid in a.setdefault("claimed", []):
                    pass    # our own earlier claim: execute it now
                elif kode in ("SLOTS_TAKEN", "TASK_IN_PROGRESS"):
                    return "penuh", False
                else:
                    a["_rt"]["info"] = "start: " + (
                        kode or json.dumps(r)[:200])
                    return "macet", False
            a["_rt"]["cooldown_count"] = 0
            if tid not in a.setdefault("claimed", []):
                a["claimed"].append(tid)
                self.store.save()
            with self._exec_lock(a["nama"]):
                fr = ig.do_action(tugas["action"], target, a,
                                  proxy=self.proxy_url_for(a))
            if fr.get("settings"):
                a["settings"] = fr["settings"]
                a["sessionid"] = fr.get("sessionid") or a["sessionid"]
                self.store.save()
            if fr.get("status") != "ok":
                a["_rt"]["info"] = fr.get("info", "")
                a["_rt"]["feedback_message"] = \
                    fr.get("feedback_message", "")
                # 429 / dead proxy connection: IP problem, not
                # account. Caller rotates IP + retries same task.
                # FeedbackRequired/challenge stay STOP/rest.
                gabungan = (str(fr.get("info") or "") + " "
                            + str(fr.get("feedback_message") or ""))
                if fr.get("status") == "suspend" \
                        or is_checkpoint(gabungan):
                    return "suspend", False
                if perlu_ganti_ip(fr.get("info")):
                    return "ganti_ip", False
                return ("stop" if fr.get("status") == "stop"
                        else "macet"), False
            executed = True
            if not self._sleep((r.get("submit_after_sec") or 5) + 2, a, gen):
                return "queued", True
            for _ in range(r.get("attempts_max") or 5):
                if not self._pace_submit(a, gen):
                    return "queued", True
                c = self._post(a, f"/api/tasks/{tid}/api-check")
                self.notify(
                    f"[{a['nama']}] api-check {tid}: "
                    f"code={c.get('code')} found={c.get('found')} "
                    f"status={c.get('status')} wait={c.get('wait')} "
                    f"wait_min={c.get('wait_min')}")
                if c.get("found") or c.get("status") in (
                        "approved", "done", "ok"):
                    return "ok", True
                if c.get("code") == "queued" or c.get("wait_min") \
                        or c.get("status") == "pending_review":
                    return "queued", True
                if not self._sleep((c.get("wait") or 3) + 2, a, gen):
                    return "queued", True
            # Check never confirmed, but the follow is real and
            # pr.social verifies later: count it as queued.
            return "queued", True
        except Exception as e:
            a["_rt"]["info"] = f"{type(e).__name__}: {e}"
            if not executed and perlu_ganti_ip(a["_rt"]["info"]):
                return "ganti_ip", False
            return "macet", executed
        finally:
            with self.lock:
                if self.task_inflight.get(tid) == a["nama"]:
                    del self.task_inflight[tid]

    def _rotasi_ip_otomatis(self, a, gen, percobaan):
        """429/koneksi gagal: bump this account's proxy salt (new
        exit IP), log kejadian, wait 30-60s interruptibly, caller
        retries the same claimed task. Proxy off: no salt, just
        wait + retry. False = stop requested during the wait."""
        rt = a["_rt"]
        sebab = ("429" if re.search(r"429|Throttled|RateLimit|"
                                    r"Too Many", rt.get("info", ""),
                                    re.IGNORECASE)
                 else "koneksi gagal")
        if self.proxy_url_for(a):
            a["proxy_salt"] = _salt(a.get("proxy_salt")) + 1
            self.store.save()
            pesan = (f"[{a['nama']}] {sebab}, ganti IP otomatis "
                     f"(generasi {a['proxy_salt']}), retry "
                     f"{percobaan}/{MAX_ROTASI_IP}")
        else:
            pesan = (f"[{a['nama']}] {sebab}, proxy mati, retry "
                     f"tanpa ganti IP {percobaan}/{MAX_ROTASI_IP}")
        self.notify(pesan)
        tunggu = 30 + self.rnd.randint(0, 30)
        rt.update(status="jeda", info=pesan.split("] ", 1)[-1],
                  jeda_sampai=time.time() + tunggu)
        return self._sleep(tunggu, a, gen)

    def _jalan(self, a, gen):
        rt = a["_rt"]
        while not self.sem.acquire(timeout=0.5):
            if self._berhenti(a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          jeda_sampai=0)
                return
        try:
            self._jalan_isi(a, gen)
        finally:
            self.sem.release()

    def _status_berhenti(self, a, gen):
        if a["nama"] in self.restart_akun:
            return "antri"       # GANTI IP restart, bukan dimatikan
        if not a.get("enabled", True) or \
                self._stop_event(a["nama"]).is_set():
            return "dimatikan"
        return "antri"

    def _jalan_isi(self, a, gen):
        rt = a["_rt"]
        fb_due = a.get("feedback_until") or 0
        if fb_due > time.time():
            # Feedback freeze (e.g. after update): stay in the
            # Feedback tab, do not repeat the blocked action
            # until the auto-recheck fires.
            rt.update(status="FEEDBACK", target="-",
                      info=((a.get("feedback_message")
                             or a.get("feedback_info", ""))
                            + " | feedback: istirahat, "
                              "recheck otomatis sesudahnya"),
                      jeda_sampai=fb_due)
            return
        due = a.get("checkpoint_recheck_at") or 0
        if due > time.time():
            # Still resting from checkpoint (e.g. after update):
            # do not attempt until the hourly recheck fires.
            rt.update(status="SUSPEND", target="-",
                      info=(a.get("checkpoint_info", "")
                            + " | suspend: istirahat 1 jam, "
                              "recheck otomatis"),
                      jeda_sampai=due)
            return
        if True:
            jeda = 5 + self.rnd.randint(0, 15)
            rt.update(status="jeda", jeda_sampai=time.time() + jeda)
            if not self._sleep(jeda, a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          jeda_sampai=0)
                return
            rt.update(status="login", jeda_sampai=0)
            sesi = {}
            for percobaan in range(MAX_ROTASI_IP + 1):
                sesi = ig.check_account(a, proxy=self.proxy_url_for(a))
                if sesi.get("settings"):
                    a["settings"] = sesi["settings"]
                if sesi.get("status") != "macet" \
                        or not perlu_ganti_ip(sesi.get("info")) \
                        or percobaan >= MAX_ROTASI_IP:
                    break
                rt["info"] = sesi.get("info", "")
                if not self._rotasi_ip_otomatis(a, gen, percobaan + 1):
                    rt.update(status=self._status_berhenti(a, gen),
                              jeda_sampai=0)
                    return
                rt.update(status="login", jeda_sampai=0)
            if sesi.get("status") == "suspend":
                self._tandai_checkpoint(
                    a, sesi.get("info") or "AccountSuspended")
                return
            if sesi.get("status") == "macet":
                gabungan = (str(sesi.get("info") or "") + " "
                            + str(sesi.get("feedback_message")
                                  or ""))
                if is_feedback(gabungan):
                    self._tandai_feedback(
                        a, sesi.get("info", ""),
                        message=sesi.get("feedback_message", ""))
                    return
                if is_checkpoint(gabungan):
                    self._tandai_checkpoint(a, sesi.get("info", ""))
                    return
                rt.update(status="macet", info=sesi.get("info", ""))
                self.notify(f"[{a['nama']}] cek sesi macet: "
                            f"{sesi.get('info', '')[:160]}")
                return
            if sesi.get("status") != "aktif":
                a["sesi_mati"] = True
                rt.update(status="SESI MATI",
                          info="session IG mati, login ulang /tambah")
                self.store.save()
                self.notify(f"[{a['nama']}] SESI MATI, login ulang "
                            f"pakai /tambah")
                return
            a["sesi_mati"] = False
            if a.get("checkpoint_recheck_at"):
                # Recheck lolos: balik tab Akun sekarang, tidak
                # menunggu tugas pertama sukses.
                a["checkpoint_info"] = ""
                a["checkpoint_since"] = 0
                a["checkpoint_recheck_at"] = 0
                self.notify(f"[{a['nama']}] suspend selesai, "
                            "balik ke tab Akun dan jalan lagi")
            self.store.save()
            self.show_profile(a)
            s = self.store.settings
            pending = None   # claimed task to finish before any new claim
            rotasi = 0       # auto IP rotations for the pending task
            cek_pertama = True
            cek_terakhir = time.time()
            while not self._berhenti(a, gen):
                # Cek kesehatan IG sebelum claim/follow berikutnya
                # (suspend bisa datang di tengah jalan; cek awal
                # saja tidak cukup -- Egi 25 Des). Iterasi pertama
                # sudah dicek di atas.
                if not cek_pertama and \
                        time.time() - cek_terakhir > CEK_SESI_INTERVAL:
                    cek_terakhir = time.time()
                    rt.update(status="login", target="-",
                              jeda_sampai=0)
                    sesi2 = ig.check_account(
                        a, proxy=self.proxy_url_for(a))
                    if sesi2.get("settings"):
                        a["settings"] = sesi2["settings"]
                    gab2 = (str(sesi2.get("info") or "") + " "
                            + str(sesi2.get("feedback_message")
                                  or ""))
                    if sesi2.get("status") == "suspend" \
                            or is_checkpoint(gab2):
                        self._tandai_checkpoint(
                            a, sesi2.get("info")
                            or "AccountSuspended")
                        return
                    if is_feedback(gab2):
                        self._tandai_feedback(
                            a, sesi2.get("info", ""),
                            message=sesi2.get(
                                "feedback_message", ""))
                        return
                    if sesi2.get("status") == "mati":
                        a["sesi_mati"] = True
                        rt.update(
                            status="SESI MATI",
                            info="session IG mati, login ulang")
                        self.store.save()
                        return
                    if sesi2.get("status") != "aktif":
                        # Network/429: jangan claim dulu.
                        rt.update(status="macet",
                                  info=sesi2.get("info", ""),
                                  jeda_sampai=time.time() + 60)
                        if not self._sleep(60, a, gen):
                            break
                        continue
                cek_pertama = False
                state, wait = cap_wait(a["history"], time.time(),
                                       s["max_jam"], s["max_hari"])
                if state == "hari":
                    break
                if state == "jam":
                    rt.update(status="cap jam",
                              jeda_sampai=time.time() + wait)
                    if not self._sleep(min(30, wait), a, gen):
                        break
                    continue
                # Hard minimum gap since the last executed task,
                # from persisted history: even a duplicate worker
                # or a restart cannot follow twice inside one jeda.
                if a["history"]:
                    sisa = (max(a["history"])
                            + max(30, s["jeda_menit"] * 60 - 30)
                            - time.time())
                    if sisa > 0:
                        rt.update(status="jeda",
                                  jeda_sampai=time.time() + sisa)
                        if not self._sleep(min(30, sisa), a, gen):
                            break
                        continue
                try:
                    # Claim ONE, execute ONE: a claimed-but-unfinished
                    # task is retried first; never claim the next
                    # task while one is still pending (live bug:
                    # 3 targets claimed, only the 3rd followed).
                    tasks = [pending] if pending else self._ambil_tugas(a)
                    if not tasks:
                        # Nothing with left > 500 on any page:
                        # rest a minute, don't claim penuh tasks.
                        rt.update(
                            status="nunggu",
                            info="tidak ada tugas tersisa >500, "
                                 "istirahat 60s",
                            jeda_sampai=time.time() + 60)
                        if not self._sleep(60, a, gen):
                            break
                        continue
                except Exception as e:
                    rt.update(status="jeda", info=str(e)[:160],
                              jeda_sampai=time.time() + 60)
                    if not self._sleep(60, a, gen):
                        break
                    continue
                progres = False
                penuh_count = 0
                for tugas in tasks:
                    if self._berhenti(a, gen):
                        break
                    state, _ = cap_wait(a["history"], time.time(),
                                        s["max_jam"], s["max_hari"])
                    if state != "ok":
                        break
                    row = tugas["row"]
                    if tugas["action"] == "like":
                        target = parse_like_target(row)
                        if target is None:
                            rt["info"] = (f"like label={row.get('label')} "
                                          f"target={row.get('target')}")
                            continue
                    else:
                        target = row.get("target") or ""
                        if not target:
                            continue
                    rt.update(status=tugas["action"], target=target,
                              jeda_sampai=0)
                    hasil, executed = self._kerjakan(a, tugas, target, gen)
                    if hasil == "penuh":
                        rt["status"] = "penuh"
                        pending = None
                        rotasi = 0
                        penuh_count += 1
                        with self.lock:
                            self.penuh_cache.setdefault(
                                a["nama"], {})[row.get("id")] = \
                                time.time() + 600
                        # Throttle claim attempts: rapid /start
                        # calls through full tasks trigger the
                        # per-account COOLDOWN (live 24 Des Q0
                        # loop). Pause between claims, and after
                        # 8 full in a row rest a minute instead
                        # of hammering the whole list.
                        if penuh_count >= 8:
                            rt.update(status="nunggu",
                                      info="banyak tugas penuh, "
                                           "istirahat claim 60s",
                                      jeda_sampai=time.time() + 60)
                            progres = True
                            self._sleep(60, a, gen)
                            break
                        if not self._sleep(SUBMIT_GAP, a, gen):
                            break
                        continue
                    if hasil == "cooldown":
                        pending = tugas
                        tunggu = rt.get("cooldown_wait") or \
                            s["jeda_menit"] * 60
                        rt.update(status="cooldown",
                                  jeda_sampai=time.time() + tunggu)
                        progres = True   # no extra nunggu sleep
                        self._sleep(tunggu, a, gen)
                        break
                    if hasil == "ganti_ip" and rotasi < MAX_ROTASI_IP:
                        # 429/koneksi: IP baru otomatis, retry tugas
                        # yang sama (pending), jangan claim baru.
                        rotasi += 1
                        pending = tugas
                        progres = True
                        if not self._rotasi_ip_otomatis(a, gen, rotasi):
                            break
                        break
                    if hasil == "ganti_ip":
                        hasil = "macet"   # rotasi habis: macet biasa
                    if hasil == "suspend" and not executed:
                        self._tandai_checkpoint(a, rt["info"])
                        return
                    gabungan = (str(rt.get("info") or "") + " "
                                + str(rt.get("feedback_message")
                                      or ""))
                    if hasil in ("stop", "macet") and not executed \
                            and is_feedback(gabungan):
                        self._tandai_feedback(
                            a, rt["info"], action=tugas["action"],
                            message=rt.get("feedback_message", ""))
                        return
                    if hasil == "stop" and is_checkpoint(gabungan):
                        self._tandai_checkpoint(a, rt["info"])
                        return
                    if hasil == "stop":
                        rt.update(status="STOP", target="-", jeda_sampai=0)
                        self.store.save()
                        self.notify(f"[{a['nama']}] STOP/suspend: "
                                    f"{rt['info'][:200]}")
                        return
                    if hasil == "macet" and not executed \
                            and is_checkpoint(gabungan):
                        self._tandai_checkpoint(a, rt["info"])
                        return
                    if hasil == "macet" and not executed:
                        # If /start already claimed this task, retry
                        # THIS task next, not a fresh claim.
                        pending = tugas if row.get("id") in \
                            a.get("claimed", []) else None
                        rt.update(status="macet",
                                  jeda_sampai=time.time() + 60)
                        rt["macet_count"] += 1
                        if rt["macet_count"] in (3, 10, 30):
                            self.notify(
                                f"[{a['nama']}] macet {rt['macet_count']}x: "
                                f"{rt['info'][:160]}")
                        self._sleep(60, a, gen)
                        break
                    # IG action succeeded (hasil ok/queued, or macet
                    # in api-check after execution): record NOW so
                    # progress x/240 and Q move immediately, then
                    # full jeda below before any next task.
                    rt["macet_count"] = 0
                    a["checkpoint_info"] = ""
                    a["checkpoint_since"] = 0
                    a["checkpoint_recheck_at"] = 0
                    if a.get("feedback_until"):
                        self._bersihkan_feedback(a)
                        self.notify(
                            f"[{a['nama']}] feedback selesai, "
                            "balik ke tab Akun dan jalan lagi")
                    pending = None
                    rotasi = 0
                    if row.get("id") in a.get("claimed", []):
                        a["claimed"].remove(row.get("id"))
                    if row.get("id") not in a["queue"]:
                        a["queue"].append(row.get("id"))
                    a.setdefault("queue_ts", {})[
                        str(row.get("id"))] = time.time()
                    a["history"] = [t for t in a["history"]
                                    if time.time() - t < 86400]
                    a["history"].append(time.time())
                    progres = True
                    rt["status"] = "queued" if hasil == "macet" else hasil
                    self.store.save()
                    self.show_profile(a)
                    if not self._berhenti(a, gen):
                        d = max(30, s["jeda_menit"] * 60
                                + self.rnd.randint(-30, 30))
                        rt.update(status="jeda",
                                  jeda_sampai=time.time() + d)
                        self._sleep(d, a, gen)
                    break
                if not progres and not self._berhenti(a, gen):
                    rt.update(status="nunggu",
                              jeda_sampai=time.time() + 60)
                    self._sleep(60, a, gen)
            self.store.save()
            if self._berhenti(a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          target="-", jeda_sampai=0)
            else:
                rt.update(status="SELESAI", target="-", jeda_sampai=0)
                self.show_profile(a)

    # control
    def _submit(self, a):
        """Start one worker. Caller holds lock, running=True.
        Never two live workers for one account: a lingering worker
        from a previous run (global stop/start race) blocks submit
        until it actually exits."""
        lama = self.threads.get(a["nama"])
        if lama is not None and lama.is_alive():
            self._stop_event(a["nama"]).clear()
            return False
        self._stop_event(a["nama"]).clear()
        gen = self.generation
        self.aktif[a["nama"]] = gen
        a["_rt"].update(status="antri", jeda_sampai=0)
        t = threading.Thread(target=self._worker, args=(a, gen),
                             daemon=True)
        self.threads[a["nama"]] = t
        t.start()
        return True

    def start(self):
        """Global JALANKAN: only enabled LENGKAP accounts.
        Disabled (dimatikan manual) accounts stay off."""
        with self.lock:
            if not self.running:
                self.generation += 1     # invalidate lingering workers
                self.sem = threading.Semaphore(
                    max(1, self.store.settings["paralel"]))
            siap = [a for a in self.store.accounts
                    if account_state(a) == "LENGKAP"
                    and a.get("enabled", True)
                    and not (a.get("feedback_until") or 0)
                    > time.time()
                    and not (a.get("checkpoint_recheck_at") or 0)
                    > time.time()
                    and self.aktif.get(a["nama"]) != self.generation]
            fb_rest = [a for a in self.store.accounts
                       if a.get("enabled", True)
                       and (a.get("feedback_until") or 0)
                       > time.time()]
            susp_rest = [a for a in self.store.accounts
                         if a.get("enabled", True)
                         and (a.get("checkpoint_recheck_at") or 0)
                         > time.time()]
            mati = [a for a in self.store.accounts
                    if account_state(a) == "LENGKAP"
                    and not a.get("enabled", True)]
            if not self.running and not siap:
                if mati:
                    return ("Semua akun LENGKAP lagi dimatikan manual. "
                            "Tekan JALANKAN AKUN di kartunya buat "
                            "menyalakan lagi.")
                return "Tidak ada akun LENGKAP. /tambah lalu pasang cookie."
            self.stop_flag.clear()
            self.running = True
            self.store.settings["was_running"] = True
            self.store.save()
            for a in siap:
                self._submit(a)
            msg = (f"{len(siap)} akun mulai jalan (paralel "
                   f"{self.store.settings['paralel']})")
            if mati:
                msg += (f". {len(mati)} akun dimatikan manual tetap "
                        "berhenti.")
            if fb_rest:
                msg += (f". {len(fb_rest)} akun di tab Feedback "
                        "istirahat, recheck otomatis sesudah "
                        "cooldown.")
            if susp_rest:
                msg += (f". {len(susp_rest)} akun di tab Suspend "
                        "istirahat, recheck otomatis tiap 1 jam.")
            return msg

    def start_account(self, nama, _recheck=False):
        """Per-account JALANKAN AKUN: switch on + run just this one.
        Also the retry path for STOP/action-block accounts: clears
        the STOP state so it tries again. Other accounts untouched;
        if global is stopped, engine starts with only this account."""
        with self.lock:
            a = self.store.find(nama)
            if a is None:
                return "Akun tidak ada."
            state = account_state(a)
            if state != "LENGKAP":
                return (f"{a['nama']} belum bisa jalan: {state}. "
                        "Login/import sesi + pasang cookie dulu.")
            a["enabled"] = True
            a["checkpoint_info"] = ""
            a["checkpoint_since"] = 0
            a["checkpoint_recheck_at"] = 0
            if not _recheck and a.get("feedback_until"):
                # Manual COBA LAGI overrides the freeze (Egi's
                # call); auto-recheck keeps the record so the
                # account stays in Feedback tab during attempt
                # and success/failure decides where it lands.
                self._bersihkan_feedback(a)
            rt = a["_rt"]
            if rt.get("status") in ("STOP", "ERROR", "macet",
                                    "dimatikan", "SESI MATI",
                                    "FEEDBACK", "SUSPEND"):
                rt.update(status="antri", info="", macet_count=0,
                          jeda_sampai=0)
            self.store.save()
            if self.aktif.get(a["nama"]) == self.generation \
                    and self.running:
                # Worker still alive (maybe just switched off):
                # clearing its stop flag lets it carry on.
                self._stop_event(a["nama"]).clear()
                if rt.get("status") == "dimatikan":
                    rt["status"] = "antri"
                return f"{a['nama']} sudah jalan."
            if not self.running:
                self.generation += 1
                self.sem = threading.Semaphore(
                    max(1, self.store.settings["paralel"]))
                self.stop_flag.clear()
                self.running = True
                self.store.settings["was_running"] = True
                self.store.save()
                self._submit(a)
                return (f"{a['nama']} mulai jalan. Akun lain tidak "
                        "ikut jalan (tekan JALANKAN buat semua yang "
                        "menyala).")
            self._submit(a)
            return f"{a['nama']} mulai jalan, akun lain tetap seperti semula."

    def restart_idle(self):
        """JALANKAN ULANG: restart only accounts that are not
        running well (macet/nunggu/penuh/antri-belum-jalan/
        STOP/ERROR/SELESAI). Running, jeda, cooldown, cap,
        Feedback cooling and Suspend cooling untouched."""
        with self.lock:
            now = time.time()
            target, dilewati = [], 0
            for a in list(self.store.accounts):
                if not a.get("enabled", True) \
                        or account_state(a) != "LENGKAP":
                    continue
                if (a.get("feedback_until") or 0) > now \
                        or (a.get("checkpoint_recheck_at") or 0) > now:
                    dilewati += 1
                    continue
                st = a["_rt"].get("status") or "antri"
                hidup = a["nama"] in self.aktif and \
                    self.threads.get(a["nama"]) is not None and \
                    self.threads[a["nama"]].is_alive()
                if st in ("macet", "nunggu", "penuh"):
                    target.append(a)          # restart worker
                elif st in ("STOP", "ERROR", "SELESAI") and not hidup:
                    target.append(a)
                elif st == "antri" and not hidup:
                    target.append(a)          # belum jalan
            if not target:
                return ("Tidak ada akun macet/nunggu/belum jalan "
                        "buat dijalankan ulang. Yang jalan, jeda, "
                        "Feedback dan Suspend tidak diganggu.")
            if not self.running:
                self.generation += 1
                self.sem = threading.Semaphore(
                    max(1, self.store.settings["paralel"]))
                self.stop_flag.clear()
                self.running = True
                self.store.settings["was_running"] = True
            nama = []
            for a in target:
                a["_rt"].update(status="antri", info="",
                                macet_count=0, jeda_sampai=0)
                t = self.threads.get(a["nama"])
                if t is not None and t.is_alive() \
                        and a["nama"] in self.aktif:
                    self.restart_akun.add(a["nama"])
                    self._stop_event(a["nama"]).set()
                else:
                    self._submit(a)
                nama.append(a["nama"])
            self.store.save()
            msg = (f"Jalankan ulang {len(nama)} akun: "
                   + ", ".join(nama)
                   + ". Yang lagi jalan/jeda tidak diganggu.")
            if dilewati:
                msg += (f" {dilewati} akun Feedback/Suspend "
                        "istirahat dilewati.")
            self.notify(msg)
            return msg

    def stop_account(self, nama):
        """Per-account STOP AKUN: switch off + stop only this one,
        gracefully after its current task. Others keep running.
        Stays off across global JALANKAN until switched back on."""
        with self.lock:
            a = self.store.find(nama)
            if a is None:
                return "Akun tidak ada."
            a["enabled"] = False
            self.restart_akun.discard(a["nama"])
            self._stop_event(a["nama"]).set()
            a["_rt"].update(status="dimatikan", target="-",
                            jeda_sampai=0)
            self.store.save()
            jalan = a["nama"] in self.aktif
            if not self.aktif:
                self.running = False
            return (f"{a['nama']} dimatikan"
                    + (" setelah tugas berjalannya selesai."
                       if jalan else ".")
                    + " Akun lain tetap jalan.")

    def ganti_ip(self, nama):
        """Per-account GANTI IP: bump this account's proxy salt so
        its sticky sessid (and exit IP) changes; other accounts
        keep theirs. Clears macet/info. If the account is enabled
        and the engine is running, its worker is restarted so the
        new IP applies immediately (a live worker stops gracefully
        and _worker resubmits it)."""
        with self.lock:
            a = self.store.find(nama)
            if a is None:
                return "Akun tidak ada."
            if not proxy_url(self.store.settings, a["nama"],
                             a.get("proxy_salt", 0)):
                return ("Proxy lagi mati / belum lengkap, IP tidak "
                        "diganti. Nyalakan Proxy Instagram di Setting "
                        "dulu, lalu tekan GANTI IP lagi.")
            a["proxy_salt"] = _salt(a.get("proxy_salt")) + 1
            rt = a["_rt"]
            rt.update(info="", macet_count=0)
            if rt.get("status") in ("macet", "ERROR"):
                rt.update(status="antri", jeda_sampai=0)
            self.store.save()
            self.notify(f"[{a['nama']}] ganti IP proxy "
                        f"(generasi {a['proxy_salt']}), akun lain "
                        "tidak berubah.")
            if not (self.running and a.get("enabled", True)
                    and account_state(a) == "LENGKAP"):
                return (f"IP proxy {a['nama']} diganti. Berlaku "
                        "mulai akun ini dijalankan; akun lain "
                        "tidak berubah.")
            t = self.threads.get(a["nama"])
            if t is not None and t.is_alive():
                # Stop just this worker; _worker finally resubmits
                # it because it is in restart_akun.
                self.restart_akun.add(a["nama"])
                self._stop_event(a["nama"]).set()
                rt.update(status="antri", target="-", jeda_sampai=0)
                return (f"IP proxy {a['nama']} diganti, akunnya "
                        "di-restart biar IP baru langsung kepakai. "
                        "Akun lain tetap jalan.")
            self._submit(a)
            return (f"IP proxy {a['nama']} diganti dan akunnya "
                    "jalan lagi pakai IP baru. Akun lain tetap "
                    "jalan.")

    def _worker(self, a, gen):
        try:
            self._jalan(a, gen)
        except Exception as e:
            a["_rt"].update(status="ERROR",
                            info=f"{type(e).__name__}: {e}")
            self.notify(f"[{a['nama']}] ERROR {a['_rt']['info'][:160]}")
        finally:
            with self.lock:
                if self.aktif.get(a["nama"]) == gen:
                    del self.aktif[a["nama"]]
                if self.threads.get(a["nama"]) is threading.current_thread():
                    del self.threads[a["nama"]]
                # Lingering worker from an older generation finally
                # exited while a newer run wants this account, or
                # GANTI IP asked for a restart: submit it now
                # instead of leaving it dead.
                restart = a["nama"] in self.restart_akun
                self.restart_akun.discard(a["nama"])
                if self.running and (gen != self.generation
                                     or restart) \
                        and a.get("enabled", True) \
                        and account_state(a) == "LENGKAP" \
                        and a["nama"] not in self.aktif:
                    self._submit(a)
                if not self.aktif and not any(
                        x.get("enabled", True)
                        and ((x.get("checkpoint_recheck_at") or 0)
                             > time.time()
                             or (x.get("feedback_until") or 0)
                             > time.time())
                        for x in self.store.accounts):
                    # Keep engine "running" while checkpoint /
                    # feedback accounts rest, so auto-recheck
                    # can fire.
                    self.running = False

    def stop(self):
        """Global STOP: all accounts stop. Per-account on/off
        choices are kept, so JALANKAN later resumes enabled only."""
        with self.lock:
            self.generation += 1
            self.restart_akun.clear()
            self.stop_flag.set()
            self.running = False
            self.store.settings["was_running"] = False
            self.store.save()
        return ("STOP semua akun. Berhenti setelah tugas berjalan "
                "selesai. Pilihan nyala/mati per akun tetap tersimpan.")

    def cek(self):
        def run():
            for a in list(self.store.accounts):
                if account_state(a) != "LENGKAP":
                    continue
                try:
                    sisa = []
                    for tid in list(a["queue"]):
                        self._pace_submit(a)
                        c = self._post(a, f"/api/tasks/{tid}/api-check")
                        if c.get("code") == "queued" and not c.get("found"):
                            sisa.append(tid)
                    a["queue"] = sisa
                    self.show_profile(a, True)
                except Exception:
                    pass
            self.notify("CEK selesai.\n" + self.status_text())
        threading.Thread(target=run, daemon=True).start()
        return "CEK jalan, hasil dikirim sebentar lagi."

    def status_text(self):
        return format_status(self.store.accounts, self.store.settings,
                             self.running)

    def laporan_text(self):
        now = time.time()
        jalan = [a for a in self.store.accounts
                 if a["_rt"].get("status") in
                 ("jeda", "follow", "like", "kerja", "cap jam", "nunggu",
                  "penuh", "queued", "ok", "login")]
        masalah = [a for a in self.store.accounts
                   if a["_rt"].get("status") in
                   ("STOP", "SESI MATI", "ERROR", "macet",
                    "FEEDBACK", "SUSPEND")]
        tugas = sum(len([t for t in a["history"] if now - t < 86400])
                    for a in self.store.accounts)
        return ("LAPORAN Panel Tugas\n"
                f"Akun jalan: {len(jalan)}/{len(self.store.accounts)} - "
                f"tugas 24 jam: {tugas}\n"
                + self.status_text()
                + ("\nBermasalah: " + ", ".join(
                    f"{a['nama']} ({a['_rt']['status']})" for a in masalah)
                   if masalah else "\nBermasalah: tidak ada"))
