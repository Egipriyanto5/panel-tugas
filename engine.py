"""Panel Tugas engine: task cabinet API + per-account worker threads.

Mirrors the Android app Engine.java:
- follow+like task lists merged, highest reward first, rows whose
  action is neither follow nor like (Custom Comment) dropped
- /start SLOTS_TAKEN and TASK_IN_PROGRESS = skip to next task
- rolling caps + attempt budget (semua percobaan tulis IG dihitung)
- macet retry after 60s, STOP exceptions freeze the account + notify
- 429: istirahat panjang TANPA rotasi IP/retry follow; error
  koneksi proxy murni boleh rotasi terbatas. FeedbackRequired freezes
  the separate Feedback tab with cooldown + auto-recheck)
- balance/A/R refresh hourly, /cek forces it
- auto-WD pr.social: balance > $0.10 -> withdraw USDT BEP20 to the
  wallet registered on that pr.social account (GET cabinet/wallet;
  toggle default ON; optional override wallet never exported/logged)
- withdraw log terpisah: data/wd-log.json (maks 500 catatan,
  wallet cuma ujung tersamar)
"""
import contextlib
import copy
import datetime
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import threading
import time
import uuid
from urllib.parse import quote

import requests

import ig

BASE = "https://pr.social"
UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36")

DEFAULT_SETTINGS = {
    "paralel": 3,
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
    "circuit_until": 0,   # fleet circuit breaker (epoch)
    "canary_nama": "",    # legacy v8, tidak dipakai v10
    "canary_until": 0,    # legacy v8, tidak memblokir (v10)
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


def proxy_blocked(settings):
    """Fail-closed: proxy dimaksudkan NYALA tapi konfigurasi/
    password belum lengkap -> TIDAK BOLEH jalan direct IP VPS.
    Return daftar yang kurang ([] = boleh jalan). Proxy yang
    sengaja dimatikan user (proxy_on False) bukan blocked."""
    if not settings.get("proxy_on"):
        return []
    return [x for x in proxy_missing(settings)
            if "centang" not in x]


PROXY_IP_CACHE_TTL = 50 * 60  # sticky sessttl 60 mnt; cache < itu


def valid_ip(v):
    """IP keluar yang aman ditampilkan (v4/v6 saja, bukan teks bebas)."""
    try:
        return str(ipaddress.ip_address(str(v or "").strip()))
    except ValueError:
        return ""


def proxy_ip_cache(a, now=None):
    """IP keluar cache akun; kosong bila salt berubah (GANTI IP/
    rotasi) atau cache kedaluwarsa. Tidak pernah request jaringan."""
    ip = valid_ip(a.get("proxy_ip"))
    if not ip:
        return ""
    if _salt(a.get("proxy_ip_salt")) != _salt(a.get("proxy_salt")):
        return ""
    now = time.time() if now is None else now
    if now - _num(a.get("proxy_ip_time")) > PROXY_IP_CACHE_TTL:
        return ""
    return ip


def set_proxy_ip_cache(a, ip, now=None):
    ip = valid_ip(ip)
    if not ip:
        return ""
    a["proxy_ip"] = ip
    a["proxy_ip_time"] = time.time() if now is None else now
    a["proxy_ip_salt"] = _salt(a.get("proxy_salt"))
    return ip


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


MAX_ROTASI_IP = 1   # rotasi hanya error koneksi proxy murni
MAX_ROTASI_IP_HARI = 1   # maks 1 rotasi otomatis/akun/hari (v7)
PENDING_MAX_ATTEMPT = 5  # macet retries per claimed task, then park
PENDING_MAX_COOLDOWN = 10
CLAIMED_TTL = 7200       # claimed/pending expiry (2 jam)
BLOCKED_TASK_TTL = 86400  # parked task id stays unclaimable 24 jam
PLEASE_WAIT_BASE = 3600  # PleaseWait cooldown 1 jam, eskalasi cap 6 jam
PLEASE_WAIT_MAX = 6 * 3600
RECHECK_ATTEMPT_GUARD = 3600  # guard recheck feedback/please-wait
RATE_LIMIT_REST = 6 * 3600     # 429: istirahat 6 jam, tanpa rotasi/retry
ATTEMPT_MAX_JAM = 3            # budget percobaan tulis IG /akun/jam
ATTEMPT_MAX_HARI = 30          # budget percobaan tulis IG /akun/hari
ATTEMPT_GLOBAL_JAM = 9         # budget percobaan tulis IG fleet/jam
PARALEL_MAX = 100              # v10: paralel bebas diatur user
STAGGER_MIN, STAGGER_MAX = 120, 300  # jeda awal worker 2-5 menit
CIRCUIT_THRESHOLD = 3          # >=3 suspend/feedback/429 per jam...
CIRCUIT_WINDOW = 3600
CIRCUIT_REST = 6 * 3600        # ...info circuit (v10 tidak memblokir)
CANARY_OBSERVASI = 0           # v10: kunci canary dihapus
IMPORT_MAX_BYTES = 5 * 1024 * 1024
IMPORT_MAX_ACCOUNTS = 500

# Errors where the exit IP is the problem, not the account: IG
# throttling (429) or the proxy connection itself dying. Retry the
# same task from a fresh sticky IP. FeedbackRequired / suspended /
# challenge are account-level: never rotate, STOP and rest.
_ROTASI_IP = re.compile(
    r"ClientConnectionError|ConnectionError|SSLError|SSL Error"
    r"|transport failed|ConnectTimeout|ReadTimeout|timed out"
    r"|ProxyError|proxy (?:error|connection|connect|tunnel|auth)"
    r"|407 Proxy|tunnel connection failed|SOCKS\w*Error"
    r"|curl: \(7\)|curl: \(28\)|curl: \(35\)|curl: \(56\)",
    re.IGNORECASE)
_JANGAN_ROTASI = re.compile(
    r"FeedbackRequired|AccountSuspended|ChallengeRequired"
    r"|LoginRequired|ClientLoginRequired|PleaseWaitFewMinutes"
    r"|feedback_required|growth_friction_dialog|temporarily blocked"
    r"|challenge_required|checkpoint|account_disabled"
    r"|ditangguhkan|dinonaktifkan|pr\.social", re.IGNORECASE)


_RATE_LIMIT = re.compile(
    r"ClientThrottledError|RateLimitError|Too Many Requests|\b429\b",
    re.IGNORECASE)


def is_rate_limit(info):
    return bool(_RATE_LIMIT.search(str(info or "")))


def perlu_ganti_ip(info):
    """True when an IG error should auto-rotate the proxy IP.
    Callers must only pass errors from the IG/proxy leg; pr.social
    errors never rotate (also denied by name here as a backstop)."""
    teks = str(info or "")
    # 429 TIDAK PERNAH rotasi/retry (doc instagrapi: stop burst,
    # backoff, kurangi concurrency; rotasi identitas di tengah
    # throttling memperberat pola). Hanya koneksi proxy murni.
    if is_rate_limit(teks):
        return False
    return bool(_ROTASI_IP.search(teks)
                and not _JANGAN_ROTASI.search(teks))


_PLEASE_WAIT = re.compile(r"PleaseWaitFewMinutes|please wait"
                          r"|wait a few minutes", re.IGNORECASE)
_LOGIN_REQUIRED = re.compile(
    r"\b(?:Client)?LoginRequired\b|login_required", re.IGNORECASE)


def is_please_wait(info):
    return bool(_PLEASE_WAIT.search(str(info or "")))


def is_login_required(info):
    return bool(_LOGIN_REQUIRED.search(str(info or "")))


# Checkpoint/suspended: istirahat 48 jam TANPA auto-recheck
# write berkala (recheck tiap 1 jam = write ke akun kena
# challenge, memperberat). Sesudah 48 jam: manual COBA LAGI /
# perbaiki di Ig Hub oleh Egi, bukan otomatis.
CHECKPOINT_RECHECK = 48 * 3600
CEK_SESI_INTERVAL = 7200  # health check 2 jam; aksi IG sendiri
# yang jadi sinyal utama di antara cek (laporan 25 Des #15)
_CHECKPOINT = re.compile(
    r"AccountSuspended|ChallengeRequired|challenge_required"
    r"|checkpoint|account_disabled|disabled_account"
    r"|suspended_account|user_suspended|IG_ACCOUNT_GONE"
    r"|account.{0,30}suspend|suspend.{0,30}account"
    r"|account.{0,30}disabled|disabled.{0,30}account"
    r"|akun.{0,30}(ditangguhkan|dinonaktifkan|suspend)"
    r"|(ditangguhkan|dinonaktifkan).{0,30}akun",
    re.IGNORECASE)


# Explicit suspend signals that win even inside a feedback text.
_CHECKPOINT_EKSPLISIT = re.compile(
    r"AccountSuspended|ChallengeRequired|challenge_required"
    r"|checkpoint|account_disabled|disabled_account"
    r"|suspended_account|user_suspended"
    r"|account.{0,30}(?:suspend|disabled)"
    r"|(?:suspend|disabled).{0,30}account"
    r"|akun.{0,30}(?:ditangguhkan|dinonaktifkan|suspend)"
    r"|(?:ditangguhkan|dinonaktifkan).{0,30}akun", re.IGNORECASE)


def is_checkpoint(info):
    """Suspend/checkpoint only. FeedbackRequired wording such as
    'Your account has been temporarily blocked' is Feedback, not
    Suspend, unless a separate explicit suspend signal is present
    (exception type wins over message phrasing)."""
    teks = str(info or "")
    # 429 alone is rate-limit, never Suspend (live 25 Des:
    # ClientThrottledError parked in Suspend tab). Only a
    # separate explicit suspend signal alongside it counts.
    if is_rate_limit(teks):
        return bool(re.search(
            r"AccountSuspended|ChallengeRequired|challenge_required"
            r"|checkpoint|account_disabled|disabled_account"
            r"|suspended_account|user_suspended", teks, re.I))
    if is_feedback(teks):
        return bool(_CHECKPOINT_EKSPLISIT.search(teks))
    return bool(_CHECKPOINT.search(teks))


# FeedbackRequired (instagrapi best practices, Egi 24 Des): inspect
# feedback_message, do NOT repeat the action, freeze the account
# for a cooldown, disable the offending action type. Accounts move
# to the separate Feedback tab; after cooldown ONE staggered
# recheck attempt, still blocked = freeze again (escalating),
# success = back to Akun automatically.
FEEDBACK_DEFAULT = 24 * 3600     # no time in message: estimate 24h
FEEDBACK_MAX = 7 * 86400
_FEEDBACK = re.compile(r"FeedbackRequired|feedback_required"
                       r"|growth_friction_dialog",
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
# "usdt_bep20", wallet_address, key} with door/token/kd cookies.
# key = unique idempotency key from the persisted WD intent.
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
WD_LOG_STATUS = ("submitted", "repeated", "error", "skipped",
                 "unknown")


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


def strip_proxy_settings(obj):
    """Deep-copy settings without any proxy entry: an imported
    session/backup must never smuggle its own proxy (credentials
    included) past the panel proxy setting, especially while the
    panel proxy is OFF (v2 re-review)."""
    if isinstance(obj, dict):
        return {k: strip_proxy_settings(v) for k, v in obj.items()
                if str(k).lower() != "proxy"}
    if isinstance(obj, list):
        return [strip_proxy_settings(v) for v in obj]
    return obj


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
        "settings": strip_proxy_settings(root),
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
_LIKE_CODE_FIELDS = ("shortcode", "media_code", "code")
_LIKE_URL = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_LIKE_NUMERIC = re.compile(r"^\d{10,}$")
_LIKE_CODE = re.compile(r"^[A-Za-z0-9_-]{5,30}$")


def _like_candidates(row, depth=0):
    """(field, value) pairs; field matters: a bare shortcode is
    only trusted from an explicit shortcode/media_code/code
    field, never from target (a username looks the same)."""
    out = []
    if not isinstance(row, dict) or depth > 1:
        return out
    for f in _LIKE_FIELDS + _LIKE_CODE_FIELDS:
        v = row.get(f)
        if isinstance(v, str) and v.strip():
            out.append((f, v.strip()))
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append((f, str(int(v))))
    for v in row.values():
        if isinstance(v, dict):
            out += _like_candidates(v, depth + 1)
    return out


def parse_like_target(row):
    """Post URL / numeric media id / explicit shortcode field,
    or None. A bare target value is NEVER a shortcode: usernames
    (sevatattoo, user_123, abc-def) match the same shape and
    liking a username-as-shortcode hits random media."""
    cands = _like_candidates(row)
    for _f, c in cands:
        if _LIKE_URL.search(c) or _LIKE_NUMERIC.match(c):
            return c
    for f, c in cands:
        if f in _LIKE_CODE_FIELDS and _LIKE_CODE.match(c):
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
                "FEEDBACK", "SUSPEND", "COOLDOWN"):
            lines.append(f"  ! {rt['info'][:160]}")
    if not accounts:
        lines.append("(belum ada akun, /tambah buat mulai)")
    return "\n".join(lines)


# ---------- schema validation (import + state load) ----------
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_STR_FIELDS = ("sessionid", "csrftoken", "auth_token", "mid",
               "cookie_door", "cookie_token", "cookie_kd",
               "pr_username", "checkpoint_info", "feedback_info",
               "feedback_message", "feedback_action", "wd_last_id",
               "please_wait_info")
_NUM_FIELDS = ("balance", "balance_time", "approved", "review",
               "wd_last_time", "wd_last_amount", "wd_error_time",
               "checkpoint_since", "checkpoint_recheck_at",
               "feedback_since", "feedback_until", "feedback_count",
               "please_wait_until", "please_wait_count", "rate_limit_since",
               "recheck_attempt_at", "proxy_rotasi_count")


def _num(v, default=0):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def _valid_pending(v):
    """Persisted pending task, or None. Only the shape the worker
    itself writes is accepted back."""
    if not isinstance(v, dict):
        return None
    row, action = v.get("row"), v.get("action")
    if not isinstance(row, dict) or action not in ("follow", "like"):
        return None
    if row.get("id") in (None, ""):
        return None
    try:
        json.dumps(row)
    except (TypeError, ValueError):
        return None
    return {"row": copy.deepcopy(row), "action": action,
            "target": str(v.get("target") or "")[:500],
            "attempt": max(0, int(_num(v.get("attempt")))),
            "cooldown_attempt": max(
                0, int(_num(v.get("cooldown_attempt")))),
            "claimed_at": _num(v.get("claimed_at")),
            "next_retry_at": _num(v.get("next_retry_at"))}


def _valid_id_map(v, cap=1000):
    out = {}
    if isinstance(v, dict):
        for k, val in list(v.items())[:cap]:
            if isinstance(val, dict):
                out[str(k)[:80]] = {
                    "claimed_at": _num(val.get("claimed_at")),
                    "target": str(val.get("target") or "")[:500],
                    "action": val.get("action")
                    if val.get("action") in ("follow", "like") else "",
                    "attempt": max(0, int(_num(val.get("attempt"))))}
            else:
                out[str(k)[:80]] = _num(val)
    return out


def _valid_wd_intent(v):
    if not isinstance(v, dict) or not v.get("key"):
        return None
    amount = _num(v.get("amount"))
    if amount < WD_MIN:
        return None
    return {"key": str(v["key"])[:80], "amount": round(amount, 2),
            "wallet_masked": str(v.get("wallet_masked") or "")[:20],
            "created_at": _num(v.get("created_at")),
            "status": v.get("status")
            if v.get("status") in ("pending", "unknown") else "unknown"}


def _validate_import_row(row):
    """Strict schema for one imported account row. Raises
    ValueError; caller validates ALL rows before touching state
    (atomic import)."""
    if not isinstance(row, dict):
        raise ValueError("baris akun bukan object")
    nama = row.get("nama") or row.get("username") or ""
    if not isinstance(nama, str) or not _USERNAME_RE.match(nama.strip()):
        raise ValueError(f"username tidak valid: {str(nama)[:40]!r}")
    for k in _STR_FIELDS + ("cookieDoor", "cookieToken", "cookieKd",
                            "prUsername", "authToken"):
        if k == "wd_last_id":
            # pr.social withdrawalId is numeric; our own export
            # used to carry it as a number. Accept int/str (and
            # integral float), normalize_account coerces to str.
            v = row.get(k)
            if v is not None and (isinstance(v, bool) or not (
                    isinstance(v, (str, int))
                    or (isinstance(v, float) and v.is_integer()))):
                raise ValueError("field wd_last_id harus teks/angka")
            if isinstance(v, str) and len(v) > 20000:
                raise ValueError("field wd_last_id terlalu panjang")
            continue
        if k in row and row[k] is not None \
                and not isinstance(row[k], str):
            raise ValueError(f"field {k} harus teks")
        if isinstance(row.get(k), str) and len(row[k]) > 20000:
            raise ValueError(f"field {k} terlalu panjang")
    for k in ("settings", "device"):
        if k in row and row[k] is not None \
                and not isinstance(row[k], dict):
            raise ValueError(f"field {k} harus object")
    if isinstance(row.get("settings"), dict) and \
            len(json.dumps(row["settings"])) > 200000:
        raise ValueError("settings akun terlalu besar")
    if "pySettings" in row and row["pySettings"] is not None \
            and not isinstance(row["pySettings"], str):
        raise ValueError("pySettings harus teks")
    for k in ("queue", "claimed", "history"):
        if k in row and row[k] is not None:
            if not isinstance(row[k], list) or len(row[k]) > 10000:
                raise ValueError(f"field {k} harus list wajar")
            if any(not isinstance(x, (int, float, str))
                   or isinstance(x, bool) for x in row[k]):
                raise ValueError(f"isi {k} tidak valid")
    for k in ("queue_ts", "claimed_meta", "blocked_tasks"):
        if k in row and row[k] is not None \
                and not isinstance(row[k], dict):
            raise ValueError(f"field {k} harus object")
    for k in _NUM_FIELDS + ("account_id", "accountId", "proxy_salt",
                            "proxySalt"):
        if k in row and row[k] is not None and \
                (isinstance(row[k], bool)
                 or not isinstance(row[k], (int, float))):
            raise ValueError(f"field {k} harus angka")
    for k in ("enabled", "sesi_mati", "sesiMati", "wd_armed",
              "feedback_probe_ok"):
        if k in row and row[k] is not None \
                and not isinstance(row[k], bool):
            raise ValueError(f"field {k} harus boolean")
    if row.get("feedback_action") not in (None, "", "follow", "like"):
        raise ValueError("feedback_action tidak valid")
    return nama.strip()


def _validate_settings_import(raw):
    """Settings from an import file: known keys, sane types/ranges.
    Sensitive proxy_pass/wd_wallet are NEVER taken from a file
    (local values stay); returns dict to apply."""
    out = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise ValueError("settings bukan object")
    ranges = {"paralel": (1, 100), "max_jam": (1, 1000),
              "max_hari": (1, 10000), "jeda_menit": (0, 1440),
              "laporan_jam": (0, 168), "proxy_port": (1, 65535)}
    for k, (lo, hi) in ranges.items():
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not lo <= v <= hi:
                raise ValueError(f"setting {k} tidak valid")
            out[k] = int(v)
    for k in ("proxy_on", "wd_auto", "wd_auto_v2"):
        if k in raw:
            if not isinstance(raw[k], bool):
                raise ValueError(f"setting {k} harus boolean")
            out[k] = raw[k]
    for k in ("proxy_host", "proxy_user"):
        if k in raw:
            if not isinstance(raw[k], str) or len(raw[k]) > 255:
                raise ValueError(f"setting {k} tidak valid")
            out[k] = raw[k]
    # proxy_pass / wd_wallet sengaja diabaikan dari file import.
    return out


# ---------- store ----------
def _atomic_write_json(path, obj):
    """Write JSON atomically: unique tmp, 0600, fsync file +
    directory, os.replace. State holds sessionid/cookies/proxy
    password, so it must never sit world-readable or half-written."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if directory not in ("/", "/tmp", os.path.expanduser("~")):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}." \
          f"{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _quarantine(path):
    """Move a corrupt state file aside (0600) instead of letting
    the next save overwrite the only copy of the accounts."""
    tujuan = f"{path}.corrupt-{int(time.time())}"
    try:
        os.replace(path, tujuan)
        os.chmod(tujuan, 0o600)
        return tujuan
    except OSError:
        return ""


class AccountList(list):
    """Accounts list that stops a live worker before its account
    is removed/replaced, whichever caller does the removal
    (dashboard/bot call store.accounts.remove directly)."""

    def __init__(self, store, items=()):
        super().__init__(items)
        self._store = store

    def _guarded_remove(self, accounts, do_remove):
        """One replace/delete/import mutex per account + stop
        worker first; deleting block released ONLY with the
        ownership token _stop_workers_for issued. Timeout:
        nothing removed, block stays with the watcher."""
        engine = getattr(self._store, "_engine", None)
        names = [a.get("nama", "") for a in accounts
                 if isinstance(a, dict) and a.get("nama")]
        if engine is None or not names:
            return do_remove()
        with engine._replace_locks_for(names):
            tokens = engine._stop_workers_for(names)
            try:
                return do_remove()
            finally:
                for nama, token in tokens.items():
                    engine._forget_account(nama, token)

    def remove(self, a):
        self._guarded_remove([a], lambda: super(AccountList, self).remove(a))

    def pop(self, i=-1):
        a = self[i]
        return self._guarded_remove(
            [a], lambda: super(AccountList, self).pop(i))

    def clear(self):
        self._guarded_remove(
            list(self), lambda: super(AccountList, self).clear())

    def __delitem__(self, i):
        korban = self[i]
        self._guarded_remove(
            korban if isinstance(korban, list) else [korban],
            lambda: super(AccountList, self).__delitem__(i))

    def append(self, a):
        nama = (a.get("nama") or "").lower()
        if nama and any((x.get("nama") or "").lower() == nama
                        for x in self):
            raise ValueError(f"akun {a.get('nama')} sudah ada")
        super().append(a)

    def extend(self, items):
        items = list(items)
        ada = {(x.get("nama") or "").lower() for x in self}
        for a in items:
            nama = (a.get("nama") or "").lower()
            if nama and nama in ada:
                raise ValueError(f"akun {a.get('nama')} sudah ada")
            ada.add(nama)
        super().extend(items)


def migrate_checkpoint_lama(a):
    """Migrasi v8 (blocker Yus) untuk state lama/import:
    Suspend v5 recheck-nya since+1 jam dan bisa sudah lewat
    saat upgrade -> perpanjang ke since+48 jam. Sesudah itu
    pun MANUAL-ONLY: semua jalur otomatis menolak
    checkpoint_recheck_at terisi berapa pun due-nya, sampai
    COBA LAGI manual. Return True bila diubah."""
    if not a.get("checkpoint_recheck_at"):
        return False
    if not a.get("checkpoint_since"):
        # v5: recheck = since + 1 jam, pulihkan since-nya.
        a["checkpoint_since"] = max(
            0, a["checkpoint_recheck_at"] - 3600)
    baru = max(a["checkpoint_recheck_at"],
               a["checkpoint_since"] + CHECKPOINT_RECHECK)
    berubah = baru != a["checkpoint_recheck_at"]
    a["checkpoint_recheck_at"] = baru
    return berubah


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self._engine = None      # set by Engine; stop-before-delete
        self.load_error = ""
        self.data = {"settings": dict(DEFAULT_SETTINGS),
                     "accounts": AccountList(self)}
        loaded = self._load_state(path)
        if loaded is not None:
            settings = loaded.get("settings") or {}
            if isinstance(settings, dict):
                for k, v in settings.items():
                    if k in DEFAULT_SETTINGS:
                        self.data["settings"][k] = v
                try:
                    bersih = _validate_settings_import(settings)
                    self.data["settings"].update(bersih)
                except ValueError:
                    for k in ("paralel", "max_jam", "max_hari",
                              "jeda_menit", "laporan_jam",
                              "proxy_port"):
                        v = self.data["settings"].get(k)
                        if isinstance(v, bool) or not isinstance(
                                v, (int, float)):
                            self.data["settings"][k] = \
                                DEFAULT_SETTINGS[k]
                for k in ("proxy_pass", "wd_wallet", "proxy_host",
                          "proxy_user"):
                    if not isinstance(self.data["settings"].get(k),
                                      str):
                        self.data["settings"][k] = ""
                self.data["settings"]["was_running"] = bool(
                    settings.get("was_running"))
            accounts = loaded.get("accounts") or []
            if isinstance(accounts, list):
                bersih = []
                for row in accounts:
                    if isinstance(row, dict) and row.get("nama"):
                        bersih.append(self._migrate_account(row))
                self.data["accounts"] = AccountList(self, bersih)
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
                    loaded_log = json.load(f)
                if not isinstance(loaded_log, list):
                    raise ValueError("wd-log bukan list")
                self.wd_log = [r for r in loaded_log
                               if isinstance(r, dict)][-WD_LOG_MAX:]
            except Exception:
                _quarantine(self.wd_log_path)
                self.wd_log = []
        for a in self.data["accounts"]:
            a.setdefault("enabled", True)
            a["proxy_salt"] = _salt(a.get("proxy_salt"))
            a["_rt"] = {"status": self._initial_status(a),
                        "target": "-", "info": "",
                        "jeda_sampai": self._park_until(a),
                        "macet_count": 0}

    @staticmethod
    def _park_until(a):
        return max(_num(a.get("checkpoint_recheck_at")),
                   _num(a.get("feedback_until")),
                   _num(a.get("please_wait_until")))

    @classmethod
    def _initial_status(cls, a):
        # Parked state is persistent: after a restart the account
        # is still Feedback/Suspend/cooldown, never plain "antri".
        if a.get("sesi_mati"):
            return "SESI MATI"
        if a.get("checkpoint_recheck_at"):
            return "SUSPEND"
        if a.get("feedback_until"):
            return "FEEDBACK"
        if a.get("please_wait_until"):
            return "COOLDOWN"
        return "antri" if a.get("enabled", True) else "dimatikan"

    def _migrate_account(self, row):
        """Fill defaults / coerce types for a loaded account while
        keeping unknown keys. Parked states are exclusive: keep
        only the one that ends latest (suspend wins ties)."""
        try:
            template = normalize_account(row)
        except Exception:
            template = normalize_account({"nama": row.get("nama")})
        a = dict(template)
        for k, v in row.items():
            if k not in template and not k.startswith("_"):
                a[k] = v
        park = [(a.get("checkpoint_recheck_at") or 0, 3, "checkpoint"),
                (a.get("feedback_until") or 0, 2, "feedback"),
                (a.get("please_wait_until") or 0, 1, "please")]
        park = [x for x in park if x[0]]
        if len(park) > 1:
            menang = max(park)[2]
            if menang != "checkpoint":
                a["checkpoint_info"] = ""
                a["checkpoint_since"] = 0
                a["checkpoint_recheck_at"] = 0
            if menang != "feedback":
                a["feedback_info"] = a["feedback_message"] = ""
                a["feedback_action"] = ""
                a["feedback_since"] = a["feedback_until"] = 0
                a["feedback_count"] = 0
                a["feedback_probe_ok"] = False
            if menang != "please":
                a["please_wait_until"] = 0
                a["please_wait_count"] = 0
                a["please_wait_info"] = ""
        migrate_checkpoint_lama(a)
        return a

    def _load_state(self, path):
        """Load accounts.json; on corruption quarantine it and
        fall back to the last valid backup instead of starting
        empty and overwriting the only copy on the next save."""
        if not os.path.exists(path):
            return None
        try:
            with open(path) as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict) or not isinstance(
                    loaded.get("accounts", []), list) or not isinstance(
                    loaded.get("settings", {}), dict):
                raise ValueError("struktur state tidak dikenal")
            return loaded
        except Exception as e:
            tujuan = _quarantine(path)
            self.load_error = (f"state korup ({type(e).__name__}), "
                               f"diquarantine ke {tujuan or '?'}")
            backup = path + ".bak"
            if os.path.exists(backup):
                try:
                    with open(backup) as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.load_error += "; pulih dari backup"
                        return loaded
                except Exception:
                    pass
            return None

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
        # Snapshot deep-copied under the lock so json.dump never
        # reads a structure a worker is mutating; retry briefly
        # if a mutation outside the lock races the copy.
        for _ in range(5):
            try:
                with self.lock:
                    clean = copy.deepcopy({
                        "settings": self.settings,
                        "accounts": [
                            {k: v for k, v in a.items()
                             if not k.startswith("_")}
                            for a in self.accounts]})
                break
            except RuntimeError:
                time.sleep(0.01)
        else:
            # Snapshot gagal terus: ABORT save, file lama + .bak
            # dipertahankan apa adanya. Menulis accounts kosong
            # di sini akan menghapus semua akun/sesi.
            raise RuntimeError(
                "save dibatalkan: snapshot state gagal, "
                "file lama dipertahankan")
        _atomic_write_json(self.path, clean)
        try:
            _atomic_write_json(self.path + ".bak", clean)
        except OSError:
            pass    # backup gagal tidak boleh menggagalkan save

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
                _atomic_write_json(self.wd_log_path,
                                   copy.deepcopy(self.wd_log))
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
                "settings": copy.deepcopy(settings),
                "accounts": strip_proxy_settings(copy.deepcopy([
                    {k: v for k, v in a.items()
                     if not k.startswith("_")}
                    for a in self.accounts])),
            }, indent=2)

    def export_aktif_steel_json(self):
        """Export HANYA akun aktif buat import Panel Steel.

        Aktif = enabled, sesi lengkap, bukan Feedback/Suspend/
        STOP/macet/SESI MATI/ERROR/dimatikan. Format persis
        import Panel Steel (app panel-steel, accounts[]).
        Password proxy / wallet WD tidak ikut."""
        buruk = ("STOP", "macet", "SESI MATI", "ERROR",
                 "dimatikan", "FEEDBACK", "SUSPEND")
        with self.lock:
            akun = []
            for a in self.accounts:
                rt = a.get("_rt") or {}
                if a.get("enabled", True) is False:
                    continue
                if a.get("sesi_mati") or a.get("feedback_until") \
                        or a.get("checkpoint_recheck_at"):
                    continue
                if rt.get("status") in buruk:
                    continue
                if account_state(a) != "LENGKAP":
                    continue
                akun.append({
                    "nama": a["nama"],
                    "sessionid": a.get("sessionid") or "",
                    "cookie_door": a.get("cookie_door") or "new",
                    "cookie_token": a.get("cookie_token") or "",
                    "cookie_kd": a.get("cookie_kd") or "",
                    "account_id": a.get("account_id") or 0,
                    "proxy_salt": a.get("proxy_salt") or 0,
                    "history": list(a.get("history") or []),
                    "queue": list(a.get("queue") or []),
                    "balance": a.get("balance", -1),
                    "approved": a.get("approved", -1),
                    "review": a.get("review", -1),
                    "last_action": a.get("last_action") or 0,
                })
            settings = {k: self.settings.get(k) for k in (
                "paralel", "max_jam", "max_hari", "jeda_menit",
                "proxy_on", "proxy_host", "proxy_port",
                "proxy_user", "wd_auto")
                if self.settings.get(k) is not None}
            return json.dumps({
                "app": "panel-steel", "version": 2,
                "kind": "akun-aktif-dari-panel-tugas",
                "exportedAt": int(time.time() * 1000),
                "settings": settings, "accounts": akun,
            }, indent=2)

    def import_json(self, text):
        """Atomic import: validate the whole file first, stop
        workers of replaced accounts and wait for them to exit,
        only then swap state. Any failure leaves state untouched.
        Sensitive settings (proxy_pass/wd_wallet) are never taken
        from the file."""
        if not isinstance(text, str) or \
                len(text.encode()) > IMPORT_MAX_BYTES:
            raise ValueError("file import terlalu besar / bukan teks")
        root = json.loads(text.strip())
        if isinstance(root, dict):
            if root.get("backupVersion") not in (None, 1):
                raise ValueError("versi backup tidak dikenal")
            rows = root.get("accounts")
            settings_baru = _validate_settings_import(
                root.get("settings"))
        else:
            rows, settings_baru = root, {}
        if not isinstance(rows, list):
            raise ValueError("format file tidak dikenal")
        if len(rows) > IMPORT_MAX_ACCOUNTS:
            raise ValueError("terlalu banyak akun di file import")
        # Validasi + normalisasi SEMUA dulu (atomik).
        siap, terlihat = [], set()
        for row in rows:
            nama = _validate_import_row(row)
            if nama.lower() in terlihat:
                raise ValueError(f"username dobel di file: {nama}")
            terlihat.add(nama.lower())
            a = normalize_account(row)
            migrate_checkpoint_lama(a)
            a["nama"] = nama
            a["_rt"] = {"status": self._initial_status(a),
                        "target": "-", "info": "",
                        "jeda_sampai": self._park_until(a),
                        "macet_count": 0}
            siap.append(a)
        # Canonical stored names: file may differ only in
        # capitalisation; worker/deleting keys are canonical.
        diganti = [self.find(a["nama"])["nama"] for a in siap
                   if self.find(a["nama"]) is not None]
        engine = self._engine
        baru = len(siap) - len(diganti)
        if engine is not None and diganti:
            # Mutex replace/delete/import per akun + stop worker.
            # Raises on timeout/busy: import batal, state tidak
            # berubah, blokir deleting milik watcher/token.
            with engine._replace_locks_for(diganti):
                tokens = engine._stop_workers_for(diganti)
                try:
                    return self._import_swap(
                        siap, terlihat, settings_baru, baru,
                        len(diganti))
                finally:
                    for nama, token in tokens.items():
                        engine._forget_account(nama, token)
        return self._import_swap(siap, terlihat, settings_baru,
                                 baru, len(diganti))

    def _import_swap(self, siap, terlihat, settings_baru, baru,
                     ganti):
        with self.lock:
            lama_accounts = self.data["accounts"]
            lama_settings = dict(self.settings)
            hasil = [a for a in lama_accounts
                     if a["nama"].lower() not in terlihat]
            hasil.extend(siap)
            self.data["accounts"] = AccountList(self, hasil)
            self.settings.update(settings_baru)
            try:
                self.save()
            except BaseException:
                self.data["accounts"] = lama_accounts
                self.settings.clear()
                self.settings.update(lama_settings)
                # Deleting block released by caller with its
                # ownership token (finally), never token-less.
                raise
        return baru, ganti

def normalize_account(row):
    """Accept VPS format and Android-app export format.
    Types are coerced defensively so a malformed state/import row
    cannot crash the worker later."""
    if not isinstance(row, dict):
        row = {}
    def _s(v):
        return v if isinstance(v, str) else ("" if v is None
                                             else str(v))
    row = dict(row)
    # wd_last_id: numeric withdrawalId from pr.social / old export
    # normalizes to its plain string form (4242 / 4242.0 -> "4242").
    _wd_id = row.get("wd_last_id")
    if isinstance(_wd_id, float) and _wd_id.is_integer():
        row["wd_last_id"] = str(int(_wd_id))
    elif isinstance(_wd_id, bool) or _wd_id is None:
        row["wd_last_id"] = ""
    for _k in _STR_FIELDS + ("nama", "username", "cookieDoor",
                             "cookieToken", "cookieKd", "prUsername",
                             "authToken"):
        if _k in row and row[_k] is not None:
            row[_k] = _s(row[_k])
    for _k in ("settings", "device"):
        if not isinstance(row.get(_k), dict):
            row[_k] = {}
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
        "queue": [x for x in (row.get("queue") or [])
                  if isinstance(x, (int, float, str))
                  and not isinstance(x, bool)]
        if isinstance(row.get("queue"), list) else [],
        "queue_ts": {str(k): _num(v) for k, v in
                     (row.get("queue_ts") or {}).items()}
        if isinstance(row.get("queue_ts"), dict) else {},
        "claimed": [x for x in (row.get("claimed") or [])
                    if isinstance(x, (int, float, str))
                    and not isinstance(x, bool)]
        if isinstance(row.get("claimed"), list) else [],
        "claimed_meta": _valid_id_map(row.get("claimed_meta")),
        "blocked_tasks": {k: _num(v) for k, v in
                          _valid_id_map(
                              row.get("blocked_tasks")).items()
                          if not isinstance(v, dict)},
        # Claimed-but-unfinished task, persisted so Jalankan
        # Ulang / GANTI IP / restart finish it before any new
        # claim instead of losing it with the old worker.
        "pending_task": _valid_pending(row.get("pending_task")),
        "history": [t / 1000 if t > 10_000_000_000 else t
                    for t in (row.get("history") or [])
                    if isinstance(t, (int, float))
                    and not isinstance(t, bool)]
        if isinstance(row.get("history"), list) else [],
        # Semua percobaan tulis IG (sukses+gagal), persisten:
        # budget attempt tidak reset karena restart/import.
        "attempt_history": [t / 1000 if t > 10_000_000_000 else t
                    for t in (row.get("attempt_history") or [])
                    if isinstance(t, (int, float))
                    and not isinstance(t, bool)]
        if isinstance(row.get("attempt_history"), list) else [],
        "rate_limit_since": _num(row.get("rate_limit_since")),
        "balance": _num(row.get("balance"), -1)
        if row.get("balance") is not None else -1,
        "balance_time": _num(row.get("balance_time")),
        "approved": _num(row.get("approved"), -1)
        if row.get("approved") is not None else -1,
        "review": _num(row.get("review"), -1)
        if row.get("review") is not None else -1,
        "sesi_mati": bool(row.get("sesi_mati") or row.get("sesiMati")),
        # Per-account on/off. Missing (old data/Android export) = on.
        "enabled": row.get("enabled", True) is not False,
        # Proxy IP generation (GANTI IP). Missing/old export = 0,
        # which keeps the legacy sticky IP. Export/import keep it.
        "proxy_salt": _salt(row.get("proxy_salt")
                             or row.get("proxySalt")),
        # Cache IP keluar proxy buat card (v9): IP saja, tanpa
        # kredensial. Salt tidak cocok/kedaluwarsa -> tidak tampil.
        "proxy_ip": valid_ip(row.get("proxy_ip")),
        "proxy_ip_time": _num(row.get("proxy_ip_time")),
        "proxy_ip_salt": _salt(row.get("proxy_ip_salt")),
        # Last WD submit (double-submit/cooldown guard). Persisted
        # + exported; holds no wallet address.
        "wd_last_time": _num(row.get("wd_last_time")),
        "wd_last_id": row.get("wd_last_id") or "",
        "wd_last_amount": _num(row.get("wd_last_amount")),
        "wd_error_time": _num(row.get("wd_error_time")),
        # Intent WD tersimpan SEBELUM POST + idempotency key unik;
        # timeout ambigu -> status unknown, bukan submit ulang buta.
        "wd_intent": _valid_wd_intent(row.get("wd_intent")),
        # Rearm guard: after a submit, no new auto-WD until the
        # balance is seen back at/below $0.10 (it drops after WD),
        # so a rebuilt balance withdraws immediately, no 6h wait.
        "wd_armed": row.get("wd_armed", True) is not False,
        # Checkpoint rest: hourly auto-recheck schedule.
        "checkpoint_info": row.get("checkpoint_info") or "",
        "checkpoint_since": _num(row.get("checkpoint_since")),
        "checkpoint_recheck_at":
            _num(row.get("checkpoint_recheck_at")),
        "recheck_attempt_at": _num(row.get("recheck_attempt_at")),
        # FeedbackRequired freeze (separate Feedback tab):
        # since/until epoch, offending action, repeat count.
        "feedback_info": row.get("feedback_info") or "",
        "feedback_message": row.get("feedback_message") or "",
        "feedback_action": row.get("feedback_action") or "",
        "feedback_since": _num(row.get("feedback_since")),
        "feedback_until": _num(row.get("feedback_until")),
        "feedback_count": max(0, int(_num(
            row.get("feedback_count")))),
        # Aksi lain sukses saat recheck feedback = probe lolos,
        # tapi catatan feedback hanya bersih sesudah aksi yang
        # kena feedback itu sendiri sukses (per-action).
        "feedback_probe_ok": bool(row.get("feedback_probe_ok")),
        # PleaseWaitFewMinutes: cooldown eskalasi 1-6 jam +
        # recheck otomatis, bukan STOP permanen.
        "please_wait_info": row.get("please_wait_info") or "",
        "please_wait_until": _num(row.get("please_wait_until")),
        "please_wait_count": max(0, int(_num(
            row.get("please_wait_count")))),
        # Batas rotasi proxy otomatis per hari.
        "proxy_rotasi_day": str(row.get("proxy_rotasi_day") or ""),
        "proxy_rotasi_count": max(0, int(_num(
            row.get("proxy_rotasi_count")))),
    }
    a["settings"] = strip_proxy_settings(a["settings"])
    if not a["settings"] and isinstance(row.get("pySettings"), str) \
            and row.get("pySettings"):
        try:
            parsed = json.loads(row["pySettings"])
            if isinstance(parsed, dict):
                a["settings"] = strip_proxy_settings(parsed)
        except Exception:
            pass
    if a["settings"] and not a["sessionid"]:
        auth = a["settings"].get("authorization_data")
        auth = auth if isinstance(auth, dict) else {}
        a["sessionid"] = str(auth.get("sessionid") or "")
        a["ds_user_id"] = str(auth.get("ds_user_id") or a["ds_user_id"])
    try:
        a["account_id"] = int(a["account_id"] or 0)
    except (TypeError, ValueError):
        a["account_id"] = 0
    if a["feedback_action"] not in ("", "follow", "like"):
        a["feedback_action"] = ""
    # Migrasi live 25 Des: parkir Suspend yang isinya cuma 429
    # rate-limit bukan suspend -- bersihkan, akun jalan lagi
    # lewat jalur macet/rotasi IP biasa.
    if a["checkpoint_recheck_at"] and \
            is_rate_limit(a["checkpoint_info"]) and \
            not is_checkpoint(a["checkpoint_info"]):
        a["checkpoint_info"] = ""
        a["checkpoint_since"] = 0
        a["checkpoint_recheck_at"] = 0
    if not a["device"]:
        a["device"] = ig.new_device()
    return a


# ---------- engine ----------
class Engine:
    @property
    def deleting(self):
        # Lazy so partially-constructed engines stay safe.
        return self.__dict__.setdefault("_deleting_set", set())

    @deleting.setter
    def deleting(self, value):
        self.__dict__["_deleting_set"] = value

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
        self.deleting = set()    # nama being deleted/replaced
        self._deleting_tokens = {}   # nama -> ownership token
        self._replace_locks = {}     # nama -> Lock (one replace)
        self._cek_lock = threading.Lock()  # satu CEK global saja
        store._engine = self     # stop worker before delete/import
        # Resume once after a process restart if it was running;
        # consumed by the first recheck scan, never a standing
        # auto-restart after a deliberate stop/finish.
        self._perlu_resume = bool(
            store.settings.get("was_running"))
        self.task_inflight = {}  # tid -> nama, anti rebutan antar akun
        self.penuh_cache = {}    # nama -> {tid: expiry} SLOTS_TAKEN
        self.submit_last = {}    # nama -> monotonic last submit slot
        self.submit_global = 0.0  # monotonic last submit, all akun
        self.generation = 0      # bumped on global stop / fresh start
        self.lock = threading.RLock()
        self.sem = threading.Semaphore(min(PARALEL_MAX, max(1, int(_num(store.settings.get("paralel"),1)) or 1)))
        self.rnd = random.Random()
        # v8: circuit dievaluasi dari insiden yang SUDAH terjadi
        # di state lama (17 Suspend + 9 Feedback, circuit_until
        # masih 0) sebelum worker mana pun submit.
        self._evaluasi_circuit()
        # Periodic auto-WD sweep (in addition to balance refresh /
        # CEK triggers). No-op while wd_auto is off.
        threading.Thread(target=self._wd_loop, daemon=True).start()
        # Hourly checkpoint recheck (1 attempt/account/hour).
        threading.Thread(target=self._checkpoint_loop,
                         daemon=True).start()

    def _clear_park(self, a, keep=""):
        """Exclusive parked states: AKTIF/FEEDBACK/SUSPEND/
        COOLDOWN/SESI_MATI never overlap (no account in two tabs)."""
        if keep != "checkpoint":
            a["checkpoint_info"] = ""
            a["checkpoint_since"] = 0
            a["checkpoint_recheck_at"] = 0
        if keep != "feedback":
            self._bersihkan_feedback(a)
        if keep != "please":
            a["please_wait_info"] = ""
            a["please_wait_until"] = 0
            a["please_wait_count"] = 0

    def _proxy_guard(self):
        """Pesan blokir fail-closed, atau "" bila boleh jalan."""
        kurang = proxy_blocked(self.store.settings)
        if not kurang:
            return ""
        return ("Proxy NYALA tapi belum lengkap ("
                + ", ".join(kurang)
                + "). Panel TIDAK jalan direct IP VPS "
                  "(fail-closed). Lengkapi di Setting dulu.")

    def _circuit_until(self):
        """v10: circuit breaker hanya info/log, TIDAK memblokir.
        Egi: ini kerjaan utama, JALANKAN SEMUA/Jalankan Ulang
        tidak boleh ditahan. Nilai tersimpan tetap untuk info."""
        return 0

    def _evaluasi_circuit(self, now=None):
        """Circuit breaker fleet dari cluster insiden: >=3 akun
        kena suspend/feedback/429 dalam jendela 1 jam -> fleet
        istirahat sampai insiden terakhir cluster + 6 jam.
        Dievaluasi saat load (Engine init) dan tiap start, jadi
        insiden lama di state v5/v7 (circuit_until masih 0)
        langsung mengunci fleet sebelum worker submit. Return
        circuit_until sesudah evaluasi."""
        now = time.time() if now is None else now
        waktu = sorted(
            t for t in (
                max(_num(x.get("checkpoint_since")),
                    _num(x.get("feedback_since")),
                    _num(x.get("rate_limit_since")))
                for x in self.store.accounts)
            if t > 0)
        ujung, jumlah = 0, 0
        for i, t in enumerate(waktu):
            cluster = [u for u in waktu[i:]
                       if u - t <= CIRCUIT_WINDOW]
            if len(cluster) >= CIRCUIT_THRESHOLD and \
                    cluster[-1] >= ujung:
                ujung, jumlah = cluster[-1], len(cluster)
        if ujung:
            sampai = ujung + CIRCUIT_REST
            if sampai > now and sampai > _num(self.store.settings.get("circuit_until")):
                self.store.settings["circuit_until"] = sampai
                try:
                    self.store.save()
                except Exception:
                    pass
                self.notify(
                    f"INFO CIRCUIT: {jumlah} akun kena "
                    "suspend/feedback/429 dalam 1 jam. "
                    "Fleet TIDAK ditahan (v10), tetap jalan.")
        return self._circuit_until()

    def _catat_sinyal_buruk(self):
        self._evaluasi_circuit()

    def _canary_aktif(self, now=None):
        """v10: kunci canary 24 jam DIHAPUS atas perintah Egi.
        canary_nama/until lama tidak memblokir apa pun."""
        return "", 0

    def _tandai_rate_limit(self, a, info):
        """429: istirahat 6 jam. TANPA rotasi IP, TANPA retry
        follow yang sama."""
        now = time.time()
        self._clear_park(a, keep="please")
        a["please_wait_count"] = int(
            a.get("please_wait_count") or 0) + 1
        a["please_wait_info"] = str(info or "")[:300]
        a["please_wait_until"] = now + RATE_LIMIT_REST
        a["rate_limit_since"] = now
        a["_rt"].update(
            status="COOLDOWN", target="-",
            info=(str(info or "")[:200]
                  + " | 429 rate-limit: istirahat 6 jam, "
                    "tanpa rotasi IP/retry"),
            jeda_sampai=a["please_wait_until"])
        self.store.save()
        self.notify(
            f"[{a['nama']}] 429 rate-limit, istirahat 6 jam "
            f"tanpa rotasi IP/retry: {str(info or '')[:160]}")
        self._catat_sinyal_buruk()

    def _attempt_wait(self, a):
        """Budget percobaan tulis: per akun + global fleet.
        Return detik tunggu (0 = boleh)."""
        now = time.time()
        state, wait = cap_wait(a.get("attempt_history") or [],
                               now, ATTEMPT_MAX_JAM,
                               ATTEMPT_MAX_HARI)
        if state == "hari":
            hist = [t for t in a.get("attempt_history") or []
                    if now - t < 86400]
            return max(60, int(min(hist) + 86400 - now)) if hist else 60
        if state == "jam":
            return wait
        semua = [t for x in self.store.accounts
                 for t in (x.get("attempt_history") or [])
                 if now - t < 3600]
        if len(semua) >= ATTEMPT_GLOBAL_JAM:
            return max(60, int(min(semua) + 3600 - now))
        return 0

    def _catat_attempt(self, a):
        now = time.time()
        a["attempt_history"] = [
            t for t in (a.get("attempt_history") or [])
            if now - t < 86400] + [now]
        self.store.save()

    def _tandai_checkpoint(self, a, info):
        """Park a checkpoint/suspended account for 1 hour."""
        if is_rate_limit(info) and not is_checkpoint(info):
            self._tandai_rate_limit(a, info)
            return False
        self._clear_park(a, keep="checkpoint")
        a["checkpoint_info"] = str(info or "")[:300]
        a["checkpoint_since"] = time.time()
        a["checkpoint_recheck_at"] = time.time() + CHECKPOINT_RECHECK
        a["_rt"].update(
            status="SUSPEND", target="-",
            info=(str(info or "")[:200]
                  + " | checkpoint: istirahat 48 jam, "
                    "tanpa auto-recheck, perbaiki manual"),
            jeda_sampai=a["checkpoint_recheck_at"])
        self.store.save()
        self.notify(
            f"[{a['nama']}] suspend/checkpoint, pindah tab Suspend, "
            f"istirahat 48 jam tanpa auto-recheck, "
            f"perbaiki manual sesudahnya: "
            f"{str(info or '')[:160]}")
        self._catat_sinyal_buruk()

    def _tandai_feedback(self, a, info, action="", message="",
                         now=None):
        """Freeze a FeedbackRequired account (best practices:
        stop repeating the action, cooldown, offending action
        disabled). Moves to Feedback tab until recheck succeeds."""
        now = time.time() if now is None else now
        self._clear_park(a, keep="feedback")
        a["feedback_probe_ok"] = False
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
        self._catat_sinyal_buruk()

    def _bersihkan_feedback(self, a):
        a["feedback_info"] = ""
        a["feedback_message"] = ""
        a["feedback_action"] = ""
        a["feedback_since"] = 0
        a["feedback_until"] = 0
        a["feedback_count"] = 0
        a["feedback_probe_ok"] = False

    def _tandai_please_wait(self, a, info, now=None):
        """PleaseWaitFewMinutes: cooldown 1 jam eskalasi cap 6 jam
        + recheck otomatis (bukan STOP permanen)."""
        now = time.time() if now is None else now
        count = int(a.get("please_wait_count") or 0) + 1
        tunggu = min(PLEASE_WAIT_MAX,
                     PLEASE_WAIT_BASE * 2 ** (count - 1))
        self._clear_park(a, keep="please")
        a["please_wait_count"] = count
        a["please_wait_info"] = str(info or "")[:300]
        a["please_wait_until"] = now + tunggu
        a["_rt"].update(
            status="COOLDOWN", target="-",
            info=(str(info or "")[:200]
                  + f" | please wait: istirahat {tunggu // 3600} jam, "
                    "recheck otomatis"),
            jeda_sampai=a["please_wait_until"])
        self.store.save()
        self.notify(
            f"[{a['nama']}] PleaseWaitFewMinutes, istirahat "
            f"{tunggu // 3600} jam, recheck otomatis sesudahnya: "
            f"{str(info or '')[:160]}")

    def _tandai_sesi_mati(self, a, info=""):
        self._clear_park(a)
        a["sesi_mati"] = True
        a["_rt"].update(
            status="SESI MATI", target="-", jeda_sampai=0,
            info=(str(info or "")[:160]
                  + " | session IG mati (LoginRequired), "
                    "login ulang /tambah").strip(" |"))
        self.store.save()
        self.notify(f"[{a['nama']}] SESI MATI, login ulang "
                    f"pakai /tambah")

    def _recheck_eligible(self, a, due, now):
        """Eligibility from the persistent parked timestamp, not
        runtime status (after restart _rt is rebuilt; a macet
        recheck must still be retried, at most once per guard)."""
        return bool(
            due and due <= now
            and a.get("enabled", True)
            and a["nama"] not in self.aktif
            and a["nama"] not in self.deleting
            and account_state(a) == "LENGKAP"
            and now - _num(a.get("recheck_attempt_at"))
            >= RECHECK_ATTEMPT_GUARD)

    def _recheck_feedback_once(self, now=None):
        """Start at most one due feedback account (stagger).
        The parked record stays until the offending action itself
        succeeds; a macet attempt keeps it parked for the guard."""
        now = time.time() if now is None else now
        if not self.running or self._canary_aktif(now)[0]:
            return []   # observasi canary: tidak ada akun lain
        for a in list(self.store.accounts):
            if not self._recheck_eligible(
                    a, a.get("feedback_until") or 0, now):
                continue
            a["recheck_attempt_at"] = now
            self.store.save()
            self.notify(
                f"[{a['nama']}] recheck feedback otomatis "
                f"(1x percobaan, aksi {a.get('feedback_action') or '-'} "
                f"tetap dimatikan dulu)")
            self.start_account(a["nama"], _recheck=True)
            return [a["nama"]]
        return []

    def _recheck_checkpoint_once(self, now=None):
        """v7: suspend TIDAK direcheck write otomatis berkala.
        Akun tetap di tab Suspend sampai Egi COBA LAGI manual /
        perbaiki di Ig Hub. Selalu return []."""
        return []

    def _recheck_please_wait_once(self, now=None):
        now = time.time() if now is None else now
        if not self.running or self._canary_aktif(now)[0]:
            return []
        for a in list(self.store.accounts):
            if not self._recheck_eligible(
                    a, a.get("please_wait_until") or 0, now):
                continue
            a["recheck_attempt_at"] = now
            self.store.save()
            self.notify(f"[{a['nama']}] recheck please-wait "
                        "otomatis (1x percobaan)")
            self.start_account(a["nama"], _recheck=True)
            return [a["nama"]]
        return []

    def _ada_recheck_terjadwal(self):
        """Any enabled account still parked (due or future): the
        engine must stay 'running' so the recheck can fire."""
        return any(
            a.get("enabled", True)
            and account_state(a) == "LENGKAP"
            and (a.get("feedback_until")
                 or a.get("please_wait_until"))
            for a in self.store.accounts)

    def _checkpoint_loop(self):
        while True:
            time.sleep(30)
            try:
                if getattr(self, "_perlu_resume", False):
                    self._perlu_resume = False
                    if not self.running and self.store.settings.get(
                            "was_running"):
                        # Restart with only parked accounts: resume
                        # so their recheck is not stranded forever.
                        self.start()
                # One staggered recheck per scan across all rests.
                if not self._recheck_checkpoint_once() and \
                        not self._recheck_feedback_once():
                    self._recheck_please_wait_once()
            except Exception:
                pass

    def proxy_url_for(self, a):
        """Sticky residential proxy for this account's IG traffic,
        read fresh at each execution so a setting change applies on
        the next task/account start. pr.social stays direct."""
        return proxy_url(self.store.settings, a["nama"],
                         a.get("proxy_salt", 0))

    def refresh_proxy_ip(self, a, force=False):
        """Cek IP keluar proxy akun ini (api.ipify lewat proxy
        sticky akun, BUKAN request IG) lalu cache 50 menit.
        Hanya dipanggil saat worker akun benar-benar jalan
        (paralel sesuai Setting), tidak massal dari dashboard.
        Gagal -> cache lama dibiarkan kedaluwarsa sendiri."""
        if not force:
            ip = proxy_ip_cache(a)
            if ip:
                return ip
        url = self.proxy_url_for(a)
        if not url:
            return ""
        try:
            r = requests.get("https://api.ipify.org",
                             proxies={"http": url, "https": url},
                             timeout=15)
            if r.status_code != 200:
                return ""
            ip = set_proxy_ip_cache(a, r.text)
            if ip:
                self.store.save()
            return ip
        except Exception:
            return ""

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
        if a["nama"] in self.deleting:
            return None
        if wd_amount(a.get("balance")) is None:
            if not a.get("wd_armed", True) or a.get("wd_intent"):
                # Balance dropped: intent reconciled, rearm.
                a["wd_armed"] = True
                a["wd_intent"] = None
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
                    if account_state(a) != "LENGKAP" \
                            or a["nama"] in self.deleting:
                        continue
                    if wd_amount(a.get("balance")) \
                            or a.get("wd_intent"):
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
                     if account_state(a) == "LENGKAP"
                     and a["nama"] not in self.deleting]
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
                  "skip": "skipped",
                  "unknown": "unknown"}.get(hasil.get("status"),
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
        if nama in self.deleting:
            return {"status": "skip", "amount": 0, "message":
                    f"[{nama}] WD dilewati: akun lagi dihapus/"
                    "diganti."}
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
            intent = _valid_wd_intent(a.get("wd_intent"))
            if intent and bal < intent["amount"]:
                # Balance fell below the intent amount: the money
                # left (or partly did) -> intent reconciled.
                a["wd_intent"] = None
                a["wd_armed"] = True
                intent = None
                self.store.save()
            amount = wd_amount(bal)
            if amount is None:
                a["wd_armed"] = True
                a["wd_intent"] = None
                self.store.save()
                return {"status": "skip", "amount": 0, "message":
                        f"[{nama}] WD dilewati: balance "
                        f"${bal:.4f} belum lewat $0.10."}
            if intent:
                # Ambiguous earlier POST (crash/timeout): never
                # submit again, not even the same key -- server
                # dedupe of `key` is UNPROVEN (v2 re-review), so a
                # same-key retry could double-withdraw. Only
                # balance reconciliation above (balance fell below
                # the intent amount) clears an unknown intent.
                if intent["wallet_masked"] and \
                        intent["wallet_masked"] != mask_wallet(wallet):
                    return {"status": "unknown",
                            "amount": intent["amount"],
                            "code": "WD_UNKNOWN",
                            "wallet_masked": intent["wallet_masked"],
                            "message":
                            f"[{nama}] WD status unknown dan wallet "
                            "berubah; tidak submit baru, cek riwayat "
                            "WD pr.social dulu."}
                return {"status": "unknown",
                        "amount": intent["amount"],
                        "code": "WD_UNKNOWN",
                        "wallet_masked": mask_wallet(wallet),
                        "message":
                        f"[{nama}] WD status unknown (POST "
                        "sebelumnya ambigu), TIDAK submit ulang "
                        "(dedupe key server belum terbukti). "
                        "Intent bersih sendiri kalau balance "
                        "turun di bawah jumlahnya; cek riwayat "
                        "WD pr.social kalau balance tidak turun."}
            elif not a.get("wd_armed", True):
                # Submitted already and balance never dropped back:
                # do not submit twice for the same money.
                return {"status": "skip", "amount": 0, "message":
                        f"[{nama}] WD dilewati: sudah submit, "
                        "nunggu balance turun dulu."}
            else:
                # Persist intent + unique idempotency key BEFORE
                # the POST, so a crash/timeout after the server
                # accepted it cannot look like "never submitted".
                intent = {"key": uuid.uuid4().hex, "amount": amount,
                          "wallet_masked": mask_wallet(wallet),
                          "created_at": time.time(),
                          "status": "pending"}
                a["wd_intent"] = intent
                a["wd_armed"] = False
                self.store.save()
            try:
                r = self._post(a, "/api/wallet/withdraw", {
                    "amount": amount, "method": "usdt_bep20",
                    "wallet_address": wallet,
                    "key": intent["key"],
                }, referer="/wallet")
            except Exception as e:
                # Ambiguous: server may have accepted it. Mark
                # unknown; balance reconciliation only, no retry.
                intent["status"] = "unknown"
                a["wd_intent"] = intent
                a["wd_armed"] = False
                a["wd_error_time"] = time.time()
                self.store.save()
                msg = (f"[{nama}] WD status unknown: POST ambigu "
                       f"({type(e).__name__}: {str(e)[:100]}), "
                       "tidak submit ulang (dedupe key belum "
                       "terbukti); rekonsiliasi balance saja.")
                self.notify(msg)
                return {"status": "unknown", "amount": amount,
                        "message": msg, "code": "WD_UNKNOWN",
                        "wallet_masked": mask_wallet(wallet)}
            if r.get("ok"):
                a["wd_intent"] = None
                a["wd_last_time"] = time.time()
                _wid = r.get("withdrawalId")
                a["wd_last_id"] = (str(int(_wid))
                                   if isinstance(_wid, float)
                                   and _wid.is_integer()
                                   else str(_wid) if _wid else "")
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
            # Definitive rejection: intent is resolved, a later
            # attempt (after cooldown) may create a fresh intent.
            a["wd_intent"] = None
            a["wd_armed"] = True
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

    def pasang_cookie(self, a, teks, _guarded=False):
        # Ganti cookie tidak boleh balapan worker lama: stop +
        # tunggu worker keluar dulu (kecuali caller sudah pegang
        # replace_guard), lalu swap di bawah exec-lock akun.
        if not _guarded:
            if self._canonical(a["nama"]) in self.deleting:
                return "GAGAL akun lagi dihapus/diganti"
            t = self.threads.get(a["nama"])
            if t is not None and t.is_alive():
                try:
                    with self.replace_guard(a["nama"]):
                        return self.pasang_cookie(a, teks,
                                                   _guarded=True)
                except TimeoutError as e:
                    return f"GAGAL {e}"
        with self._exec_lock(a["nama"]):
            return self._pasang_cookie_locked(a, teks)

    def _pasang_cookie_locked(self, a, teks):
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
                or a["nama"] in self.deleting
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

    # ---- pending / claimed bookkeeping (persisted) ----
    def _prune_claimed(self, a, now=None):
        """Expire claimed ids older than CLAIMED_TTL so a stuck
        task cannot lock other accounts forever. Legacy claimed
        ids without meta get stamped now (one TTL of grace)."""
        now = time.time() if now is None else now
        meta = a.setdefault("claimed_meta", {})
        if not isinstance(meta, dict):
            meta = a["claimed_meta"] = {}
        sisa = []
        for tid in a.get("claimed") or []:
            m = meta.get(str(tid))
            if not isinstance(m, dict):
                m = {"claimed_at": now, "target": "", "action": "",
                     "attempt": 0}
                meta[str(tid)] = m
            if now - _num(m.get("claimed_at")) < CLAIMED_TTL:
                sisa.append(tid)
            else:
                meta.pop(str(tid), None)
        a["claimed"] = sisa
        blocked = a.setdefault("blocked_tasks", {})
        if isinstance(blocked, dict):
            a["blocked_tasks"] = {
                k: v for k, v in blocked.items() if _num(v) > now}
        pending = _valid_pending(a.get("pending_task"))
        if pending and pending["action"] == "like" and \
                parse_like_target(pending["row"]) is None:
            # Pending lama target username/invalid: parkir
            # permanen, jangan dihidupkan lagi tiap restart.
            self._clear_pending(a, pending["row"].get("id"),
                                block=True)
            pending = None
        if pending and pending["claimed_at"] and \
                now - pending["claimed_at"] >= CLAIMED_TTL:
            pending = None
        a["pending_task"] = pending
        return pending

    def _set_pending(self, a, tugas, target, attempt=0,
                     cooldown_attempt=0, next_retry_at=0):
        row = tugas["row"]
        lama = _valid_pending(a.get("pending_task")) or {}
        claimed_at = lama.get("claimed_at") or time.time()
        a["pending_task"] = {
            "row": copy.deepcopy(row), "action": tugas["action"],
            "target": str(target or "")[:500],
            "attempt": int(attempt),
            "cooldown_attempt": int(cooldown_attempt),
            "claimed_at": claimed_at,
            "next_retry_at": _num(next_retry_at)}
        meta = a.setdefault("claimed_meta", {})
        if row.get("id") is not None:
            meta[str(row["id"])] = {
                "claimed_at": claimed_at,
                "target": str(target or "")[:500],
                "action": tugas["action"], "attempt": int(attempt)}
        self.store.save()
        return a["pending_task"]

    def _clear_pending(self, a, tid=None, block=False):
        pending = _valid_pending(a.get("pending_task"))
        if tid is None and pending:
            tid = pending["row"].get("id")
        if pending is None or pending["row"].get("id") == tid:
            a["pending_task"] = None
        if tid is not None:
            if tid in (a.get("claimed") or []):
                a["claimed"].remove(tid)
            (a.get("claimed_meta") or {}).pop(str(tid), None)
            if block:
                a.setdefault("blocked_tasks", {})[str(tid)] = \
                    time.time() + BLOCKED_TASK_TTL

    def _block_tasks(self, a, tids):
        """Parkir id tugas permanen (TTL blocked) + persist.
        Return jumlah id baru yang diblokir."""
        blocked = a.setdefault("blocked_tasks", {})
        if not isinstance(blocked, dict):
            blocked = a["blocked_tasks"] = {}
        now = time.time(); baru = 0
        for tid in tids:
            if tid is None:
                continue
            if _num(blocked.get(str(tid))) <= now:
                blocked[str(tid)] = now + BLOCKED_TASK_TTL
                baru += 1
        if baru:
            self.store.save()
        return baru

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
        self._prune_claimed(a, now)
        larang = set(a.get("queue") or [])
        larang |= {self._id_asli(k) for k, exp in
                   (a.get("blocked_tasks") or {}).items()
                   if _num(exp) > now}
        if a.get("pending_task"):
            larang.add(a["pending_task"]["row"].get("id"))
        with self.lock:
            larang |= {tid for tid, nama in self.task_inflight.items()
                       if nama != a["nama"]}
            cache = self.penuh_cache.get(a["nama"], {})
            larang |= {tid for tid, exp in cache.items() if exp > now}
        for lain in self.store.accounts:
            if lain["nama"] != a["nama"]:
                self._prune_claimed(lain, now)
                larang |= set(lain.get("queue") or [])
                larang |= set(lain.get("claimed") or [])
                larang |= {self._id_asli(k) for k, exp in
                           (lain.get("blocked_tasks") or {}).items()
                           if _num(exp) > now}
                if lain.get("pending_task"):
                    larang.add(
                        lain["pending_task"]["row"].get("id"))
        return larang

    @staticmethod
    def _id_asli(k):
        try:
            return int(k)
        except (TypeError, ValueError):
            return k

    def _ambil_tugas(self, a):
        """Claimable tasks: left > 500 only (Egi, 24 Des), minus
        forbidden ids. Pages deeper (up to 9) while fewer than 5
        clean tasks found; [] when nothing qualifies anywhere --
        caller rests (nunggu) instead of claiming penuh tasks."""
        # Suspend/feedback resting: never even fetch/claim tasks.
        if a.get("checkpoint_recheck_at") \
                or (a.get("feedback_until") or 0) > time.time() \
                or (a.get("please_wait_until") or 0) > time.time() \
                or a["nama"] in self.deleting:
            return []
        follow, like, gagal = [], [], None
        # Feedback recheck: offending action stays disabled for
        # the first attempt (best practices); only if no other
        # action task exists does the caller fall back below.
        # Offending action stays disabled until another action
        # proves the account alive (probe); then it may be tried
        # as the real per-action recheck.
        terlarang_aksi = (a.get("feedback_action")
                          if a.get("feedback_until")
                          and not a.get("feedback_probe_ok") else "")
        terlihat = set()
        for page in range(1, MAX_TASK_PAGE + 1):
            baru = 0
            for action, acc in (("follow", follow), ("like", like)):
                if action == terlarang_aksi:
                    continue
                try:
                    rows = self._ambil_rows(a, action, page)
                    for row in rows:
                        rid = row.get("id") if isinstance(
                            row, dict) else None
                        if rid is not None and rid not in terlihat:
                            terlihat.add(rid)
                            baru += 1
                    acc.extend(rows)
                except Exception as e:
                    gagal = gagal or e
            merged = merge_tasks(follow, like)
            # Like target invalid (username lama) yang BARU datang:
            # blokir id-nya persisten + saring di sini. Tanpa ini
            # worker menganggapnya progres, daftar diambil lagi
            # tanpa jeda 60s = busy loop API (review v4 Yus Jas).
            invalid = [t["row"].get("id") for t in merged
                       if t["action"] == "like"
                       and parse_like_target(t["row"]) is None]
            if invalid:
                self._block_tasks(a, invalid)
            larang = self._tugas_terlarang(a)
            bersih = [t for t in merged
                      if t["row"].get("id") not in larang
                      and left_ok(t["row"])
                      and not (t["action"] == "like"
                               and parse_like_target(t["row"])
                               is None)]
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
        fase = "pr"      # "ig" only around the IG action itself
        if gen is not None and self._berhenti(a, gen):
            return "berhenti", False
        if a["nama"] in self.deleting:
            return "berhenti", False
        # Parked while a task was pending: do NOT claim (/start)
        # or follow. Berhenti total sampai recheck/manual.
        if a.get("checkpoint_recheck_at"):
            a["_rt"]["info"] = (a.get("checkpoint_info")
                                or "AccountSuspended")
            return "suspend", False
        if (a.get("feedback_until") or 0) > time.time():
            a["_rt"]["info"] = (a.get("feedback_message")
                                or "FeedbackRequired")
            return "stop", False
        if (a.get("please_wait_until") or 0) > time.time():
            a["_rt"]["info"] = (a.get("please_wait_info")
                                or "PleaseWaitFewMinutes")
            return "please_wait", False
        guard = self._proxy_guard()
        if guard:
            a["_rt"]["info"] = guard
            return "stop", False
        canary, _ = self._canary_aktif()
        if (self._circuit_until() > time.time() or
                (canary and canary != a["nama"])) and \
                not a.pop("_canary", False):
            a["_rt"]["info"] = "circuit breaker fleet istirahat"
            return "circuit", False
        if self._attempt_wait(a):
            a["_rt"]["info"] = "budget attempt IG habis, istirahat"
            return "attempt_cap", False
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
                return "berhenti", False
            # Stop/park check tepat sebelum claim /start.
            if gen is not None and self._berhenti(a, gen):
                return "berhenti", False
            if a.get("checkpoint_recheck_at") \
                    or (a.get("feedback_until") or 0) > time.time() \
                    or (a.get("please_wait_until") or 0) \
                    > time.time():
                return "suspend", False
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
                    if "IG_ACCOUNT_GONE" in a["_rt"]["info"]:
                        return "suspend", False
                    return "macet", False
            a["_rt"]["cooldown_count"] = 0
            with self.store.lock:
                if tid not in a.setdefault("claimed", []):
                    a["claimed"].append(tid)
                meta = a.setdefault("claimed_meta", {})
                if str(tid) not in meta:
                    meta[str(tid)] = {
                        "claimed_at": time.time(), "target": target,
                        "action": tugas["action"], "attempt": 0}
            self.store.save()
            # Stop/park check tepat sebelum aksi tulis IG.
            if gen is not None and self._berhenti(a, gen):
                return "berhenti", False
            if a.get("checkpoint_recheck_at") \
                    or (a.get("feedback_until") or 0) > time.time() \
                    or (a.get("please_wait_until") or 0) \
                    > time.time():
                return "suspend", False
            fase = "ig"
            self._catat_attempt(a)   # budget: gagal pun dihitung
            with self._exec_lock(a["nama"]):
                fr = ig.do_action(tugas["action"], target, a,
                                  proxy=self.proxy_url_for(a))
            fase = "pr"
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
                # Exception type wins: FeedbackRequired is never
                # Suspend just because ig.py said "suspend" from
                # the "temporarily blocked" wording.
                if is_feedback(gabungan) and \
                        not is_checkpoint(gabungan):
                    return "stop", False
                if is_login_required(gabungan):
                    return "sesi_mati", False
                if is_please_wait(gabungan):
                    return "please_wait", False
                if is_rate_limit(gabungan) and \
                        not is_checkpoint(gabungan):
                    return "rate_limit", False
                if "IG_ACCOUNT_GONE" in gabungan:
                    return "suspend", False
                if perlu_ganti_ip(fr.get("info")) and \
                        not is_checkpoint(gabungan):
                    return "ganti_ip", False
                if fr.get("status") == "suspend" \
                        or is_checkpoint(gabungan):
                    return "suspend", False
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
            # Rotasi IP hanya error terbukti dari IG/proxy; error
            # pr.social (/start, api-check, profile) tidak pernah.
            if not executed and fase == "ig" and \
                    is_rate_limit(a["_rt"]["info"]) and \
                    not is_checkpoint(a["_rt"]["info"]):
                return "rate_limit", False
            if not executed and fase == "ig" and \
                    perlu_ganti_ip(a["_rt"]["info"]):
                return "ganti_ip", False
            if not executed and is_login_required(a["_rt"]["info"]):
                return "sesi_mati", False
            if not executed and is_please_wait(a["_rt"]["info"]):
                return "please_wait", False
            return "macet", executed
        finally:
            with self.lock:
                if self.task_inflight.get(tid) == a["nama"]:
                    del self.task_inflight[tid]

    def _rotasi_boleh(self, a):
        hari = datetime.date.today().isoformat()
        if a.get("proxy_rotasi_day") != hari:
            a["proxy_rotasi_day"] = hari
            a["proxy_rotasi_count"] = 0
        return int(a.get("proxy_rotasi_count") or 0) \
            < MAX_ROTASI_IP_HARI

    def _rotasi_ip_otomatis(self, a, gen, percobaan):
        """429/koneksi gagal IG: bump proxy salt (IP baru), tunggu
        5-10 menit, caller retry tugas yang sama. Batas per tugas
        + per hari. False = stop saat menunggu."""
        rt = a["_rt"]
        sebab = ("429" if re.search(r"429|Throttled|RateLimit|"
                                    r"Too Many", rt.get("info", ""),
                                    re.IGNORECASE)
                 else "koneksi gagal")
        a["proxy_rotasi_count"] = int(
            a.get("proxy_rotasi_count") or 0) + 1
        if self.proxy_url_for(a):
            a["proxy_salt"] = _salt(a.get("proxy_salt")) + 1
            a["proxy_ip"] = ""  # IP lama tidak berlaku lagi (v9)
            self.store.save()
            pesan = (f"[{a['nama']}] {sebab}, ganti IP otomatis "
                     f"(generasi {a['proxy_salt']}), retry "
                     f"{percobaan}/{MAX_ROTASI_IP}")
        else:
            pesan = (f"[{a['nama']}] {sebab}, proxy mati, retry "
                     f"tanpa ganti IP {percobaan}/{MAX_ROTASI_IP}")
        self.notify(pesan)
        tunggu = 300 + self.rnd.randint(0, 300)
        rt.update(status="jeda", info=pesan.split("] ", 1)[-1],
                  jeda_sampai=time.time() + tunggu)
        return self._sleep(tunggu, a, gen)

    def _jalan(self, a, gen):
        rt = a["_rt"]
        sem = self.sem     # local: release the object we acquired,
        # even if a later start swapped self.sem for a new one
        while not sem.acquire(timeout=0.5):
            if self._berhenti(a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          jeda_sampai=0)
                return
        try:
            self._jalan_isi(a, gen)
        finally:
            sem.release()

    def _status_berhenti(self, a, gen):
        if a["nama"] in self.restart_akun:
            return "antri"       # GANTI IP restart, bukan dimatikan
        if not a.get("enabled", True) or \
                self._stop_event(a["nama"]).is_set():
            return "dimatikan"
        return "antri"

    def _jalan_isi(self, a, gen):
        rt = a["_rt"]
        if any(0 < _num(a.get(k)) <= time.time() for k in (
                "checkpoint_recheck_at", "feedback_until",
                "please_wait_until")):
            # This run IS the recheck attempt (however it was
            # started): stamp it so a macet exit cannot be
            # retried by the recheck loop inside the guard.
            a["recheck_attempt_at"] = time.time()
            self.store.save()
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
        if due:   # manual-only, due lewat pun tidak auto-jalan
            # Still resting from checkpoint (e.g. after update):
            # suspend: tidak ada auto-recheck write.
            rt.update(status="SUSPEND", target="-",
                      info=(a.get("checkpoint_info", "")
                            + " | suspend: istirahat 48 jam, "
                              "tanpa auto-recheck"),
                      jeda_sampai=due)
            return
        pw_due = a.get("please_wait_until") or 0
        if pw_due > time.time():
            rt.update(status="COOLDOWN", target="-",
                      info=((a.get("please_wait_info") or "")
                            + " | please wait: istirahat, "
                              "recheck otomatis"),
                      jeda_sampai=pw_due)
            return
        guard = self._proxy_guard()
        if guard:
            rt.update(status="STOP", target="-", info=guard,
                      jeda_sampai=0)
            self.notify(f"[{a['nama']}] {guard}")
            return
        canary, canary_until = self._canary_aktif()
        if (self._circuit_until() > time.time() or
                (canary and canary != a["nama"])) and \
                not a.get("_canary"):
            rt.update(status="COOLDOWN", target="-",
                      info="circuit breaker fleet istirahat",
                      jeda_sampai=max(self._circuit_until(),
                                      canary_until))
            return
        if True:
            jeda = self.rnd.randint(STAGGER_MIN, STAGGER_MAX)
            rt.update(status="jeda", jeda_sampai=time.time() + jeda)
            if not self._sleep(jeda, a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          jeda_sampai=0)
                return
            rt.update(status="login", jeda_sampai=0)
            self.refresh_proxy_ip(a)  # cache IP card (v9)
            sesi = {}
            for percobaan in range(MAX_ROTASI_IP + 1):
                sesi = ig.check_account(a, proxy=self.proxy_url_for(a))
                if sesi.get("settings"):
                    a["settings"] = sesi["settings"]
                if sesi.get("status") != "macet" \
                        or not perlu_ganti_ip(sesi.get("info")) \
                        or percobaan >= MAX_ROTASI_IP \
                        or not self._rotasi_boleh(a):
                    break
                rt["info"] = sesi.get("info", "")
                if not self._rotasi_ip_otomatis(a, gen, percobaan + 1):
                    rt.update(status=self._status_berhenti(a, gen),
                              jeda_sampai=0)
                    return
                rt.update(status="login", jeda_sampai=0)
            gabungan = (str(sesi.get("info") or "") + " "
                        + str(sesi.get("feedback_message") or ""))
            # Exception type wins over ig.py's suspend label and
            # over message phrasing (FeedbackRequired first).
            if is_feedback(gabungan) and not is_checkpoint(gabungan):
                self._tandai_feedback(
                    a, sesi.get("info", ""),
                    message=sesi.get("feedback_message", ""))
                return
            if is_login_required(gabungan) or \
                    sesi.get("status") == "mati":
                self._tandai_sesi_mati(a, sesi.get("info", ""))
                return
            if is_please_wait(gabungan):
                self._tandai_please_wait(a, sesi.get("info", ""))
                return
            if sesi.get("status") == "suspend" or \
                    is_checkpoint(gabungan):
                self._tandai_checkpoint(
                    a, sesi.get("info") or "AccountSuspended")
                return
            if is_rate_limit(gabungan) and \
                    not is_checkpoint(gabungan):
                self._tandai_rate_limit(a, sesi.get("info", ""))
                return
            if sesi.get("status") == "macet":
                # Parked record (if any) stays: a macet recheck is
                # not proof of recovery, retry after the guard.
                rt.update(status="macet", info=sesi.get("info", ""))
                self.notify(f"[{a['nama']}] cek sesi macet: "
                            f"{sesi.get('info', '')[:160]}")
                return
            if sesi.get("status") != "aktif":
                self._tandai_sesi_mati(a, sesi.get("info", ""))
                return
            a["sesi_mati"] = False
            # account_info sukses TIDAK menghapus catatan
            # Suspend/Feedback/PleaseWait: hanya aksi tulis IG
            # yang terverifikasi sukses yang membersihkannya.
            self.store.save()
            self.show_profile(a)
            s = self.store.settings
            # Persisted pending survives Jalankan Ulang/GANTI IP/
            # restart: finish it before any new claim.
            tersimpan = self._prune_claimed(a)
            pending = ({"row": tersimpan["row"],
                        "action": tersimpan["action"]}
                       if tersimpan else None)
            pending_attempt = tersimpan["attempt"] if tersimpan else 0
            pending_cooldown = (tersimpan["cooldown_attempt"]
                                if tersimpan else 0)
            pending_next = tersimpan["next_retry_at"] if tersimpan else 0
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
                    if is_feedback(gab2) and \
                            not is_checkpoint(gab2):
                        self._tandai_feedback(
                            a, sesi2.get("info", ""),
                            message=sesi2.get(
                                "feedback_message", ""))
                        return
                    if is_login_required(gab2) or \
                            sesi2.get("status") == "mati":
                        self._tandai_sesi_mati(
                            a, sesi2.get("info", ""))
                        return
                    if is_please_wait(gab2):
                        self._tandai_please_wait(
                            a, sesi2.get("info", ""))
                        return
                    if sesi2.get("status") == "suspend" \
                            or is_checkpoint(gab2):
                        self._tandai_checkpoint(
                            a, sesi2.get("info")
                            or "AccountSuspended")
                        return
                    if is_rate_limit(gab2) and \
                            not is_checkpoint(gab2):
                        self._tandai_rate_limit(
                            a, sesi2.get("info", ""))
                        return
                    if sesi2.get("status") != "aktif":
                        # Network: jangan claim dulu.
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
                canary, canary_until = self._canary_aktif()
                if (self._circuit_until() > time.time() or
                        (canary and canary != a["nama"])) and \
                        not a.get("_canary"):
                    rt.update(status="COOLDOWN", target="-",
                              info="circuit breaker fleet "
                                   "istirahat",
                              jeda_sampai=max(
                                  self._circuit_until(),
                                  canary_until))
                    return
                tunggu_attempt = self._attempt_wait(a)
                if tunggu_attempt:
                    rt.update(status="cap jam",
                              info="budget attempt IG habis "
                                   "(3/jam, 30/hari, fleet 9/jam)",
                              jeda_sampai=time.time()
                              + tunggu_attempt)
                    if not self._sleep(min(30, tunggu_attempt),
                                       a, gen):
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
                if pending and pending_next > time.time():
                    sisa = pending_next - time.time()
                    rt.update(status="macet",
                              info="retry tugas pending sesudah "
                                   f"backoff {int(sisa)}s",
                              jeda_sampai=pending_next)
                    if not self._sleep(min(30, sisa), a, gen):
                        break
                    continue
                try:
                    # Claim ONE, execute ONE: a claimed-but-unfinished
                    # task is retried first; never claim the next
                    # task while one is still pending (live bug:
                    # 3 targets claimed, only the 3rd followed).
                    if pending and a.get("feedback_until") and \
                            a.get("feedback_action") == \
                            pending["action"] and \
                            not a.get("feedback_probe_ok"):
                        # Pending is the offending action: probe
                        # with another action first if one exists;
                        # otherwise pending itself is the recheck.
                        lain = [t for t in self._ambil_tugas(a)
                                if t["action"] !=
                                a.get("feedback_action")]
                        tasks = lain[:1] if lain else [pending]
                    else:
                        tasks = [pending] if pending \
                            else self._ambil_tugas(a)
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
                            # Target invalid (username lama):
                            # jangan retry selamanya / macet
                            # permanen. Parkir tugas + bersihkan
                            # pending/claim, lanjut tugas lain.
                            rt["info"] = (
                                "like target tidak valid "
                                f"label={row.get('label')} "
                                f"target={row.get('target')}, "
                                "tugas diparkir")
                            # Pending maupun baru: id selalu
                            # diblokir persisten, bukan cuma
                            # pending (busy loop review v4).
                            self._block_tasks(a, [row.get("id")])
                            if pending and pending["row"].get(
                                    "id") == row.get("id"):
                                self._clear_pending(
                                    a, row.get("id"), block=True)
                                pending = None
                                pending_attempt = 0
                                pending_cooldown = 0
                                pending_next = 0
                                rotasi = 0
                                self.store.save()
                                self.notify(
                                    f"[{a['nama']}] pending like "
                                    f"{row.get('id')} target "
                                    "invalid, diparkir permanen")
                            progres = True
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
                        if pending and pending["row"].get("id") == \
                                row.get("id"):
                            self._clear_pending(a, row.get("id"))
                            self.store.save()
                        pending = None
                        pending_attempt = pending_cooldown = 0
                        pending_next = 0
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
                        pending_cooldown += 1
                        tunggu = rt.get("cooldown_wait") or \
                            s["jeda_menit"] * 60
                        if pending_cooldown >= PENDING_MAX_COOLDOWN:
                            self._clear_pending(
                                a, row.get("id"), block=True)
                            pending = None
                            pending_attempt = pending_cooldown = 0
                            pending_next = 0
                            rotasi = 0
                            rt.update(
                                status="macet",
                                info="tugas diparkir: cooldown "
                                     "pr.social berulang",
                                jeda_sampai=time.time() + tunggu)
                            self.store.save()
                            self.notify(
                                f"[{a['nama']}] tugas {row.get('id')} "
                                "diparkir permanen (cooldown "
                                "berulang), claim dibersihkan")
                        else:
                            pending_next = time.time() + tunggu
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown, pending_next)
                            rt.update(status="cooldown",
                                      jeda_sampai=pending_next)
                        progres = True   # no extra nunggu sleep
                        self._sleep(tunggu, a, gen)
                        break
                    if hasil == "rate_limit" and not executed:
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
                        self._tandai_rate_limit(a, rt["info"])
                        return
                    if hasil in ("circuit", "attempt_cap") \
                            and not executed:
                        pending = tugas
                        pending_next = time.time() + 300
                        self._set_pending(
                            a, tugas, target, pending_attempt,
                            pending_cooldown, pending_next)
                        rt.update(status="COOLDOWN", target="-",
                                  jeda_sampai=pending_next)
                        progres = True
                        self._sleep(300, a, gen)
                        break
                    if hasil == "ganti_ip" and (
                            a.get("checkpoint_recheck_at")
                            or a.get("feedback_until")
                            or a.get("please_wait_until")):
                        hasil = "macet"   # recheck parkir: 1x saja
                    if hasil == "ganti_ip" and rotasi < MAX_ROTASI_IP \
                            and self._rotasi_boleh(a):
                        # 429/koneksi IG: IP baru otomatis, retry
                        # tugas yang sama (pending persisten).
                        rotasi += 1
                        pending = tugas
                        pending_next = 0
                        self._set_pending(
                            a, tugas, target, pending_attempt,
                            pending_cooldown)
                        progres = True
                        if not self._rotasi_ip_otomatis(a, gen, rotasi):
                            break
                        break
                    if hasil == "ganti_ip":
                        hasil = "macet"   # rotasi habis: macet biasa
                    gabungan = (str(rt.get("info") or "") + " "
                                + str(rt.get("feedback_message")
                                      or ""))
                    if hasil == "berhenti" and not executed:
                        if row.get("id") in a.get("claimed", []):
                            pending = tugas
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown, pending_next)
                        progres = True
                        break
                    if hasil == "sesi_mati" and not executed:
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
                        self._tandai_sesi_mati(a, rt["info"])
                        return
                    if hasil == "please_wait" and not executed:
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
                        if (a.get("please_wait_until") or 0) \
                                <= time.time():
                            self._tandai_please_wait(a, rt["info"])
                        else:
                            rt.update(status="COOLDOWN", target="-",
                                      jeda_sampai=a[
                                          "please_wait_until"])
                        return
                    if hasil in ("stop", "macet", "suspend") \
                            and not executed \
                            and is_feedback(gabungan) \
                            and not is_checkpoint(gabungan):
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
                        if (a.get("feedback_until") or 0) \
                                <= time.time():
                            self._tandai_feedback(
                                a, rt["info"],
                                action=tugas["action"],
                                message=rt.get(
                                    "feedback_message", ""))
                        else:
                            rt.update(status="FEEDBACK", target="-",
                                      jeda_sampai=a["feedback_until"])
                        return
                    if hasil == "suspend" and not executed:
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
                        if (a.get("checkpoint_recheck_at") or 0) \
                                <= time.time():
                            self._tandai_checkpoint(a, rt["info"])
                        else:
                            rt.update(
                                status="SUSPEND", target="-",
                                jeda_sampai=a[
                                    "checkpoint_recheck_at"])
                        return
                    if hasil == "stop" and is_checkpoint(gabungan):
                        self._tandai_checkpoint(a, rt["info"])
                        return
                    if hasil == "stop":
                        if row.get("id") in a.get("claimed", []):
                            self._set_pending(
                                a, tugas, target, pending_attempt,
                                pending_cooldown)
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
                        # Claimed task: retry THIS task with
                        # exponential backoff, capped; then park
                        # it permanently and clear the claim so
                        # other accounts are not locked forever.
                        rt["macet_count"] += 1
                        if rt["macet_count"] in (3, 10, 30):
                            self.notify(
                                f"[{a['nama']}] macet {rt['macet_count']}x: "
                                f"{rt['info'][:160]}")
                        if row.get("id") in a.get("claimed", []):
                            pending_attempt += 1
                            tunggu = min(
                                900, 60 * 2 ** (pending_attempt - 1))
                            if pending_attempt >= PENDING_MAX_ATTEMPT:
                                self._clear_pending(
                                    a, row.get("id"), block=True)
                                pending = None
                                pending_attempt = pending_cooldown = 0
                                pending_next = 0
                                rotasi = 0
                                rt.update(
                                    status="macet",
                                    jeda_sampai=time.time() + tunggu)
                                self.store.save()
                                self.notify(
                                    f"[{a['nama']}] tugas "
                                    f"{row.get('id')} diparkir "
                                    f"permanen sesudah "
                                    f"{PENDING_MAX_ATTEMPT}x macet, "
                                    "claim dibersihkan")
                            else:
                                pending = tugas
                                pending_next = time.time() + tunggu
                                self._set_pending(
                                    a, tugas, target,
                                    pending_attempt,
                                    pending_cooldown, pending_next)
                                rt.update(status="macet",
                                          jeda_sampai=pending_next)
                        else:
                            if pending and pending["row"].get(
                                    "id") == row.get("id"):
                                self._clear_pending(a, row.get("id"))
                                self.store.save()
                            pending = None
                            pending_attempt = pending_cooldown = 0
                            pending_next = 0
                            tunggu = 60
                            rt.update(status="macet",
                                      jeda_sampai=time.time() + 60)
                        if a.get("checkpoint_recheck_at") or \
                                a.get("feedback_until") or \
                                a.get("please_wait_until"):
                            # Recheck parkir macet: catatan tetap,
                            # worker keluar, recheck berikutnya
                            # sesudah guard 1 jam. Bukan retry
                            # beruntun di worker yang sama.
                            rt.update(
                                status=("SUSPEND" if a.get(
                                    "checkpoint_recheck_at") else
                                    "FEEDBACK" if a.get(
                                        "feedback_until")
                                    else "COOLDOWN"),
                                target="-",
                                jeda_sampai=max(
                                    _num(a.get(
                                        "checkpoint_recheck_at")),
                                    _num(a.get("feedback_until")),
                                    _num(a.get(
                                        "please_wait_until")),
                                    time.time()
                                    + RECHECK_ATTEMPT_GUARD))
                            return
                        progres = True
                        self._sleep(tunggu, a, gen)
                        break
                    # IG action succeeded (hasil ok/queued, or macet
                    # in api-check after execution): record NOW so
                    # progress x/240 and Q move immediately, then
                    # full jeda below before any next task.
                    rt["macet_count"] = 0
                    # Aksi tulis terverifikasi sukses: satu-satunya
                    # yang boleh menghapus catatan Suspend /
                    # PleaseWait. Feedback per-action: hanya aksi
                    # yang kena feedback yang membersihkannya;
                    # aksi lain sukses = probe lolos saja.
                    if a.get("checkpoint_recheck_at"):
                        a["checkpoint_info"] = ""
                        a["checkpoint_since"] = 0
                        a["checkpoint_recheck_at"] = 0
                        self.notify(
                            f"[{a['nama']}] suspend selesai, "
                            "balik ke tab Akun dan jalan lagi")
                    if a.get("please_wait_until"):
                        a["please_wait_info"] = ""
                        a["please_wait_until"] = 0
                        a["please_wait_count"] = 0
                        self.notify(
                            f"[{a['nama']}] please-wait selesai, "
                            "jalan lagi")
                    if a.get("feedback_until"):
                        if not a.get("feedback_action") or \
                                a["feedback_action"] == \
                                tugas["action"]:
                            self._bersihkan_feedback(a)
                            self.notify(
                                f"[{a['nama']}] feedback selesai, "
                                "balik ke tab Akun dan jalan lagi")
                        else:
                            a["feedback_probe_ok"] = True
                            self.notify(
                                f"[{a['nama']}] probe "
                                f"{tugas['action']} lolos; feedback "
                                f"{a['feedback_action']} tetap "
                                "dicatat sampai aksi itu sukses")
                    if pending and pending["row"].get("id") == \
                            row.get("id"):
                        pending = None
                        pending_attempt = pending_cooldown = 0
                        pending_next = 0
                        rotasi = 0
                    self._clear_pending(a, row.get("id"))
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
    def _sem_baru(self):
        """Fresh semaphore only when no worker is alive; swapping
        it under live workers would let the parallel cap leak."""
        if not any(t.is_alive() for t in self.threads.values()):
            self.sem = threading.Semaphore(min(
                PARALEL_MAX,
                max(1, int(_num(self.store.settings.get("paralel"),
                                1)) or 1)))

    def _canonical(self, nama):
        """Stored account name for any capitalisation, else the
        name as given. Worker/thread/deleting keys are canonical;
        guarding 'Save1' must stop the 'save1' worker."""
        a = self.store.find(nama)
        return a["nama"] if a is not None else (nama or "")

    def _stop_workers_for(self, names, timeout=95):
        """Mark deleting/replacing (canonical names, fresh
        ownership token each), stop those workers, block new
        task/WD work, and wait for the threads to actually exit.
        Raises TimeoutError (accounts stay blocked, watcher
        releases only ITS token) instead of deleting/replacing
        under a live worker. Returns {nama: token}."""
        names = list(dict.fromkeys(
            self._canonical(n) for n in names if n))
        if not names:
            return {}
        tokens = {}
        with self.lock:
            for nama in names:
                token = uuid.uuid4().hex
                tokens[nama] = token
                self._deleting_tokens[nama] = token
                self.deleting.add(nama)
                self.restart_akun.discard(nama)
                self._stop_event(nama).set()
            threads = [self.threads[n] for n in names
                       if n in self.threads]
        akhir = time.time() + timeout
        for t in threads:
            if t is threading.current_thread():
                continue
            t.join(max(0, akhir - time.time()))
        hidup = [n for n in names
                 if self.threads.get(n) is not None
                 and self.threads[n].is_alive()
                 and self.threads[n] is not threading.current_thread()]
        if hidup:
            # Jangan macet permanen di deleting: watcher daemon
            # menunggu worker benar-benar keluar, lalu melepas
            # blokir token-nya saja. Token/generation: watcher
            # lama tidak boleh melepas blokir replace yang lebih
            # baru buat akun yang sama.
            for n in hidup:
                self._watch_deleting(n, tokens[n],
                                     self.threads.get(n))
            raise TimeoutError(
                "worker belum berhenti buat " + ", ".join(hidup)
                + "; hapus/import dibatalkan, akun terblokir "
                  "sementara dan otomatis dilepas begitu worker "
                  "keluar, coba lagi sebentar")
        with self.lock:
            for nama in names:
                self.aktif.pop(nama, None)
                self.threads.pop(nama, None)
                for tid in [t for t, n in self.task_inflight.items()
                            if n == nama]:
                    del self.task_inflight[tid]
        return tokens

    @contextlib.contextmanager
    def _replace_locks_for(self, names):
        """All-or-nothing non-blocking mutex, one per canonical
        account, shared by replace/delete/import so two tabs
        (or dashboard+Telegram) cannot race the same account.
        Busy = TimeoutError, nothing touched."""
        canon = sorted({self._canonical(n) for n in names if n},
                       key=str.lower)
        locks = []
        try:
            for nama in canon:
                with self.lock:
                    lock = self._replace_locks.setdefault(
                        nama, threading.Lock())
                if not lock.acquire(blocking=False):
                    raise TimeoutError(
                        f"akun {nama} lagi diganti/dihapus/"
                        "diimport di tab lain, tunggu selesai "
                        "lalu coba lagi")
                locks.append(lock)
            yield
        finally:
            for lock in reversed(locks):
                lock.release()

    @contextlib.contextmanager
    def replace_guard(self, nama):
        """Stop worker akun + tunggu keluar, blokir kerja baru
        selama sesi/cookie diganti, lepas blokir sesudahnya.
        Satu replace per akun (mutex kepemilikan): replace/
        hapus/import bersamaan dari dua tab = yang kedua ditolak
        bersih, bukan balapan. TimeoutError: replace batal,
        watcher melepas blokir token-nya begitu worker keluar."""
        nama = self._canonical(nama)
        with self._replace_locks_for([nama]):
            # TimeoutError from _stop_workers_for: worker masih
            # hidup, blokir deleting TETAP (watcher melepas
            # dengan tokennya saat worker keluar). JANGAN
            # _forget di jalur timeout -- itu blocker v3.
            tokens = self._stop_workers_for([nama])
            try:
                yield
            finally:
                self._forget_account(nama, tokens.get(nama))

    def _watch_deleting(self, nama, token, thread):
        def tunggu():
            if thread is not None:
                thread.join()
            # Release only if this token still owns the block
            # and no newer worker is alive for the account.
            cur = self.threads.get(nama)
            if cur is None or not cur.is_alive() \
                    or cur is thread:
                self._forget_account(nama, token)
        threading.Thread(target=tunggu, daemon=True).start()

    def _forget_account(self, nama, token=None):
        nama = self._canonical(nama)
        with self.lock:
            if token is None or \
                    self._deleting_tokens.get(nama) != token:
                # Token wajib: lepas tanpa token bisa melepas
                # blokir operasi lain yang lebih baru (v3).
                return
            self._deleting_tokens.pop(nama, None)
            self.deleting.discard(nama)
            self.restart_akun.discard(nama)
            self.aktif.pop(nama, None)
            self.threads.pop(nama, None)
            self._stop_event(nama).clear()
            if not self.aktif and not self._ada_recheck_terjadwal():
                self.running = False

    def delete_account(self, nama):
        """Stop the worker and wait, only then remove + save.
        Timeout/save failure = clean message, account restored
        in memory, deleting block released by token/watcher."""
        a = self.store.find(nama)
        if a is None:
            return "Akun tidak ada."
        nama = a["nama"]
        idx = list(self.store.accounts).index(a)
        try:
            with self._replace_locks_for([nama]):
                tokens = self._stop_workers_for([nama])
                try:
                    # Bypass AccountList.remove (mutex/token
                    # sudah dipegang di sini, jangan dobel).
                    list.remove(self.store.accounts, a)
                    try:
                        self.store.save()
                    except Exception as e:
                        with self.store.lock:
                            if self.store.find(nama) is None:
                                self.store.accounts.insert(
                                    min(idx, len(
                                        self.store.accounts)), a)
                        return (f"GAGAL hapus {nama}: simpan "
                                f"gagal ({type(e).__name__}), "
                                "akun dipertahankan.")
                finally:
                    self._forget_account(nama, tokens.get(nama))
        except TimeoutError as e:
            return f"GAGAL hapus {nama}: {e}"
        if self.store.settings.get("canary_nama") == nama:
            self.store.settings["canary_nama"] = ""
            self.store.settings["canary_until"] = 0
            self.store.save()
        return f"Akun {nama} dihapus."

    def _submit(self, a):
        """Start one worker. Caller holds lock, running=True.
        Never two live workers for one account: a lingering worker
        from a previous run (global stop/start race) blocks submit
        until it actually exits."""
        if a["nama"] in self.deleting:
            return False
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
            guard = self._proxy_guard()
            if guard:
                return guard
            self._evaluasi_circuit()
            canary, _ = self._canary_aktif()
            if canary:
                return (f"Observasi canary {canary} masih jalan "
                        "(24 jam): fleet ditahan, akun lain "
                        "tidak boleh jalan dulu.")
            if self._circuit_until() > time.time():
                return ("Circuit breaker aktif: fleet istirahat "
                        "sampai cooldown selesai. COBA LAGI "
                        "COBA LAGI manual per akun tetap boleh.")
            if not self.running:
                self.generation += 1     # invalidate lingering workers
                self._sem_baru()
            siap = [a for a in self.store.accounts
                    if account_state(a) == "LENGKAP"
                    and a.get("enabled", True)
                    and a["nama"] not in self.deleting
                    and not (a.get("feedback_until") or 0)
                    > time.time()
                    and not a.get("checkpoint_recheck_at")
                    and not (a.get("please_wait_until") or 0)
                    > time.time()
                    and self.aktif.get(a["nama"]) != self.generation]
            fb_rest = [a for a in self.store.accounts
                       if a.get("enabled", True)
                       and (a.get("feedback_until") or 0)
                       > time.time()]
            susp_rest = [a for a in self.store.accounts
                         if a.get("enabled", True)
                         and a.get("checkpoint_recheck_at")]
            mati = [a for a in self.store.accounts
                    if account_state(a) == "LENGKAP"
                    and not a.get("enabled", True)]
            istirahat = fb_rest + susp_rest + [
                a for a in self.store.accounts
                if a.get("enabled", True)
                and (a.get("please_wait_until") or 0) > time.time()]
            if not self.running and not siap and istirahat:
                # Only parked accounts: engine stays running so
                # the auto-recheck can fire after cooldown.
                self.stop_flag.clear()
                self.running = True
                self.store.settings["was_running"] = True
                self.store.save()
                return (f"{len(istirahat)} akun lagi istirahat "
                        "Feedback/Suspend/cooldown, recheck "
                        "otomatis sesudahnya. Tidak ada yang "
                        "dipaksa jalan sekarang.")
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
                        "istirahat 48 jam tanpa auto-recheck.")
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
            if a["nama"] in self.deleting:
                return f"{a['nama']} lagi dihapus/diganti."
            guard = self._proxy_guard()
            if guard:
                return guard
            self._evaluasi_circuit()
            canary, _ = self._canary_aktif()
            if canary and canary != a["nama"]:
                return (f"Observasi canary {canary} masih jalan "
                        "(24 jam): COBA LAGI akun lain ditolak "
                        "sampai observasi selesai.")
            if self._circuit_until() > time.time() and not _recheck:
                # v10: COBA LAGI manual boleh jalan meski circuit
                # aktif, tanpa kunci canary 24 jam. Bypass hanya
                # akun ini; JALANKAN massal tetap ditahan circuit.
                a["_canary"] = True
                self.store.settings["canary_nama"] = ""
                self.store.settings["canary_until"] = 0
            a["enabled"] = True
            if not _recheck:
                # Manual COBA LAGI overrides the freeze (Egi's
                # call). Auto-recheck must NOT clear any parked
                # record before a successful IG write action.
                self._clear_park(a)
                a["recheck_attempt_at"] = 0
            rt = a["_rt"]
            if rt.get("status") in ("STOP", "ERROR", "macet",
                                    "dimatikan", "SESI MATI",
                                    "FEEDBACK", "SUSPEND",
                                    "COOLDOWN"):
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
                self._sem_baru()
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
            guard = self._proxy_guard()
            if guard:
                return guard
            self._evaluasi_circuit()
            canary, _ = self._canary_aktif()
            if canary:
                return (f"Observasi canary {canary} masih jalan "
                        "(24 jam): Jalankan Ulang ditahan.")
            if self._circuit_until() > time.time():
                return ("Circuit breaker aktif, Jalankan Ulang "
                        "massal ditahan. COBA LAGI manual 1 akun "
                        "per akun tetap boleh.")
            now = time.time()
            target, dilewati = [], 0
            for a in list(self.store.accounts):
                if not a.get("enabled", True) \
                        or account_state(a) != "LENGKAP" \
                        or a["nama"] in self.deleting:
                    continue
                if (a.get("feedback_until") or 0) > now \
                        or a.get("checkpoint_recheck_at") \
                        or (a.get("please_wait_until") or 0) > now:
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
                elif a.get("pending_task") and not hidup:
                    # Pending persisten belum selesai tapi worker
                    # mati: Jalankan Ulang menyelesaikannya dulu.
                    target.append(a)
            if not target:
                return ("Tidak ada akun macet/nunggu/belum jalan "
                        "buat dijalankan ulang. Yang jalan, jeda, "
                        "Feedback dan Suspend tidak diganggu.")
            if not self.running:
                self.generation += 1
                self._sem_baru()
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
            if not self.aktif and not self._ada_recheck_terjadwal():
                self.running = False
                self.store.settings["was_running"] = False
                self.store.save()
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
            if a["nama"] in self.deleting:
                return f"{a['nama']} lagi dihapus/diganti."
            if not proxy_url(self.store.settings, a["nama"],
                             a.get("proxy_salt", 0)):
                return ("Proxy lagi mati / belum lengkap, IP tidak "
                        "diganti. Nyalakan Proxy Instagram di Setting "
                        "dulu, lalu tekan GANTI IP lagi.")
            a["proxy_salt"] = _salt(a.get("proxy_salt")) + 1
            a["proxy_ip"] = ""  # IP lama tidak berlaku lagi (v9)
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
                        and a["nama"] not in self.deleting \
                        and account_state(a) == "LENGKAP" \
                        and a["nama"] not in self.aktif:
                    self._submit(a)
                if not self.aktif and \
                        not self._ada_recheck_terjadwal():
                    # Keep engine "running" while parked accounts
                    # rest (due or future), so recheck can fire.
                    self.running = False

    def stop(self):
        """Global STOP: all accounts stop. Per-account on/off
        choices are kept, so JALANKAN later resumes enabled only."""
        with self.lock:
            self._perlu_resume = False
            self.generation += 1
            self.restart_akun.clear()
            self.stop_flag.set()
            self.running = False
            self.store.settings["was_running"] = False
            self.store.save()
        return ("STOP semua akun. Berhenti setelah tugas berjalan "
                "selesai. Pilihan nyala/mati per akun tetap tersimpan.")

    def cek(self):
        if not hasattr(self, "_cek_lock"):
            self._cek_lock = threading.Lock()
        if not self._cek_lock.acquire(blocking=False):
            return "CEK lagi jalan, tunggu hasil yang itu dulu."
        def run():
            try:
                for a in list(self.store.accounts):
                    if account_state(a) != "LENGKAP" \
                            or a["nama"] in self.deleting:
                        continue
                    try:
                        sisa = []
                        for tid in list(a["queue"]):
                            try:
                                self._pace_submit(a)
                                c = self._post(
                                    a, f"/api/tasks/{tid}/api-check")
                            except Exception:
                                sisa.append(tid)   # unknown: simpan
                                continue
                            # Only a definitive found/approved
                            # drops the queue entry; queued and
                            # unknown/error responses keep it.
                            if c.get("found") or c.get("status") in (
                                    "approved", "done", "ok"):
                                continue
                            sisa.append(tid)
                        a["queue"] = sisa
                        a["queue_ts"] = {
                            str(t): (a.get("queue_ts") or {}).get(
                                str(t), time.time()) for t in sisa}
                        self.show_profile(a, True)
                    except Exception:
                        pass
                self.notify("CEK selesai.\n" + self.status_text())
            finally:
                self._cek_lock.release()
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
                    "FEEDBACK", "SUSPEND", "COOLDOWN")]
        tugas = sum(len([t for t in a["history"] if now - t < 86400])
                    for a in self.store.accounts)
        return ("LAPORAN Panel Tugas\n"
                f"Akun jalan: {len(jalan)}/{len(self.store.accounts)} - "
                f"tugas 24 jam: {tugas}\n"
                + self.status_text()
                + ("\nBermasalah: " + ", ".join(
                    f"{a['nama']} ({a['_rt']['status']})" for a in masalah)
                   if masalah else "\nBermasalah: tidak ada"))
