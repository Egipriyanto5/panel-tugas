"""Panel Tugas engine: task cabinet API + per-account worker threads.

Mirrors the Android app Engine.java:
- follow+like task lists merged, highest reward first, rows whose
  action is neither follow nor like (Custom Comment) dropped
- /start SLOTS_TAKEN and TASK_IN_PROGRESS = skip to next task
- rolling caps (default 10/hour, 240/day), 6-minute delay + jitter
- macet retry after 60s, STOP exceptions freeze the account + notify
- balance/A/R refresh hourly, /cek forces it
"""
import json
import os
import random
import re
import threading
import time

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
}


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
        "settings": root,
        "device": device,
    }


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
                "macet", "STOP", "SESI MATI", "ERROR", "dimatikan"):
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
        for a in self.data["accounts"]:
            a.setdefault("enabled", True)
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

    def export_json(self):
        with self.lock:
            return json.dumps({
                "app": "Panel Tugas", "backupVersion": 1,
                "exportedAt": int(time.time() * 1000),
                "settings": self.settings,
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
        "history": [t / 1000 if t > 10_000_000_000 else t
                    for t in (row.get("history") or [])],
        "balance": row.get("balance", -1),
        "balance_time": row.get("balance_time") or 0,
        "approved": row.get("approved", -1),
        "review": row.get("review", -1),
        "sesi_mati": bool(row.get("sesi_mati") or row.get("sesiMati")),
        # Per-account on/off. Missing (old data/Android export) = on.
        "enabled": row.get("enabled", True) is not False,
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
        self.stop_akun = {}      # nama -> Event, per-account stop
        self.generation = 0      # bumped on global stop / fresh start
        self.lock = threading.RLock()
        self.sem = threading.Semaphore(store.settings["paralel"])
        self.rnd = random.Random()

    # pr.social HTTP
    def _headers(self, a, html=False):
        return {
            "accept": "text/html" if html else "*/*",
            "content-type": "application/json",
            "origin": BASE,
            "referer": BASE + ("/wallet" if html else "/tasks"),
            "user-agent": UA,
            "cookie": f"door={a.get('cookie_door') or 'new'}; "
                      f"token={a.get('cookie_token', '')}; "
                      f"kd={a.get('cookie_kd', '')}",
        }

    def _get(self, a, path):
        r = requests.get(BASE + path, headers=self._headers(a), timeout=30)
        return r.json()

    def _post(self, a, path, body=None):
        r = requests.post(BASE + path, headers=self._headers(a),
                          json=body or {}, timeout=30)
        return r.json()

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
        if a.get("balance", -1) >= 0 and not force \
                and now - a.get("balance_time", 0) < 3600:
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

    def show_profile(self, a, force_balance=False):
        for fn in (lambda: self.fetch_profile(a),
                   lambda: a.__setitem__("review", self.count_review(a)),
                   lambda: self.ambil_balance(a, force_balance)):
            try:
                fn()
            except Exception:
                pass
        self.store.save()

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

    def _ambil_rows(self, a, action):
        r = self._get(a, "/api/cabinet/tasks/list?sort=reward&p=1"
                         f"&net=instagram&action={action}")
        return ((r.get("list") or {}).get("rows")) or []

    def _ambil_tugas(self, a):
        follow = like = None
        gagal = None
        try:
            follow = self._ambil_rows(a, "follow")
        except Exception as e:
            gagal = e
        try:
            like = self._ambil_rows(a, "like")
        except Exception as e:
            gagal = gagal or e
        merged = merge_tasks(follow, like)
        if not merged and gagal:
            raise gagal
        return merged

    def _kerjakan(self, a, tugas, target, gen=None):
        row, tid = tugas["row"], tugas["row"].get("id")
        try:
            r = self._post(a, f"/api/tasks/{tid}/start",
                           {"social_account_id": a.get("account_id") or 0})
            if not r.get("ok"):
                kode = r.get("code") or ""
                if kode in ("SLOTS_TAKEN", "TASK_IN_PROGRESS"):
                    return "penuh"
                a["_rt"]["info"] = "start: " + (kode or json.dumps(r)[:200])
                return "macet"
            fr = ig.do_action(tugas["action"], target, a)
            if fr.get("settings"):
                a["settings"] = fr["settings"]
                a["sessionid"] = fr.get("sessionid") or a["sessionid"]
                self.store.save()
            if fr.get("status") == "stop":
                a["_rt"]["info"] = fr.get("info", "")
                return "stop"
            if fr.get("status") != "ok":
                a["_rt"]["info"] = fr.get("info", "")
                return "macet"
            if not self._sleep((r.get("submit_after_sec") or 5) + 2, a, gen):
                return "belum"
            for _ in range(r.get("attempts_max") or 5):
                c = self._post(a, f"/api/tasks/{tid}/api-check")
                if c.get("found"):
                    return "ok"
                if c.get("code") == "queued":
                    return "queued"
                if not self._sleep((c.get("wait") or 3) + 2, a, gen):
                    return "belum"
            return "belum"
        except Exception as e:
            a["_rt"]["info"] = f"{type(e).__name__}: {e}"
            return "macet"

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
        if not a.get("enabled", True) or \
                self._stop_event(a["nama"]).is_set():
            return "dimatikan"
        return "antri"

    def _jalan_isi(self, a, gen):
        rt = a["_rt"]
        if True:
            jeda = 5 + self.rnd.randint(0, 15)
            rt.update(status="jeda", jeda_sampai=time.time() + jeda)
            if not self._sleep(jeda, a, gen):
                rt.update(status=self._status_berhenti(a, gen),
                          jeda_sampai=0)
                return
            rt.update(status="login", jeda_sampai=0)
            sesi = ig.check_account(a)
            if sesi.get("settings"):
                a["settings"] = sesi["settings"]
            if sesi.get("status") == "macet":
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
            self.store.save()
            self.show_profile(a)
            s = self.store.settings
            while not self._berhenti(a, gen):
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
                try:
                    tasks = self._ambil_tugas(a)
                    if not tasks:
                        raise Exception("list kosong")
                except Exception as e:
                    rt.update(status="jeda", info=str(e)[:160],
                              jeda_sampai=time.time() + 60)
                    if not self._sleep(60, a, gen):
                        break
                    continue
                progres = False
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
                    hasil = self._kerjakan(a, tugas, target, gen)
                    if hasil == "penuh":
                        rt["status"] = "penuh"
                        continue
                    if hasil == "stop":
                        rt.update(status="STOP", target="-", jeda_sampai=0)
                        self.store.save()
                        self.notify(f"[{a['nama']}] STOP/suspend: "
                                    f"{rt['info'][:200]}")
                        return
                    if hasil == "macet":
                        rt.update(status="macet",
                                  jeda_sampai=time.time() + 60)
                        rt["macet_count"] += 1
                        if rt["macet_count"] in (3, 10, 30):
                            self.notify(
                                f"[{a['nama']}] macet {rt['macet_count']}x: "
                                f"{rt['info'][:160]}")
                        self._sleep(60, a, gen)
                        break
                    rt["macet_count"] = 0
                    if hasil == "queued":
                        a["queue"].append(row.get("id"))
                    a["history"] = [t for t in a["history"]
                                    if time.time() - t < 86400]
                    a["history"].append(time.time())
                    progres = True
                    rt["status"] = hasil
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
        """Start one worker. Caller holds lock, running=True."""
        self._stop_event(a["nama"]).clear()
        gen = self.generation
        self.aktif[a["nama"]] = gen
        a["_rt"].update(status="antri", jeda_sampai=0)
        threading.Thread(target=self._worker, args=(a, gen),
                         daemon=True).start()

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
                    and self.aktif.get(a["nama"]) != self.generation]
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
            return msg

    def start_account(self, nama):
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
            rt = a["_rt"]
            if rt.get("status") in ("STOP", "ERROR", "macet",
                                    "dimatikan", "SESI MATI"):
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

    def stop_account(self, nama):
        """Per-account STOP AKUN: switch off + stop only this one,
        gracefully after its current task. Others keep running.
        Stays off across global JALANKAN until switched back on."""
        with self.lock:
            a = self.store.find(nama)
            if a is None:
                return "Akun tidak ada."
            a["enabled"] = False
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
                if not self.aktif:
                    self.running = False

    def stop(self):
        """Global STOP: all accounts stop. Per-account on/off
        choices are kept, so JALANKAN later resumes enabled only."""
        with self.lock:
            self.generation += 1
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
                   ("STOP", "SESI MATI", "ERROR", "macet")]
        tugas = sum(len([t for t in a["history"] if now - t < 86400])
                    for a in self.store.accounts)
        return ("LAPORAN Panel Tugas\n"
                f"Akun jalan: {len(jalan)}/{len(self.store.accounts)} - "
                f"tugas 24 jam: {tugas}\n"
                + self.status_text()
                + ("\nBermasalah: " + ", ".join(
                    f"{a['nama']} ({a['_rt']['status']})" for a in masalah)
                   if masalah else "\nBermasalah: tidak ada"))
