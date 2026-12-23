"""Panel Tugas account layer.

Adapted from the Android app (panel_py.py). Password/TOTP are used
in-memory only, never stored or logged. No proxy: direct VPS IP.

Settings per instagrapi docs (Best Practices / Interactions) and the
proven Termux fix.py: delay_range [3, 8], locale id_ID, country ID,
country_code 62, timezone_offset 25200 (+7). An existing saved session
keeps its own device/uuids/app version untouched (set_settings as-is,
override_app_version stays False) - stable device + IP per account.
"""
import json
import re
import time

STOP_EXCEPTIONS = (
    "FeedbackRequired",
    "PleaseWaitFewMinutes",
    "ChallengeRequired",
    "LoginRequired",
    "ClientThrottledError",
    "RateLimitError",
)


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


def _apply_device(cl, device):
    if device.get("uuids"):
        cl.set_uuids(device["uuids"])
    if device.get("device_settings"):
        cl.set_device(device["device_settings"])
        cl.set_user_agent()


def _client_from(settings_json, device_json, session_json):
    """Client from saved pySettings; if empty but a sessionid exists
    (old Java-login / imported account), synthesize a settings dict
    from the stored session fields + per-account device profile."""
    device = json.loads(device_json) if device_json else {}
    settings = json.loads(settings_json) if settings_json else None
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
    return cl


def _extract(cl, status, info=""):
    settings = cl.get_settings()
    auth = settings.get("authorization_data") or {}
    cookies = settings.get("cookies") or {}
    if not isinstance(cookies, dict):
        cookies = {}
    sessionid = auth.get("sessionid") or cookies.get("sessionid") or ""
    ds = auth.get("ds_user_id") or cookies.get("ds_user_id") or ""
    if not ds and getattr(cl, "user_id", None):
        ds = str(cl.user_id)
    token = auth.get("auth_token") or ""
    return json.dumps({
        "ok": True,
        "status": status,
        "info": info,
        "sessionid": sessionid,
        "ds_user_id": str(ds),
        "csrftoken": cookies.get("csrftoken", ""),
        "auth_token": token,
        "mid": cookies.get("mid", "") or settings.get("mid", ""),
        "settings": json.dumps(settings),
    })


def _scrub(msg, secrets):
    for s in secrets:
        if s:
            msg = msg.replace(s, "***")
    return msg[:400]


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


def login(user, password, totp, settings_json, device_json):
    try:
        from instagrapi.exceptions import LoginRequired

        device = json.loads(device_json) if device_json else {}
        cl = _client_from(settings_json, device_json, "")
        if cl.user_id:
            try:
                cl.account_info()
                return _extract(cl, "aktif")
            except LoginRequired:
                uuids = cl.get_settings()["uuids"]
                cl = _new_client()
                cl.set_uuids(uuids)
                if device.get("device_settings"):
                    cl.set_device(device["device_settings"])
                    cl.set_user_agent()
                _setup(cl)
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
        return _extract(cl, "OK")
    except Exception as e:  # noqa: BLE001
        msg = _scrub(f"{type(e).__name__}: {e}", [password, totp])
        return json.dumps({"ok": False, "error": msg})


def check_session(settings_json, device_json, session_json):
    """Return ok/status aktif|mati. Network errors are 'macet', not
    proof the session died."""
    try:
        cl = _client_from(settings_json, device_json, session_json)
        if not cl.user_id:
            return json.dumps({"ok": True, "status": "mati",
                               "info": "tidak ada sessionid"})
        cl.account_info()
        return _extract(cl, "aktif")
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        if name in ("LoginRequired", "ChallengeRequired"):
            return json.dumps({"ok": True, "status": "mati",
                               "info": name})
        return json.dumps({"ok": False, "status": "macet",
                           "info": _scrub(f"{name}: {e}", [])})


def _media_pk(cl, target):
    t = (target or "").strip()
    m = re.search(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", t)
    if m:
        return cl.media_pk_from_code(m.group(1))
    if re.fullmatch(r"\d{10,}", t):
        return t
    if re.fullmatch(r"[A-Za-z0-9_-]{5,30}", t):
        return cl.media_pk_from_code(t)
    raise ValueError("target like tidak dikenal")


def action(act, target, settings_json, device_json, session_json):
    """follow|like. kind: ok | stop (freeze account) | macet."""
    cl = None
    try:
        cl = _client_from(settings_json, device_json, session_json)
        if act == "like":
            pk = _media_pk(cl, target)
            cl.media_like(pk)
            return _extract(cl, "ok", "like OK")
        username = (target or "").strip().lstrip("@")
        followed = cl.user_follow(cl.user_id_from_username(username))
        # user_follow False = already following; pr.social check decides.
        info = "follow OK" if followed else "sudah follow"
        return _extract(cl, "ok", info)
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        kind = "stop" if name in STOP_EXCEPTIONS else "macet"
        info = _scrub(f"{name}: {e}", [])
        # Persist any refreshed session even on failure when possible.
        if cl is not None:
            try:
                out = json.loads(_extract(cl, kind, info))
                out["ok"] = kind == "ok"
                return json.dumps(out)
            except Exception:
                pass
        return json.dumps({"ok": False, "status": kind, "info": info})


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


def new_device():
    """Per-account stable device identity (uuids only; instagrapi
    fills device_settings on first login and the saved settings keep
    it stable afterwards)."""
    return {"uuids": {
        "phone_id": str(_uuid.uuid4()),
        "uuid": str(_uuid.uuid4()),
        "client_session_id": str(_uuid.uuid4()),
        "advertising_id": str(_uuid.uuid4()),
        "android_device_id": "android-" + _uuid.uuid4().hex[:16],
        "request_id": str(_uuid.uuid4()),
        "tray_session_id": str(_uuid.uuid4()),
    }}


def login_account(user, password, totp, account):
    """Returns dict: ok, error | settings(dict), sessionid, ds_user_id."""
    out = json.loads(login(user, password, totp,
                           json.dumps(account.get("settings") or {}),
                           json.dumps(account.get("device") or {})))
    if out.get("ok") and out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out


def check_account(account):
    """status: aktif | mati | macet."""
    sess = {"sessionid": account.get("sessionid", ""),
            "ds_user_id": account.get("ds_user_id", ""),
            "csrftoken": account.get("csrftoken", ""),
            "mid": account.get("mid", ""),
            "auth_token": account.get("auth_token", "")}
    out = json.loads(check_session(
        json.dumps(account.get("settings") or {}),
        json.dumps(account.get("device") or {}), json.dumps(sess)))
    if out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out


def do_action(act, target, account):
    """kind in status: ok | stop | macet."""
    sess = {"sessionid": account.get("sessionid", ""),
            "ds_user_id": account.get("ds_user_id", ""),
            "csrftoken": account.get("csrftoken", ""),
            "mid": account.get("mid", ""),
            "auth_token": account.get("auth_token", "")}
    out = json.loads(action(act, target,
                            json.dumps(account.get("settings") or {}),
                            json.dumps(account.get("device") or {}),
                            json.dumps(sess)))
    if out.get("settings"):
        out["settings"] = json.loads(out["settings"])
    return out
