"""Show Monitor - status dashboard for FPP players, Falcon controllers and WLED.

Standard library only. A background thread checks every device on a
configurable interval; the web page reads /api/status.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from notify import Notifier, merged as merged_notify, EVENT_LABELS

DATA_DIR = os.environ.get("DATA_DIR", "/data")
HOSTS_FILE = os.path.join(DATA_DIR, "hosts.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
TIMEOUT = float(os.environ.get("TIMEOUT_SECONDS", "3"))
PORT = int(os.environ.get("PORT", "8080"))
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
PING = shutil.which("ping")
TYPES = ("auto", "fpp", "falcon", "wled", "other")
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}

DEFAULT_SETTINGS = {
    "title": os.environ.get("SHOW_NAME", "Light Show Monitor"),
    "subtitle": "Players & controllers",
    "poll_seconds": int(os.environ.get("POLL_SECONDS", "15")),
    "temp_unit": "F",
    "temp_warn_c": 60,     # amber at/above this (140 F)
    "temp_hot_c": 75,      # red at/above this (167 F)
    "notify": {},
}

lock = threading.Lock()
hosts = []          # [{"ip", "name", "type"}]
settings = dict(DEFAULT_SETTINGS)
status = {}         # ip -> latest result
pings = {}          # ip -> deque of (sent, received)
raw = {}            # ip -> last raw responses (for troubleshooting)
wake = threading.Event()
last_cycle = {"at": None}
notifier = Notifier(lambda: settings)


# ---------------------------------------------------------------- storage
def _save(path, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load():
    global hosts
    if os.path.exists(HOSTS_FILE):
        with open(HOSTS_FILE) as f:
            hosts = json.load(f)
    else:
        seed = os.environ.get("FPP_HOSTS", "")
        hosts = [{"ip": ip.strip(), "name": "", "type": "auto"} for ip in seed.split(",") if ip.strip()]
    for h in hosts:                       # upgrade older hosts.json files
        h.setdefault("name", "")
        h.setdefault("type", "auto")
    _save(HOSTS_FILE, hosts)
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE) as f:
            settings.update({k: v for k, v in json.load(f).items() if k in DEFAULT_SETTINGS})
    settings["notify"] = merged_notify(settings.get("notify"))
    _save(SETTINGS_FILE, settings)


# ---------------------------------------------------------------- helpers
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never use a proxy on the LAN


def fetch(ip, path):
    req = urllib.request.Request(f"http://{ip}{path}", headers={"Accept": "*/*"})
    with OPENER.open(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def get_json(ip, path):
    return json.loads(fetch(ip, path))


def num(v):
    try:
        return float(str(v).strip().rstrip("CFcf°% "))
    except (TypeError, ValueError):
        return None


def strip_ext(name):
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"\.(fseq|eseq|mp3|mp4|m4a|wav|ogg|flac|mkv|avi)$", "", name, flags=re.I)


def fmt_secs(s):
    s = int(s or 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m" if h else f"{m}m"


def ping(ip):
    """Returns (sent, received, avg_ms) or None if ping can't be used."""
    host = ip.split(":")[0]
    if PING:
        try:
            out = subprocess.run([PING, "-c", "3", "-W", "1", "-w", "4", host],
                                 capture_output=True, text=True, timeout=8).stdout
            m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", out)
            if m:
                a = re.search(r"= [\d.]+/([\d.]+)/", out)
                return int(m.group(1)), int(m.group(2)), float(a.group(1)) if a else None
        except Exception:
            pass
    # Fallback: time a TCP connection to the web port
    port = int(ip.split(":")[1]) if ":" in ip else 80
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT):
            return 1, 1, (time.time() - t0) * 1000
    except OSError:
        return 1, 0, None


# ---------------------------------------------------------------- device checks
def check_fpp(ip, res):
    st = get_json(ip, "/api/fppd/status")
    raw[ip]["fppd/status"] = st
    res["kind"] = "fpp"
    if st.get("fppd") and st.get("fppd") != "running" and "status_name" not in st:
        res["problem"] = "FPP is reachable but the fppd daemon isn't running"
        res["play_state"] = "stopped"
    else:
        res["play_state"] = st.get("status_name", "unknown")
    res["mode"] = st.get("mode_name", "")
    pl = st.get("current_playlist") or {}
    res["playlist"] = pl.get("playlist", "") if isinstance(pl, dict) else ""
    res["song"] = strip_ext(st.get("current_song") or st.get("current_sequence"))
    res["sequence"] = strip_ext(st.get("current_sequence"))
    played, left = num(st.get("seconds_played")), num(st.get("seconds_remaining"))
    if played is not None and left is not None and played + left > 0:
        res["progress"] = {"played": played, "left": left}
    res["uptime"] = st.get("uptime", "")
    res["warnings"] = [w if isinstance(w, str) else w.get("message", str(w)) for w in (st.get("warnings") or [])]
    temps, other = [], []
    for s in st.get("sensors") or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("valueType", "")).lower() == "temperature" and num(s.get("value")) is not None:
            temps.append({"label": s.get("label", "CPU").rstrip(": "), "c": num(s.get("value"))})
        else:
            other.append({"label": s.get("label", "").rstrip(": "), "value": s.get("formatted", s.get("value", ""))})
    res["temps"], res["sensors"] = temps, other
    sched = st.get("scheduler") or {}
    nxt = sched.get("nextPlaylist") if isinstance(sched, dict) else None
    if isinstance(nxt, dict) and nxt.get("playlistName"):
        res["next"] = f'{nxt.get("playlistName")} · {nxt.get("scheduledStartTimeStr", "")}'.strip(" ·")
    # system info changes rarely - refresh every 10 minutes
    info = (status.get(ip) or {}).get("info") or {}
    if not info or time.time() - info.get("_at", 0) > 600:
        try:
            si = get_json(ip, "/api/system/info")
            raw[ip]["system/info"] = si
            util = si.get("Utilization") or {}
            info = {"_at": time.time(), "hostname": si.get("HostName", ""), "version": si.get("Version", ""),
                    "platform": si.get("Platform", ""), "variant": si.get("Variant", ""),
                    "cpu": num(util.get("CPU")), "memory": num(util.get("Memory"))}
        except Exception:
            pass
    res["info"] = info


def check_wled(ip, res):
    info = get_json(ip, "/json/info")
    if "ver" not in info or "leds" not in info:
        raise ValueError("not a WLED device")
    raw[ip]["json/info"] = info
    res["kind"] = "wled"
    try:
        state = get_json(ip, "/json/state")
        raw[ip]["json/state"] = state
    except Exception:
        state = {}
    leds, wifi = info.get("leds") or {}, info.get("wifi") or {}
    res["info"] = {"hostname": info.get("name", ""), "version": info.get("ver", ""),
                   "platform": (info.get("arch") or "").upper()}
    res["wled"] = {
        "on": state.get("on"), "bri": round(state["bri"] / 255 * 100) if isinstance(state.get("bri"), int) else None,
        "leds": leds.get("count"), "fps": leds.get("fps"), "power_ma": leds.get("pwr"),
        "signal": wifi.get("signal"), "rssi": wifi.get("rssi"),
        "live": bool(info.get("live")), "live_mode": info.get("lm", ""), "live_ip": info.get("lip", ""),
        "preset": state.get("ps") if isinstance(state.get("ps"), int) and state.get("ps", -1) > 0 else None,
    }
    res["uptime"] = fmt_secs(info.get("uptime"))
    res["play_state"] = "live" if res["wled"]["live"] else ("on" if state.get("on") else "off")


FALCON_MODELS = {}  # filled in if/when model codes are confirmed


def check_falcon(ip, res):
    txt = fetch(ip, "/status.xml")
    root = ET.fromstring(txt)
    vals = {el.tag: (el.text or "").strip() for el in root.iter() if el is not root}
    raw[ip]["status.xml"] = vals
    res["kind"] = "falcon"

    def pick(*keys):
        for k in keys:
            if vals.get(k):
                return vals[k]
        return ""
    res["info"] = {"hostname": pick("n", "name", "nm"), "version": pick("fv", "v", "ver", "firmware"),
                   "platform": "Falcon controller"}
    temps = []
    for key, label in (("t1", "Temp 1"), ("t2", "Temp 2"), ("t3", "Processor")):
        v = num(vals.get(key))
        if v is not None and v != 0:
            temps.append({"label": label, "c": v / 10 if v > 150 else v})
    res["temps"] = temps
    volts = []
    for key, label in (("v1", "Bank 1"), ("v2", "Bank 2")):
        v = num(vals.get(key))
        if v is not None and v != 0:
            volts.append({"label": label, "value": f"{v / 10 if v > 60 else v:.1f} V"})
    res["sensors"] = volts
    up = num(pick("u", "up", "uptime"))
    if up:
        res["uptime"] = fmt_secs(up)


CHECKS = {"fpp": check_fpp, "wled": check_wled, "falcon": check_falcon}


def check(host):
    ip, typ = host["ip"], host.get("type", "auto")
    prev = status.get(ip, {})
    raw[ip] = {}
    res = {"ip": ip, "checked": time.time(), "last_up": prev.get("last_up"), "info": prev.get("info", {}),
           "kind": prev.get("kind", typ if typ != "auto" else "")}

    p = ping(ip)
    hist = pings.setdefault(ip, deque(maxlen=20))
    if p:
        hist.append((p[0], p[1]))
        res["latency_ms"] = round(p[2], 1) if p[2] is not None else None
    sent = sum(s for s, _ in hist)
    res["loss_pct"] = round(100 * (sent - sum(r for _, r in hist)) / sent, 1) if sent else None
    pinged = bool(p and p[1])

    order = [typ] if typ in CHECKS else (["fpp", "wled", "falcon"] if typ == "auto" else [])
    if typ == "auto" and prev.get("kind") in CHECKS:          # try the last detected type first
        order.remove(prev["kind"]); order.insert(0, prev["kind"])
    err = None
    for kind in order:
        try:
            CHECKS[kind](ip, res)
            res["state"] = "degraded" if res.get("problem") else "up"
            res["last_up"] = time.time()
            if typ == "auto":                                  # remember what we found
                with lock:
                    for h in hosts:
                        if h["ip"] == ip and h.get("type") == "auto":
                            h["type"] = kind
                            _save(HOSTS_FILE, hosts)
            return res
        except Exception as e:
            err = str(getattr(e, "reason", e))[:140]
    if typ == "other":
        res["kind"] = "other"
        res["state"] = "up" if pinged else "down"
        if pinged:
            res["last_up"] = time.time()
        return res
    res["error"] = err
    if pinged:
        res["state"] = "degraded"
        res["problem"] = "Answers ping, but its web interface isn't responding"
    else:
        res["state"] = "down"
    return res


def poller():
    with ThreadPoolExecutor(max_workers=24) as pool:
        while True:
            with lock:
                current = list(hosts)
            for r in pool.map(check, current):
                with lock:
                    status[r["ip"]] = r
            with lock:
                live = {h["ip"] for h in hosts}
                for ip in list(status):
                    if ip not in live:
                        status.pop(ip, None); pings.pop(ip, None); raw.pop(ip, None)
                last_cycle["at"] = time.time()
                snapshot_hosts, snapshot = list(hosts), dict(status)
            try:
                notifier.process(snapshot_hosts, snapshot)
            except Exception as e:
                print("notify error:", e, flush=True)
            wake.wait(max(5, int(settings["poll_seconds"])))
            wake.clear()


# ---------------------------------------------------------------- web
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$")


def media_path(kind):
    for ext in IMAGE_TYPES.values():
        p = os.path.join(DATA_DIR, f"{kind}.{ext}")
        if os.path.exists(p):
            return p
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self, limit=1_000_000):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, limit)) if n else b""

    def jbody(self):
        try:
            return json.loads(self.body() or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/status":
            with lock:
                out = [{**h, **status.get(h["ip"], {"ip": h["ip"], "state": "pending"}), "type": h["type"]}
                       for h in hosts]
                return self.send(200, {"hosts": out, "settings": {k: v for k, v in settings.items() if k != "notify"},
                                       "notify_on": bool(settings["notify"].get("enabled")), "last_cycle": last_cycle["at"],
                                       "now": time.time(), "ping": bool(PING),
                                       "banner": bool(media_path("banner")), "logo": bool(media_path("logo"))})
        if path.startswith("/api/raw/"):
            ip = path.rsplit("/", 1)[1]
            return self.send(200, raw.get(ip, {}))
        if path in ("/media/banner", "/media/logo"):
            p = media_path(path.rsplit("/", 1)[1])
            if not p:
                return self.send(404, {"error": "none"})
            ext = p.rsplit(".", 1)[1]
            ctype = {v: k for k, v in IMAGE_TYPES.items()}[ext]
            with open(p, "rb") as f:
                return self.send(200, f.read(), ctype)
        if path == "/api/notify":
            with lock:
                return self.send(200, {"config": settings["notify"], "log": list(notifier.log), "labels": EVENT_LABELS})
        if path == "/health":
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/hosts":
            b = self.jbody()
            ip, name, typ = str(b.get("ip", "")).strip(), str(b.get("name", "")).strip()[:40], b.get("type", "auto")
            if not HOST_RE.match(ip):
                return self.send(400, {"error": "Enter an IP address or hostname"})
            if typ not in TYPES:
                return self.send(400, {"error": "Unknown device type"})
            with lock:
                if any(h["ip"] == ip for h in hosts):
                    return self.send(409, {"error": f"{ip} is already on the list"})
                hosts.append({"ip": ip, "name": name, "type": typ})
                _save(HOSTS_FILE, hosts)
            wake.set()
            return self.send(201, {"ok": True})
        if self.path == "/api/refresh":
            wake.set()
            return self.send(200, {"ok": True})
        if self.path == "/api/order":
            order = self.jbody().get("order", [])
            with lock:
                pos = {ip: i for i, ip in enumerate(order)}
                hosts.sort(key=lambda h: pos.get(h["ip"], 1e9))
                _save(HOSTS_FILE, hosts)
            return self.send(200, {"ok": True})
        if self.path == "/api/settings":
            b = self.jbody()
            with lock:
                try:
                    if "title" in b: settings["title"] = str(b["title"]).strip()[:60] or DEFAULT_SETTINGS["title"]
                    if "subtitle" in b: settings["subtitle"] = str(b["subtitle"]).strip()[:80]
                    if "poll_seconds" in b: settings["poll_seconds"] = max(5, min(3600, int(b["poll_seconds"])))
                    if b.get("temp_unit") in ("F", "C"): settings["temp_unit"] = b["temp_unit"]
                    if "temp_warn_c" in b: settings["temp_warn_c"] = float(b["temp_warn_c"])
                    if "temp_hot_c" in b: settings["temp_hot_c"] = float(b["temp_hot_c"])
                except (TypeError, ValueError):
                    return self.send(400, {"error": "Invalid value"})
                _save(SETTINGS_FILE, settings)
            wake.set()
            return self.send(200, settings)
        if self.path == "/api/notify":
            b = self.jbody()
            try:
                cfg = merged_notify(b)
                cfg["offline_after"] = max(1, min(20, int(cfg["offline_after"])))
                for k in ("quiet_start", "quiet_end"):
                    h, m = str(cfg[k]).split(":"); cfg[k] = f"{int(h) % 24:02d}:{int(m) % 60:02d}"
                if cfg["service"] not in ("ntfy", "pushover", "discord"):
                    raise ValueError
            except (TypeError, ValueError):
                return self.send(400, {"error": "Check the notification settings"})
            with lock:
                settings["notify"] = cfg
                _save(SETTINGS_FILE, settings)
            return self.send(200, {"ok": True})
        if self.path == "/api/notify/test":
            err = notifier.test(self.jbody())
            return self.send(400 if err else 200, {"error": err} if err else {"ok": True})
        if self.path in ("/api/media/banner", "/api/media/logo"):
            kind = self.path.rsplit("/", 1)[1]
            ctype = (self.headers.get("Content-Type") or "").split(";")[0]
            if ctype not in IMAGE_TYPES:
                return self.send(400, {"error": "Use a PNG, JPG, WebP or GIF image"})
            data = self.body(limit=10_000_000)
            old = media_path(kind)
            if old:
                os.remove(old)
            with open(os.path.join(DATA_DIR, f"{kind}.{IMAGE_TYPES[ctype]}"), "wb") as f:
                f.write(data)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def do_PUT(self):
        if self.path.startswith("/api/hosts/"):
            ip = self.path.rsplit("/", 1)[1]
            b = self.jbody()
            new_ip = str(b.get("ip", ip)).strip()
            if not HOST_RE.match(new_ip) or b.get("type", "auto") not in TYPES:
                return self.send(400, {"error": "Check the IP address and type"})
            with lock:
                if new_ip != ip and any(h["ip"] == new_ip for h in hosts):
                    return self.send(409, {"error": f"{new_ip} is already on the list"})
                for h in hosts:
                    if h["ip"] == ip:
                        h["name"] = str(b.get("name", h["name"])).strip()[:40]
                        if b.get("type") and b["type"] != h["type"]:
                            h["type"] = b["type"]
                            status.pop(ip, None)
                        if new_ip != ip:
                            h["ip"] = new_ip
                            status.pop(ip, None); pings.pop(ip, None)
                        _save(HOSTS_FILE, hosts)
                        wake.set()
                        return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        self.send(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path.startswith("/api/hosts/"):
            ip = self.path.rsplit("/", 1)[1]
            with lock:
                before = len(hosts)
                hosts[:] = [h for h in hosts if h["ip"] != ip]
                status.pop(ip, None); pings.pop(ip, None)
                _save(HOSTS_FILE, hosts)
            return self.send(200 if len(hosts) < before else 404, {"ok": len(hosts) < before})
        if self.path in ("/api/media/banner", "/api/media/logo"):
            p = media_path(self.path.rsplit("/", 1)[1])
            if p:
                os.remove(p)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    load()
    threading.Thread(target=poller, daemon=True).start()
    print(f"Show Monitor on :{PORT} watching {len(hosts)} device(s); ping {'available' if PING else 'not found - using TCP timing'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
