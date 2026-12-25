"""Panel Tugas account layer.

Adapted from the Android app (panel_py.py). Password/TOTP are used
in-memory only, never stored or logged.

Optional per-account sticky residential proxy (set_proxy) for IG
traffic when configured in dashboard Setting; pr.social stays direct.

Settings per instagrapi docs (Best Practices / Interactions) and the
proven Termux fix.py: delay_range [3, 8], locale id_ID, country ID,
country_code 62, timezone_offset 25200 (+7). An existing saved session
keeps its own device/uuids/app version untouched (set_settings as-is,
override_app_version stays False) - stable device + IP per account.

Status contract for engine (2026-12-25 debug report):
  action()/do_action() status:
    ok | feedback | please_wait | mati | suspend | stop | macet
  check_session()/check_account() status:
    aktif | feedback | please_wait | mati | suspend | macet
  login()/login_sessionid() errors keep {ok: False, error} and add
    status (same classification) + feedback_message.
  Engine MUST handle the distinct statuses before any generic
  checkpoint/feedback regex over info/feedback_message:
    feedback    -> Feedback tab/cooldown; never Suspend tab.
    please_wait -> cooldown/rest (PleaseWaitFewMinutes), not STOP,
                   not sesi mati, no immediate retry/claim.
    mati        -> sesi mati (LoginRequired/ClientLoginRequired),
                   login ulang; no retry/claim.
    suspend     -> explicit AccountSuspended/ChallengeRequired/
                   CheckpointRequired or structured challenge/
                   checkpoint/account_disabled signal only.
    stop        -> throttled/rate-limit (legacy; IP rotation may
                   apply per engine policy).
    macet       -> transient/target problem; retry same task later.
  FeedbackRequired is NEVER classified suspend from its message
  wording (e.g. "Your account has been temporarily blocked...");
  only a separate explicit structured suspend signal overrides it.
"""
import json
import re
import sys
import time
import traceback
import urllib.parse

# Legacy name kept for importers; classification is _classify_error()
# below, which gives feedback/please_wait/mati their own statuses
# instead of lumping everything into "stop".
STOP_EXCEPTIONS = (
    "FeedbackRequired",
    "PleaseWaitFewMinutes",
    "ChallengeRequired",
    "CheckpointRequired",
    "AccountSuspended",
    "LoginRequired",
    "ClientLoginRequired",
    "ClientThrottledError",
    "RateLimitError",
)

# Delay before the single follow/like verification retry.
VERIFY_RETRY_DELAY = 5


def _setup(cl):
    cl.delay_range = [3, 8]
    cl.set_locale("id_ID")
    cl.set_country("ID")
    cl.set_country_code(62)
    cl.set_timezone_offset(7 * 3600)


def _new_client():
    from instagrapi import Client

    # Real curl_cffi HTTP/2 when available (Android wheel, instagrapi
    # default private transport); requests only if construction fails.
    try:
        return Client()
    except Exception:
        return Client(private_transport="requests")


def _install_password_key_fix(cl):
    """instagrapi 2.x password_publickeys() reads the encryption key
    from headers of a PUBLIC qe/sync GET; from a VPS IP Instagram
    often answers without those headers -> int(None) TypeError.
    instagrapi 3.x moved this to the private launcher/sync call.
    Mirror that here: private first, public fallback, retry, and a
    clear error (with HTTP status) instead of int(None)."""
    def password_publickeys():
        last_status = None
        for attempt in range(3):
            headers = {}
            try:
                cl.sync_launcher(True)
                resp = getattr(cl, "last_response", None)
                if resp is not None:
                    last_status = resp.status_code
                    headers = resp.headers
            except Exception as e:  # noqa: BLE001
                resp = getattr(e, "response", None) or getattr(
                    cl, "last_response", None)
                if resp is not None:
                    last_status = getattr(resp, "status_code", None)
                    headers = getattr(resp, "headers", {}) or {}
            key_id = headers.get("ig-set-password-encryption-key-id")
            key = headers.get("ig-set-password-encryption-pub-key")
            if not key_id or not key:
                try:
                    resp = cl.public.get(
                        "https://i.instagram.com/api/v1/qe/sync/")
                    last_status = resp.status_code
                    key_id = resp.headers.get(
                        "ig-set-password-encryption-key-id")
                    key = resp.headers.get(
                        "ig-set-password-encryption-pub-key")
                except Exception:  # noqa: BLE001
                    pass
            if key_id and key:
                return int(key_id), key
            if attempt < 2:
                time.sleep(3 + attempt * 3)
        raise RuntimeError(
            "Instagram tidak memberi kunci enkripsi password "
            f"(HTTP {last_status}). Biasanya IP VPS kena rate-limit/"
            "challenge. Tunggu beberapa menit lalu coba lagi, jangan "
            "login beruntun.")
    cl.password_publickeys = password_publickeys


def _apply_device(cl, device):
    if device.get("uuids"):
        cl.set_uuids(device["uuids"])
    if device.get("device_settings"):
        cl.set_device(device["device_settings"])
        cl.set_user_agent()


def _client_from(settings_json, device_json, session_json,
                 proxy=None):
    """Client from saved pySettings; if empty but a sessionid exists
    (old Java-login / imported account), synthesize a settings dict
    from the stored session fields + per-account device profile."""
    device = json.loads(device_json) if device_json else {}
    settings = json.loads(settings_json) if settings_json else None
    if isinstance(settings, dict):
        # Imported/stored settings never carry their own proxy:
        # only the panel proxy argument below may set one.
        settings.pop("proxy", None)
    session = json.loads(session_json) if session_json else {}
    cl = _new_client()
    if settings:
        cl.set_settings(settings)
    elif session.get("sessionid"):
        uuids = dict(device.get("uuids") or {})
        uuids.setdefault("android_device_id", uuids.get("device_id", ""))
        synth = {
            "uuids": uuids,
            "mid": session.get("mid", ""),
            "ig_u_rur": session.get("ig_u_rur", ""),
            "ig_www_claim": session.get("ig_www_claim", ""),
            "authorization_data": {
                "sessionid": session.get("sessionid", ""),
                "ds_user_id": session.get("ds_user_id", ""),
            },
            "cookies": {
                "sessionid": session.get("sessionid", ""),
                "ds_user_id": session.get("ds_user_id", ""),
                "csrftoken": session.get("csrftoken", ""),
                "mid": session.get("mid", ""),
            },
            "device_settings": device.get("device_settings") or {},
        }
        if session.get("auth_token"):
            synth["authorization_data"]["auth_token"] = session["auth_token"]
        cl.set_settings(synth)
        # set_settings/init may rebuild UA from device_settings; if the
        # synthesized profile was empty, fall back to the Java profile.
        if not synth["device_settings"]:
            _apply_device(cl, device)
    else:
        _apply_device(cl, device)
    _setup(cl)
    if proxy:
        cl.set_proxy(proxy)
    _install_password_key_fix(cl)
    return cl


def _feedback_message(cl, exc=None):
    """instagrapi best practices: inspect
    client.last_json.get("feedback_message") on FeedbackRequired
    so the freeze/cooldown can use Instagram's own wording/time."""
    for src in (getattr(cl, "last_json", None),
                getattr(exc, "response", None)):
        if isinstance(src, dict):
            for k in ("feedback_message", "feedback_title",
                      "message"):
                v = src.get(k)
                if v:
                    return str(v)[:500]
    return ""


# Suspend/checkpoint variants (debug report 2026-12-25 #1/#13/#14).
# Classification is by exception type/name FIRST. FeedbackRequired
# is Feedback, never Suspend, unless a separate explicit structured
# suspend signal is present (error_type account_disabled /
# challenge_required / checkpoint_required, or a top-level
# challenge/checkpoint object in the error response). Its message
# wording alone ("Your account has been temporarily blocked...")
# must not park the account in the Suspend tab: the generic phrase
# "your account has been" and ID "diblokir" (temporarily blocked)
# are deliberately NOT suspend patterns.
_SUSPEND_NAMES = ("AccountSuspended", "ChallengeRequired",
                  "CheckpointRequired")
_SUSPEND_ERROR_TYPES = frozenset((
    "account_disabled", "disabled_account", "suspended_account",
    "user_suspended", "challenge_required", "checkpoint_required",
    "account_suspended",
))
# Narrowed message regex: explicit disabled/suspended/checkpoint
# wording only. No "your account has been", no bare "blocked".
_SUSPEND_RE = re.compile(
    r"AccountSuspended|ChallengeRequired|CheckpointRequired"
    r"|challenge_required|checkpoint_required|account_disabled"
    r"|disabled_account|suspended_account|user_suspended"
    r"|\bcheckpoint\b"
    r"|account\s+(?:has been|is|was)\s+"
    r"(?:permanently\s+|temporarily\s+)?(?:disabled|suspended)\b"
    r"|\b(?:disabled|suspended)\s+account\b"
    r"|akun(?:\s+anda|\s+kamu)?\s+(?:telah\s+|sudah\s+)?"
    r"(?:ditangguhkan|dinonaktifkan)\b"
    r"|(?:ditangguhkan|dinonaktifkan).{0,20}akun",
    re.IGNORECASE)


def _explicit_suspend_signal(last_json, own_account=False):
    """Structured suspend signal in KNOWN error/own-account paths
    of last_json only -- never a recursive scan of the whole JSON
    (a target/media/other user's nested disabled/challenge/
    is_active=False field is not our account being suspended).

    Checked paths: top-level challenge/checkpoint objects,
    top-level and top["error"] error_type/message/error exact
    values, and -- only when own_account=True (account_info of
    the logged-in account) -- top["user"] active/disabled flags.
    feedback_message is never a suspend signal by itself."""
    if not isinstance(last_json, dict):
        return False
    containers = [last_json]
    err = last_json.get("error")
    if isinstance(err, dict):
        containers.append(err)
    for box in containers:
        for k in ("challenge", "checkpoint"):
            if box.get(k):
                return True
        for k in ("error_type", "message", "error"):
            v = box.get(k)
            if isinstance(v, str) and \
                    v.strip().lower() in _SUSPEND_ERROR_TYPES:
                return True
    if own_account:
        user = last_json.get("user")
        if isinstance(user, dict):
            if user.get("is_active") is False or \
                    user.get("is_enabled") is False:
                return True
            for k in ("disabled", "suspended", "is_disabled",
                      "is_suspended"):
                if user.get(k):
                    return True
    return False


def is_suspend_error(name="", message="", last_json=None,
                     own_account=False):
    """True = akun suspend/checkpoint eksplisit: stop total,
    no claim. FeedbackRequired/PleaseWait/LoginRequired are
    never suspend from message wording; only a separate explicit
    structured signal (see _explicit_suspend_signal) overrides."""
    if name in _SUSPEND_NAMES:
        return True
    # 429 rate-limit (live 25 Des): IP throttling, never Suspend,
    # even if last_json is stale from an earlier response.
    if name in ("ClientThrottledError", "RateLimitError"):
        return False
    if _explicit_suspend_signal(last_json, own_account):
        return True
    if name in ("FeedbackRequired", "PleaseWaitFewMinutes",
                "LoginRequired", "ClientLoginRequired"):
        return False
    return bool(_SUSPEND_RE.search(f"{name} {message or ''}"))


def _classify_error(name="", message="", last_json=None,
                    own_account=False):
    """Distinct status for engine: suspend | feedback |
    please_wait | mati | stop | macet. Exception name wins over
    message text; explicit structured suspend signal wins over
    everything (separate signal, e.g. challenge object riding
    along with another exception)."""
    if is_suspend_error(name, message, last_json, own_account):
        return "suspend"
    if name == "FeedbackRequired":
        return "feedback"
    if name == "PleaseWaitFewMinutes":
        return "please_wait"
    if name in ("LoginRequired", "ClientLoginRequired"):
        return "mati"
    # Structured error_type/message values when the exception
    # name itself is generic (exact values, error paths only).
    if isinstance(last_json, dict):
        boxes = [last_json]
        if isinstance(last_json.get("error"), dict):
            boxes.append(last_json["error"])
        for box in boxes:
            if box.get("growth_friction_dialog"):
                return "feedback"
            for k in ("error_type", "message", "error"):
                v = box.get(k)
                if not isinstance(v, str):
                    continue
                v = v.strip().lower()
                if v in ("feedback_required",
                         "growth_friction_dialog"):
                    return "feedback"
                if v in ("login_required", "client_login_required"):
                    return "mati"
                if v in ("please_wait_few_minutes",
                         "please_wait_a_few_minutes"):
                    return "please_wait"
    low = f"{name} {message or ''}".lower()
    if "feedback_required" in low or \
            "growth_friction_dialog" in low:
        # IG anti-growth friction dialog (UnknownError live
        # 25 Des): Feedback-like action restriction, freeze +
        # cooldown/recheck, never macet retry / IP rotation.
        # Explicit suspend signal above still wins.
        return "feedback"
    if "please wait a few minutes" in low or \
            "please_wait_few_minutes" in low:
        return "please_wait"
    if name in ("ClientThrottledError", "RateLimitError") or \
            "too many requests" in low:
        # macet: engine rotates IP / cooldown, never Suspend tab.
        return "macet"
    # Target/media gone, proxy/transport failures: transient or
    # target-side, never account punishment. Explicit macet so
    # engine retries/rotates per policy instead of parking.
    if name in ("UserNotFound", "MediaNotFound", "ClientNotFoundError",
                "ClientConnectionError", "ClientProxyError",
                "ProxyError", "ConnectTimeout", "ReadTimeout",
                "ConnectionError", "SSLError", "Timeout"):
        return "macet"
    return "macet"


# Phrases a legacy engine checkpoint regex would misread as
# suspend inside a Feedback/PleaseWait message. Neutralised in
# text returned for non-suspend statuses so Feedback can never
# be reclassified as Suspend downstream; meaning and any wait
# duration wording are preserved.
_FEEDBACK_SANITIZE = (
    (re.compile(r"your account has been", re.I), "your account was"),
    (re.compile(r"account\s+(?:has been|is|was)\s+"
                r"(?:permanently\s+|temporarily\s+)?"
                r"(?:disabled|suspended)\b", re.I),
     "account was restricted"),
    (re.compile(r"\b(?:challenge_required|checkpoint_required|"
                r"account_disabled|disabled_account|"
                r"suspended_account|user_suspended|checkpoint)\b",
                re.I), "restricted"),
    (re.compile(r"akun(?:\s+anda|\s+kamu)?\s+"
                r"(?:telah\s+|sudah\s+)?"
                r"(?:ditangguhkan|dinonaktifkan|diblokir)\b", re.I),
     "akun dibatasi sementara"),
)


def _sanitize_non_suspend_text(text):
    out = str(text or "")
    for rx, repl in _FEEDBACK_SANITIZE:
        out = rx.sub(repl, out)
    return out


def _extract(cl, status, info="", feedback_message="",
             username=""):
    settings = cl.get_settings()
    settings.pop("proxy", None)
    auth = settings.get("authorization_data") or {}
    cookies = settings.get("cookies") or {}
    if not isinstance(cookies, dict):
        cookies = {}
    sessionid = auth.get("sessionid") or cookies.get("sessionid") or ""
    ds = auth.get("ds_user_id") or cookies.get("ds_user_id") or ""
    if not ds and getattr(cl, "user_id", None):
        ds = str(cl.user_id)
    token = auth.get("auth_token") or ""
    out = {
        # ok only for genuinely successful statuses; macet/
        # feedback/suspend/... carry a refreshed session but
        # are not success.
        "ok": status in ("ok", "aktif", "OK"),
        "status": status,
        "info": info,
        "feedback_message": feedback_message,
        "sessionid": sessionid,
        "ds_user_id": str(ds),
        "csrftoken": cookies.get("csrftoken", ""),
        "auth_token": token,
        "mid": cookies.get("mid", "") or settings.get("mid", ""),
        "settings": json.dumps(settings),
    }
    if username:
        out["username"] = username
    return json.dumps(out)


def _scrub(msg, secrets, limit=400):
    for s in secrets:
        if s:
            msg = msg.replace(s, "***")
    return msg[:limit]


def _proxy_secrets(proxy):
    """Password (raw + url-quoted) from a proxy URL, for scrubbing
    error messages/tracebacks so credentials never reach logs."""
    if not proxy:
        return []
    from urllib.parse import unquote, urlparse
    pw = urlparse(proxy).password or ""
    return [pw, unquote(pw)] if pw else []


# --- 2FA method handling (v3.0.1) -------------------------------------
# instagrapi login() first tries the AP profile-code challenge with the
# verification_code, then (if a two_step_verification_context exists)
# the legacy two-step chain with the SAME code. A TOTP code already
# submitted once / from an expired 30s window is rejected there, and
# the method inference only sees dict flags, not flags inside Bloks
# strings. Wrappers below: capture method flags from the whole CAA
# outcome, submit a FRESH TOTP code in the second stage, refuse to
# submit a TOTP code as SMS, and widen embedded-payload extraction.

_FLAG_KEYS = ("sms_two_factor_on", "totp_two_factor_on",
              "whatsapp_two_factor_on", "email_two_factor_on")


def _flags_from(obj):
    """Boolean 2FA method flags anywhere in a response (dicts, lists,
    and JSON/lispy strings). Values other than booleans never leave."""
    flags = {}
    def visit(o, depth=0):
        if depth > 8:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k in _FLAG_KEYS and isinstance(v, (bool, int)):
                    flags[k] = bool(v)
                visit(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                visit(v, depth + 1)
        elif isinstance(o, str):
            for k in _FLAG_KEYS:
                m = re.search(re.escape(k) + r'\\?"?\s*[:=]\s*(true|false|1|0)',
                              o, re.I)
                if m:
                    flags[k] = m.group(1).lower() in ("true", "1")
            if len(o) < 200000 and o.lstrip()[:1] in "{[":
                try:
                    visit(json.loads(o), depth + 1)
                except Exception:
                    pass
    visit(obj)
    return flags


def _method_from_flags(flags):
    """totp | sms | unknown. TOTP wins when both are on (we hold the
    TOTP secret); sms only when TOTP is explicitly off."""
    if flags.get("totp_two_factor_on"):
        return "totp"
    if flags.get("sms_two_factor_on") and flags.get("totp_two_factor_on") is False:
        return "sms"
    return "unknown"


def _diag(flags, method):
    parts = [f"{k}={str(v).lower()}" for k, v in sorted(flags.items())]
    return "metode=" + method + ("; " + ", ".join(parts) if parts else
                                  "; flag metode tidak terlihat")


def _wide_login_payload(obj):
    """Find embedded login payload anywhere: login_response JSON in
    any string, or bare sessionid/authorization values. Returns dict
    with sessionid/auth_token/ds_user_id or {}."""
    found = {}
    def scan_str(s):
        if "login_response" in s:
            dec = json.JSONDecoder()
            i = 0
            while i < len(s):
                j = s.find('"', i)
                if j < 0:
                    break
                try:
                    val, end = dec.raw_decode(s[j:])
                except Exception:
                    i = j + 1
                    continue
                i = j + max(end, 1)
                if isinstance(val, str) and "login_response" in val:
                    try:
                        raw = json.loads(val)
                        lr = raw.get("login_response")
                        if isinstance(lr, str):
                            lr = json.loads(lr)
                        if isinstance(lr, dict):
                            visit(lr)
                        hdrs = raw.get("headers")
                        if isinstance(hdrs, str):
                            hdrs = json.loads(hdrs or "{}")
                        if isinstance(hdrs, dict):
                            for k, v in hdrs.items():
                                if k.lower() == "ig-set-authorization" and v:
                                    found.setdefault("auth_token", str(v))
                        ck = raw.get("cookies") or ""
                        m = re.search(r"sessionid=([^;\s]+)", str(ck))
                        if m:
                            found.setdefault("sessionid", m.group(1).strip('"'))
                    except Exception:
                        pass
        m = re.search(r'"sessionid"\s*:\s*"([^"]{10,})"', s)
        if m:
            found.setdefault("sessionid", m.group(1))
        m = re.search(r'Bearer IGT:2:([A-Za-z0-9_\-\.=%]+)', s)
        if m:
            found.setdefault("auth_token", "Bearer IGT:2:" + m.group(1))
    def visit(o, depth=0):
        if depth > 8:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "sessionid" and isinstance(v, str) and len(v) >= 10:
                    found.setdefault("sessionid", v)
                if k == "ds_user_id" and v:
                    found.setdefault("ds_user_id", str(v))
                visit(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                visit(v, depth + 1)
        elif isinstance(o, str):
            scan_str(o)
            if len(o) < 200000 and o.lstrip()[:1] in "{[":
                try:
                    visit(json.loads(o), depth + 1)
                except Exception:
                    pass
    visit(obj)
    return found


def _install_2fa_wrappers(cl, totp_secret, state):
    """Wrap CAA login + two-step stage on this client instance."""
    orig_caa = cl.bloks_caa_login
    def caa(*a, **kw):
        outcome = orig_caa(*a, **kw)
        try:
            state["flags"] = _flags_from(outcome)
            state["reason"] = str(outcome.get("reason") or "")
            ts = outcome.get("two_step") or {}
            if isinstance(ts, dict) and ts.get("reason"):
                state["reason"] = str(ts["reason"])
        except Exception:
            pass
        return outcome
    cl.bloks_caa_login = caa

    orig_apply = cl.bloks_apply_login_response
    def apply_resp(result):
        if orig_apply(result):
            return True
        try:
            payload = _wide_login_payload(result)
        except Exception:
            payload = {}
        if not payload.get("sessionid") and not payload.get("auth_token"):
            return False
        if payload.get("auth_token"):
            try:
                cl.authorization_data = cl.parse_authorization(
                    payload["auth_token"])
                if cl.authorization:
                    cl.private.headers["Authorization"] = cl.authorization
            except Exception:
                pass
        if payload.get("sessionid"):
            cl.private.cookies.set("sessionid", payload["sessionid"])
            cl.public.cookies.set("sessionid", payload["sessionid"])
        if payload.get("ds_user_id"):
            cl.private.cookies.set("ds_user_id", payload["ds_user_id"])
        return bool(payload.get("sessionid") or payload.get("auth_token"))
    cl.bloks_apply_login_response = apply_resp

    orig_two = cl._login_with_bloks_two_factor
    def two_factor(verification_code, login_json, exc):
        flags = dict(state.get("flags") or {})
        flags.update(_flags_from(login_json))
        method = _method_from_flags(flags)
        state["flags"] = flags
        state["method"] = method
        if method == "sms":
            raise RuntimeError(
                "Akun ini 2FA-nya SMS saja (TOTP mati), kode TOTP "
                "tidak diterima. Aktifkan 2FA aplikasi authenticator "
                "di Instagram, atau login manual di aplikasi IG. ["
                + _diag(flags, method) + "]")
        code = verification_code
        if totp_secret:
            # Fresh code for stage 2: the stage-1 code may already be
            # consumed or its 30s window expired. Wait for next window.
            wait = 30 - (time.time() % 30) + 1
            if wait > 1:
                time.sleep(min(wait, 31))
            code = cl.totp_generate_code(totp_secret.replace(" ", ""))
        return orig_two(code, login_json, exc)
    cl._login_with_bloks_two_factor = two_factor


class _UsernameMismatch(Exception):
    """Session belongs to a different username than requested."""


def _verified_username(cl, user):
    """account_info() of the logged-in (own) account; return its
    username only if it matches `user`. A session is never
    accepted/saved for a different or unverifiable username
    (debug report #20: same check on every login path)."""
    info = cl.account_info()
    asli = (getattr(info, "username", "") or "").strip()
    if not asli:
        raise _UsernameMismatch(
            "username sesi tidak terverifikasi (account_info "
            "tidak memberi username), sesi TIDAK disimpan")
    if asli.lower() != (user or "").strip().lstrip("@").lower():
        raise _UsernameMismatch(
            "Username tidak cocok: sesi ini milik @" + asli
            + ", bukan @" + str(user) + ". Sesi TIDAK disimpan.")
    return asli


def _fresh_client_like(cl, device, proxy):
    """New client keeping the saved uuids/device profile, for a
    password login after the saved session died or belonged to
    a different username."""
    uuids = cl.get_settings()["uuids"]
    fresh = _new_client()
    fresh.set_uuids(uuids)
    if device.get("device_settings"):
        fresh.set_device(device["device_settings"])
        fresh.set_user_agent()
    _setup(fresh)
    if proxy:
        fresh.set_proxy(proxy)
    _install_password_key_fix(fresh)
    return fresh


def login(user, password, totp, settings_json, device_json,
          proxy=None):
    cl = None
    try:
        from instagrapi.exceptions import LoginRequired

        device = json.loads(device_json) if device_json else {}
        cl = _client_from(settings_json, device_json, "", proxy)
        if cl.user_id:
            try:
                # Saved session: verify it is really this user
                # (and not explicitly suspended) before reusing.
                asli = _verified_username(cl, user)
                if is_suspend_error(
                        last_json=getattr(cl, "last_json", None),
                        own_account=True):
                    return json.dumps({
                        "ok": False, "status": "suspend",
                        "error": "AccountSuspended: sinyal "
                                 "suspend/checkpoint eksplisit "
                                 "di respons account_info",
                        "feedback_message": _scrub(
                            _feedback_message(cl),
                            _proxy_secrets(proxy), 500)})
                return _extract(cl, "aktif", username=asli)
            except (LoginRequired, _UsernameMismatch):
                # Dead session, or session of another username:
                # fall through to password login as `user`.
                # Feedback/PleaseWait/Checkpoint/Suspend from
                # account_info propagate -- never hammer a
                # password login on top of them.
                cl = _fresh_client_like(cl, device, proxy)
        code = cl.totp_generate_code(totp.replace(" ", "")) if totp else ""
        state = {}
        _install_2fa_wrappers(cl, totp, state)
        try:
            cl.login(user, password, verification_code=code)
        except Exception as e:
            if type(e).__name__ == "TwoFactorRequired":
                flags = state.get("flags") or {}
                method = state.get("method") or _method_from_flags(flags)
                raise RuntimeError(
                    "Instagram menerima kode 2FA tapi tidak memberi "
                    "sesi (embedded login payload kosong). Kemungkinan "
                    "metode verifikasi akun bukan TOTP atau kode "
                    "ditolak. Cek 2FA akun di aplikasi Instagram. ["
                    + _diag(flags, method) + "]") from e
            raise
        # Verify the fresh session really is `user` before it
        # is returned/saved (same check as sessionid login).
        asli = _verified_username(cl, user)
        return _extract(cl, "OK", username=asli)
    except Exception as e:  # noqa: BLE001
        # Full traceback to server log/journal only, secrets scrubbed.
        tb = _scrub(traceback.format_exc(),
                    [password, totp] + _proxy_secrets(proxy),
                    limit=6000)
        print(f"[login {user}] GAGAL\n{tb}", file=sys.stderr, flush=True)
        name = type(e).__name__
        status = _classify_error(
            name, str(e), getattr(cl, "last_json", None),
            own_account=True)
        if isinstance(e, _UsernameMismatch):
            status = "username_mismatch"
        msg = _scrub(f"{name}: {e}",
                     [password, totp] + _proxy_secrets(proxy))
        if status != "suspend":
            msg = _sanitize_non_suspend_text(msg)
        fb_msg = _scrub(_feedback_message(cl, e),
                        _proxy_secrets(proxy), 500)
        if status != "suspend":
            fb_msg = _sanitize_non_suspend_text(fb_msg)
        return json.dumps({"ok": False, "error": msg,
                           "status": status,
                           "feedback_message": fb_msg})


def parse_session_input(teks):
    """Sessionid polos ATAU cookie string lengkap -> dict cookie.
    Nilai tidak pernah dicetak/dilog. (Port DB acc v3.0.15.)"""
    teks = (teks or "").strip().strip('"').strip("'")
    cookies = {}
    if "=" in teks and (";" in teks or "sessionid=" in teks):
        for bagian in teks.split(";"):
            bagian = bagian.strip()
            if "=" not in bagian:
                continue
            nama, nilai = bagian.split("=", 1)
            nama = nama.strip()
            nilai = nilai.strip().strip('"')
            if nama and nilai:
                cookies[nama] = urllib.parse.unquote(nilai)
    elif teks:
        cookies["sessionid"] = urllib.parse.unquote(teks)
    return cookies


def login_sessionid(user, raw, device_json, proxy=None):
    """Tambah/perbaiki akun via sessionid (dari Ig Hub/browser).
    Verifikasi account_info + username cocok sebelum sesi disimpan.
    Sessionid/cookie tidak pernah masuk pesan error/log."""
    cookies = parse_session_input(raw)
    sessionid = cookies.get("sessionid", "")
    secrets = [raw, sessionid] + list(cookies.values()) \
        + _proxy_secrets(proxy)
    if not sessionid:
        return json.dumps({"ok": False, "error":
            "sessionid tidak ketemu. Tempel sessionid saja atau "
            "cookie string lengkap yang ada sessionid=...-nya, "
            "bukan nama file .json."})
    if ":" not in sessionid or len(sessionid) < 20:
        return json.dumps({"ok": False, "error":
            "Format sessionid tidak valid (terlalu pendek / tidak "
            "ada titik dua). Salin isi sessionid lengkap dari "
            "Ig Hub, bukan nama file. Jangan login beruntun."})
    cl = None
    try:
        device = json.loads(device_json) if device_json else {}
        cl = _new_client()
        _apply_device(cl, device)
        _setup(cl)
        if proxy:
            cl.set_proxy(proxy)
        for nama in ("mid", "ig_did", "csrftoken", "ds_user_id",
                     "rur"):
            if cookies.get(nama):
                try:
                    cl.private.cookies.set(
                        nama, cookies[nama], domain=".instagram.com")
                except Exception:
                    pass
        cl.login_by_sessionid(sessionid)
        # Username must be present AND match; an unverifiable
        # session is never saved under the requested name.
        try:
            asli = _verified_username(cl, user)
        except _UsernameMismatch as e:
            return json.dumps({"ok": False,
                               "status": "username_mismatch",
                               "error": str(e) + " Isi username "
                               "yang benar lalu coba lagi."})
        if is_suspend_error(
                last_json=getattr(cl, "last_json", None),
                own_account=True):
            return json.dumps({
                "ok": False, "status": "suspend",
                "error": "AccountSuspended: sinyal suspend/"
                         "checkpoint eksplisit di respons "
                         "account_info. Sesi TIDAK disimpan. "
                         "Perbaiki dulu di Ig Hub/aplikasi IG.",
                "feedback_message": _scrub(
                    _feedback_message(cl), secrets, 500)})
        out = json.loads(_extract(cl, "OK",
                                  "sessionid terverifikasi",
                                  username=asli))
        # Cookie pendamping dari input ikut tersimpan di settings.
        try:
            settings = json.loads(out.get("settings") or "{}")
            ck = settings.get("cookies")
            if not isinstance(ck, dict):
                ck = {}
                settings["cookies"] = ck
            for nama, nilai in cookies.items():
                ck.setdefault(nama, nilai)
            if cookies.get("mid") and not settings.get("mid"):
                settings["mid"] = cookies["mid"]
            settings.pop("proxy", None)
            settings["username"] = asli
            out["settings"] = json.dumps(settings)
            if not out.get("mid"):
                out["mid"] = cookies.get("mid", "")
            if not out.get("csrftoken"):
                out["csrftoken"] = cookies.get("csrftoken", "")
        except Exception:
            pass
        out["username"] = asli
        return json.dumps(out)
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        status = _classify_error(
            name, str(e), getattr(cl, "last_json", None),
            own_account=True)
        msg = _scrub(f"{name}: {e}", secrets)
        low = (name + " " + str(e)).lower()
        if status == "suspend":
            # Explicit AccountSuspended/ChallengeRequired/
            # CheckpointRequired or structured signal only.
            msg += (" | Akun kena suspend/checkpoint/challenge "
                    "eksplisit. Perbaiki dulu di Ig Hub/aplikasi "
                    "IG, ambil sessionid baru, coba lagi. "
                    "Jangan login beruntun.")
        elif status == "feedback":
            msg = _sanitize_non_suspend_text(msg)
            msg += (" | FeedbackRequired: akun dibatasi "
                    "sementara (bukan suspend). Istirahat/"
                    "cooldown dulu, jangan login beruntun.")
        elif status == "please_wait":
            msg = _sanitize_non_suspend_text(msg)
            msg += (" | PleaseWaitFewMinutes: tunggu beberapa "
                    "menit/jam, jangan retry beruntun.")
        elif "invalid sessionid" in low or name == "AssertionError" \
                or status == "mati":
            status = "mati"
            msg += (" | Sessionid ditolak/tidak valid atau sudah "
                    "mati. Ambil sessionid baru dari Ig Hub yang "
                    "sudah login. Jangan login beruntun.")
        elif name in ("ClientThrottledError", "RateLimitError"):
            msg += (" | Kena rate-limit, istirahat dulu jangan "
                    "retry beruntun.")
        fb_msg = _scrub(_feedback_message(cl, e), secrets, 500)
        if status != "suspend":
            fb_msg = _sanitize_non_suspend_text(fb_msg)
        return json.dumps({"ok": False, "error": msg,
                           "status": status,
                           "feedback_message": fb_msg})


def check_session(settings_json, device_json, session_json,
                  proxy=None):
    """Return ok/status aktif|feedback|please_wait|mati|suspend|
    macet. Network errors are 'macet', not proof the session
    died. FeedbackRequired -> feedback (never suspend without
    an explicit separate structured signal), PleaseWait ->
    please_wait, LoginRequired -> mati; engine handles each
    distinctly (see module docstring)."""
    cl = None
    try:
        cl = _client_from(settings_json, device_json, session_json,
                          proxy)
        if not cl.user_id:
            return json.dumps({"ok": True, "status": "mati",
                               "info": "tidak ada sessionid"})
        info_akun = cl.account_info()
        # account_info is the own account: only its known
        # user/error paths may signal suspend.
        if is_suspend_error(
                last_json=getattr(cl, "last_json", None),
                own_account=True):
            return json.dumps({
                "ok": False, "status": "suspend",
                "info": "AccountSuspended: sinyal suspend/"
                        "checkpoint eksplisit di respons IG",
                "feedback_message": _scrub(
                    _feedback_message(cl), _proxy_secrets(proxy),
                    500)})
        return _extract(cl, "aktif", username=str(
            getattr(info_akun, "username", "") or ""))
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        status = _classify_error(
            name, str(e), getattr(cl, "last_json", None),
            own_account=True)
        if status == "stop":
            # Throttled health check: macet, engine IP-rotation
            # policy reads the info text as before.
            status = "macet"
        info = _scrub(f"{name}: {e}", _proxy_secrets(proxy))
        fb_msg = _scrub(_feedback_message(cl, e),
                        _proxy_secrets(proxy), 500)
        if status != "suspend":
            info = _sanitize_non_suspend_text(info)
            fb_msg = _sanitize_non_suspend_text(fb_msg)
        # Preserve refreshed session on failure when possible,
        # same shape as action(); ok stays False unless aktif.
        if cl is not None:
            try:
                return _extract(cl, status, info, fb_msg)
            except Exception:
                pass
        return json.dumps({"ok": False, "status": status,
                           "info": info,
                           "feedback_message": fb_msg})


def _media_pk(cl, target):
    """Media PK from a post/reel URL (instagrapi
    media_pk_from_url, incl. share/p/...), a full media_id
    "{pk}_{owner_id}", a numeric PK, or a bare shortcode."""
    t = (target or "").strip()
    if t.startswith("@") or re.fullmatch(
            r"[A-Za-z0-9._]{1,30}", t) and "." in t:
        raise ValueError(
            "target like berupa username, bukan media: "
            "tugas dilewati, bukan shortcode")
    m = re.fullmatch(r"(\d+)_(\d+)", t)
    if m:
        return m.group(1)
    if "instagram.com/" in t or t.startswith(("http://", "https://")):
        fn = getattr(cl, "media_pk_from_url", None)
        if callable(fn):
            try:
                return str(fn(t))
            except Exception:
                # Fall back to the manual shortcode parse below;
                # a share/redirect URL only media_pk_from_url
                # can resolve re-raises as unknown target.
                m = re.search(
                    r"instagram\.com/(?:p|reel|reels|tv)/"
                    r"([A-Za-z0-9_-]+)", t)
                if not m:
                    raise ValueError(
                        "target like tidak dikenal (URL media "
                        "tidak bisa di-parse)")
                return str(cl.media_pk_from_code(m.group(1)))
        m = re.search(
            r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)",
            t)
        if m:
            return str(cl.media_pk_from_code(m.group(1)))
        raise ValueError("target like tidak dikenal")
    if re.fullmatch(r"\d{10,}", t):
        return t
    if re.fullmatch(r"[A-Za-z0-9_-]{5,30}", t):
        return str(cl.media_pk_from_code(t))
    raise ValueError("target like tidak dikenal")


def _media_id(cl, target, pk):
    """Full media_id "{media_pk}_{owner_id}" for media_like(),
    per instagrapi docs (media_like(media_id), not bare pk).
    The suffix is the media OWNER id, so it must come from
    cl.media_id(pk) -- never fabricate pk_own_user_id. A target
    already in full form is used as-is. If media_id() is
    unavailable/fails transiently, fall back to the bare pk
    (older instagrapi accepts it); account-level errors
    (feedback/suspend/please_wait/mati) propagate."""
    t = (target or "").strip()
    if re.fullmatch(r"\d+_\d+", t):
        return t
    fn = getattr(cl, "media_id", None)
    if callable(fn):
        try:
            mid = str(fn(pk))
            if re.fullmatch(r"\d+_\d+", mid):
                return mid
        except Exception as e:  # noqa: BLE001
            if _classify_error(type(e).__name__, str(e),
                               getattr(cl, "last_json",
                                       None)) != "macet":
                raise
    return str(pk)


def _media_info_fresh(cl, pk):
    """media_info without cache when the installed instagrapi
    supports use_cache (docs: media_info(pk, use_cache=True));
    a cached has_liked must not decide verification."""
    import inspect
    try:
        params = inspect.signature(cl.media_info).parameters
    except (TypeError, ValueError):
        params = {}
    if "use_cache" in params:
        return cl.media_info(pk, use_cache=False)
    return cl.media_info(pk)


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _friendship(cl, uid):
    """user_friendship_v1 per current docs (distinguishes
    following vs outgoing_request); fall back to
    user_friendship on versions without it."""
    fn = getattr(cl, "user_friendship_v1", None)
    if callable(fn):
        try:
            return fn(uid)
        except TypeError:
            pass
    return cl.user_friendship(uid)


def _verify_error_status(cl, e):
    return _classify_error(type(e).__name__, str(e),
                           getattr(cl, "last_json", None))


def action(act, target, settings_json, device_json, session_json,
           proxy=None):
    """follow|like. status: ok | feedback | please_wait | mati |
    suspend | stop | macet (engine contract: module docstring).

    Verification failure alone is NEVER suspend: follow/like
    verification is retried once after a short delay, then
    classified macet (target blocked/request rejected/eventual
    consistency) unless an explicit suspend/feedback/etc.
    signal is present."""
    cl = None
    try:
        cl = _client_from(settings_json, device_json, session_json,
                          proxy)
        if act == "like":
            pk = _media_pk(cl, target)
            liked = cl.media_like(_media_id(cl, target, pk))
            if liked:
                return _extract(cl, "ok", "like OK")
            # False can mean already-liked OR silently not
            # applied. Verify fresh (use_cache=False), retry
            # verification once after a delay. has_liked None
            # is "unknown", distinct from False: neither counts
            # as success nor as suspend.
            last_state = "tidak diketahui"
            for attempt in range(2):
                if attempt:
                    time.sleep(VERIFY_RETRY_DELAY)
                try:
                    info_m = _media_info_fresh(cl, pk)
                except Exception as e:  # noqa: BLE001
                    if _verify_error_status(cl, e) != "macet":
                        raise
                    last_state = "error verifikasi"
                    continue
                has_liked = _get(info_m, "has_liked", None)
                if has_liked is True:
                    return _extract(cl, "ok",
                                    "like OK (sudah like)")
                last_state = ("has_liked=None (tidak diketahui)"
                              if has_liked is None
                              else "has_liked=False")
            if is_suspend_error(
                    last_json=getattr(cl, "last_json", None)):
                return _extract(
                    cl, "suspend",
                    "AccountSuspended: sinyal eksplisit di "
                    "respons IG saat verifikasi like")
            return _extract(
                cl, "macet",
                "like tidak terverifikasi setelah retry ("
                + last_state + "), retry tugas sama; bukan "
                "bukti akun dibatasi")
        username = (target or "").strip().lstrip("@")
        uid = cl.user_id_from_username(username)
        followed = cl.user_follow(uid)
        # Verify the follow really landed, retrying verification
        # once after a delay (eventual consistency). Still
        # unverified without an explicit signal = macet/target
        # problem, never suspend.
        verify_error = False
        for attempt in range(2):
            if attempt:
                time.sleep(VERIFY_RETRY_DELAY)
            try:
                fr = _friendship(cl, uid)
            except Exception as e:  # noqa: BLE001
                if _verify_error_status(cl, e) != "macet":
                    raise
                verify_error = True
                continue
            verify_error = False
            if _get(fr, "following", False) or \
                    _get(fr, "outgoing_request", False):
                return _extract(
                    cl, "ok",
                    "follow OK" if followed
                    else "sudah follow/request terkirim")
        if followed and verify_error:
            # Follow call itself succeeded; only the check
            # errored twice. Count it, as before.
            return _extract(cl, "ok", "follow OK")
        if is_suspend_error(
                last_json=getattr(cl, "last_json", None)):
            return _extract(
                cl, "suspend",
                "AccountSuspended: sinyal eksplisit di respons "
                "IG saat verifikasi follow")
        return _extract(
            cl, "macet",
            "follow tidak terverifikasi setelah retry "
            "(following=False), retry tugas sama; target "
            "mungkin memblokir/request ditolak, bukan bukti "
            "akun dibatasi")
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        kind = _classify_error(name, str(e),
                               getattr(cl, "last_json", None))
        info = _scrub(f"{name}: {e}", _proxy_secrets(proxy))
        fb_msg = _scrub(_feedback_message(cl, e),
                        _proxy_secrets(proxy), 500)
        if kind != "suspend":
            # Feedback/PleaseWait/etc. text must never be
            # re-read downstream as a suspend signal.
            info = _sanitize_non_suspend_text(info)
            fb_msg = _sanitize_non_suspend_text(fb_msg)
        # Persist any refreshed session even on failure when possible.
        if cl is not None:
            try:
                return _extract(cl, kind, info, fb_msg)
            except Exception:
                pass
        return json.dumps({"ok": False, "status": kind,
                           "info": info,
                           "feedback_message": fb_msg})


def ping():
    """Smoke check from Java: imports only, no network."""
    import instagrapi
    import requests  # noqa: F401
    out = {"instagrapi": getattr(instagrapi, "__version__", "?")}
    try:
        import curl_cffi
        out["curl_cffi"] = getattr(curl_cffi, "__version__", "?")
    except Exception as e:  # noqa: BLE001
        out["curl_cffi"] = f"unavailable: {type(e).__name__}"
    return json.dumps(out)


# --- VPS dict wrappers -------------------------------------------------
import uuid as _uuid


# Same hardware pool as the Android app (Devices.java): one stable,
# internally consistent profile per account instead of every account
# sharing instagrapi's default device.
_DEVICE_POOL = [
    ("samsung", "SM-A546E", "a54x", "s5e8835", "420dpi", "1080x2340", 34, "14"),
    ("samsung", "SM-S918B", "dm3q", "kalama", "560dpi", "1440x3088", 34, "14"),
    ("samsung", "SM-A356E", "a35x", "s5e8835", "420dpi", "1080x2340", 34, "14"),
    ("samsung", "SM-A155F", "a15", "mt6789", "420dpi", "1080x2340", 34, "14"),
    ("Xiaomi", "2312DRA50G", "garnet", "qcom", "440dpi", "1220x2712", 34, "14"),
    ("Xiaomi", "23090RA98G", "marble", "qcom", "440dpi", "1440x3200", 33, "13"),
    ("Google/google", "Pixel 7", "panther", "panther", "420dpi", "1080x2400", 34, "14"),
    ("Google/google", "Pixel 8", "shiba", "shiba", "420dpi", "1080x2400", 35, "15"),
    ("OPPO", "CPH2607", "OP5A41", "qcom", "480dpi", "1264x2780", 34, "14"),
    ("vivo", "V2250", "PD2250", "qcom", "480dpi", "1260x2800", 34, "14"),
    ("realme", "RMX3840", "RMX3840", "qcom", "440dpi", "1080x2412", 34, "14"),
]


def new_device():
    """Per-account stable device identity: uuids + full hardware
    profile (random from pool), like the Android app."""
    import random
    mfr, model, device, cpu, dpi, res, aver, arel = random.choice(
        _DEVICE_POOL)
    android_id = "android-" + _uuid.uuid4().hex[:16]
    return {
        "uuids": {
            "phone_id": str(_uuid.uuid4()),
            "uuid": str(_uuid.uuid4()),
            "client_session_id": str(_uuid.uuid4()),
            "advertising_id": str(_uuid.uuid4()),
            "device_id": android_id,
            "android_device_id": android_id,
            "request_id": str(_uuid.uuid4()),
            "tray_session_id": str(_uuid.uuid4()),
        },
        "device_settings": {
            "cpu": cpu, "dpi": dpi, "model": model, "device": device,
            "resolution": res, "manufacturer": mfr,
            "android_release": arel, "android_version": aver,
        },
    }


def login_account(user, password, totp, account, proxy=None):
    """Returns dict: ok, error | settings(dict), sessionid, ds_user_id."""
    # Accounts created before device profiles existed: keep their
    # uuids, fill in a hardware profile so login matches Android.
    dev = account.get("device") or {}
    if dev and not dev.get("device_settings"):
        dev["device_settings"] = new_device()["device_settings"]
        account["device"] = dev
    out = json.loads(login(user, password, totp,
                           json.dumps(account.get("settings") or {}),
                           json.dumps(account.get("device") or {}),
                           proxy))
    if out.get("ok") and out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out


def check_account(account, proxy=None):
    """status: aktif | feedback | please_wait | mati | suspend |
    macet (engine contract: module docstring)."""
    sess = {"sessionid": account.get("sessionid", ""),
            "ds_user_id": account.get("ds_user_id", ""),
            "csrftoken": account.get("csrftoken", ""),
            "mid": account.get("mid", ""),
            "auth_token": account.get("auth_token", "")}
    out = json.loads(check_session(
        json.dumps(account.get("settings") or {}),
        json.dumps(account.get("device") or {}), json.dumps(sess),
        proxy))
    if out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out


def do_action(act, target, account, proxy=None):
    """status: ok | feedback | please_wait | mati | suspend |
    stop | macet (engine contract: module docstring)."""
    sess = {"sessionid": account.get("sessionid", ""),
            "ds_user_id": account.get("ds_user_id", ""),
            "csrftoken": account.get("csrftoken", ""),
            "mid": account.get("mid", ""),
            "auth_token": account.get("auth_token", "")}
    out = json.loads(action(act, target,
                            json.dumps(account.get("settings") or {}),
                            json.dumps(account.get("device") or {}),
                            json.dumps(sess), proxy))
    if out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out

def login_sessionid_account(user, raw, account, proxy=None):
    """Dict wrapper login_sessionid. Returns ok/error | settings."""
    dev = account.get("device") or {}
    if dev and not dev.get("device_settings"):
        dev["device_settings"] = new_device()["device_settings"]
        account["device"] = dev
    out = json.loads(login_sessionid(
        user, raw, json.dumps(account.get("device") or {}), proxy))
    if out.get("ok") and out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out
