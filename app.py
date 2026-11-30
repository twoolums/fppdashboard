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
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from notify import Notifier, merged as merged_notify, EVENT_LABELS, in_season
from history import History
import scenes as scenelib

DATA_DIR = os.environ.get("DATA_DIR", "/data")
HOSTS_FILE = os.path.join(DATA_DIR, "hosts.json")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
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
    "controls_pin": "",    # optional PIN for show controls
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
history = None        # created in main once DATA_DIR exists
custom_scenes = None  # created in main
WLED_META = {}        # ip -> {effects, palettes, at}
LAST_SCENE = {}       # ip -> {name, icon, fx}
state = {}            # small runtime state kept across restarts (last report date)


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
    try:                                   # is a display test running?
        tm = get_json(ip, "/api/testmode")
        res["testing"] = {"on": bool(tm.get("enabled")), "mode": tm.get("mode", ""),
                          "sub": tm.get("subMode", ""), "target": tm.get("channelSet", "")} if tm.get("enabled") else None
    except Exception:
        res["testing"] = None
    vol = num(st.get("volume"))
    res["volume"] = int(vol) if vol is not None else None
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
        start = num(nxt.get("scheduledStartTime"))
        if start:
            res["next_start"] = start / 1000 if start > 1e12 else start
            res["next_name"] = nxt.get("playlistName", "")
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
        "lor": state.get("lor", 0),
    }
    segs = [sg for sg in (state.get("seg") or []) if isinstance(sg, dict)]
    res["wled"]["segs"] = [sg.get("id", i) for i, sg in enumerate(segs)] or [0]
    fx = segs[0].get("fx") if segs else None
    res["wled"]["fx"] = fx
    last = LAST_SCENE.get(ip)
    if last and last.get("fx") == fx and state.get("on"):
        res["wled"]["scene"] = f'{last["icon"]} {last["name"]}'
    elif fx is not None and ip in WLED_META:
        effects = WLED_META[ip]["effects"]
        res["wled"]["effect"] = effects[fx] if 0 <= fx < len(effects) else ""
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


def save_state():
    _save(STATE_FILE, state)


def build_report(hosts_, results, hours=24):
    until = time.time()
    return history.report(hosts_, results, settings, until - hours * 3600, until)


def maybe_daily_report(hosts_, results):
    cfg = notifier.cfg()
    today = time.strftime("%Y-%m-%d")
    try:
        h, m = map(int, cfg["report_time"].split(":"))
    except (ValueError, KeyError):
        return
    t = time.localtime()
    if (t.tm_hour, t.tm_min) < (h, m) or state.get("last_report") == today:
        return
    if "last_report" not in state:        # first start after today's report time: begin tomorrow
        state["last_report"] = today
        save_state()
        return
    state["last_report"] = today          # once per day, even if it's skipped
    save_state()
    if not notifier.can_send("daily_report"):
        return
    title, text = build_report(hosts_, results)
    notifier.send("daily_report", title, text, "low", ["bar_chart"])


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
                history.record(snapshot_hosts, snapshot)
            except Exception as e:
                print("history error:", e, flush=True)
            try:
                notifier.process(snapshot_hosts, snapshot)
                maybe_daily_report(snapshot_hosts, snapshot)
            except Exception as e:
                print("notify error:", e, flush=True)
            wake.wait(max(5, int(settings["poll_seconds"])))
            wake.clear()


# ---------------------------------------------------------------- show controls
def fpp_get(ip, path):
    req = urllib.request.Request(f"http://{ip}{path}")
    with OPENER.open(req, timeout=8) as r:
        return r.read()


def fpp_post(ip, path, body):
    req = urllib.request.Request(f"http://{ip}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=8) as r:
        return r.read()


def cmd(name, *args):
    return "/api/command/" + "/".join(urllib.parse.quote(str(x), safe="") for x in (name,) + args)


def wled_meta(ip, fresh=False):
    m = WLED_META.get(ip)
    if not m or fresh or time.time() - m["at"] > 3600:
        m = {"effects": get_json(ip, "/json/eff"), "palettes": get_json(ip, "/json/pal"), "at": time.time()}
        WLED_META[ip] = m
    return m


def apply_scene(ip, scene, brightness=None, take_over=False):
    meta = wled_meta(ip)
    segs = (status.get(ip) or {}).get("wled", {}).get("segs") or [0]
    payload, fx_name = scenelib.build_state(scene, meta["effects"], meta["palettes"], segs, brightness, take_over)
    fpp_post(ip, "/json/state", payload)
    LAST_SCENE[ip] = {"name": scene["name"], "icon": scene.get("icon", ""), "fx": payload["seg"][0]["fx"]}
    return fx_name


def control(ip, kind, b):
    """Run one control action. Returns an error message or None."""
    action = b.get("action", "")
    try:
        if kind == "fpp":
            if action == "start":
                name = str(b.get("playlist") or "")
                if not name:
                    return "Pick a playlist"
                fpp_get(ip, f"/api/playlist/{urllib.parse.quote(name, safe='')}/start")
            elif action == "stop_now":
                fpp_get(ip, "/api/playlists/stop")
            elif action == "stop_graceful":
                fpp_get(ip, "/api/playlists/stopgracefully")
            elif action == "pause":
                fpp_get(ip, "/api/playlists/pause")
            elif action == "resume":
                fpp_get(ip, "/api/playlists/resume")
            elif action == "next":
                fpp_get(ip, cmd("Next Playlist Item"))
            elif action == "prev":
                fpp_get(ip, cmd("Prev Playlist Item"))
            elif action == "volume":
                v = max(0, min(100, int(b.get("volume", 0))))
                try:
                    fpp_post(ip, "/api/system/volume", {"volume": v})
                except Exception:
                    fpp_get(ip, cmd("Volume Set", v))
            elif action == "test_start":
                pattern = b.get("pattern", "chase")
                target = str(b.get("target") or "").strip()
                if target and not re.fullmatch(r"\d+(-\d+)?(;\d+(-\d+)?)*", target):
                    target = ";".join(t.strip() for t in target.split(";") if t.strip())   # model name(s)
                interval = str(max(100, min(5000, int(b.get("interval", 1000)))))
                if pattern == "solid":
                    color = str(b.get("color", "#ff0000"))
                    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                        return "Pick a color"
                    args = [interval, "RGB Single Color", target or "*", color]
                elif pattern == "cycle":
                    args = [interval, "RGB Cycle", target or "*", "R-G-B"]
                else:
                    args = [interval, "RGB Chase", target or "*", "R-G-B"]
                fpp_post(ip, "/api/command", {"command": "Test Start", "multisyncCommand": bool(b.get("remotes")),
                                              "multisyncHosts": "", "args": args})
            elif action == "test_stop":
                fpp_post(ip, "/api/command", {"command": "Test Stop", "multisyncCommand": bool(b.get("remotes", True)),
                                              "multisyncHosts": "", "args": []})
            elif action == "restart_fppd":
                fpp_get(ip, "/api/system/fppd/restart")
            elif action == "reboot":
                fpp_get(ip, "/api/system/reboot")
            else:
                return "Unknown action"
        elif kind == "wled":
            if action == "power":
                fpp_post(ip, "/json/state", {"on": bool(b.get("on"))})
            elif action == "brightness":
                fpp_post(ip, "/json/state", {"on": True, "bri": max(1, min(255, int(b.get("bri", 128))))})
            elif action == "scene":
                if isinstance(b.get("scene"), dict):          # preview from the editor
                    try:
                        scene = scenelib.CustomScenes.build(b["scene"])
                    except (ValueError, TypeError) as e:
                        return str(e)
                else:
                    scene = custom_scenes.get(str(b.get("scene_id", "")))
                if not scene:
                    return "Unknown scene"
                bri = b.get("brightness")
                apply_scene(ip, scene, int(bri) if bri else None, bool(b.get("take_over")))
            elif action == "preset":
                fpp_post(ip, "/json/state", {"ps": int(b.get("id", 0)), **({"lor": 1} if b.get("take_over") else {})})
                LAST_SCENE.pop(ip, None)
            elif action == "release":
                fpp_post(ip, "/json/state", {"lor": 0})
            else:
                return "Unknown action"
        else:
            return "This device has no controls"
    except Exception as e:
        return f"Device didn't accept it: {getattr(e, 'reason', e)}"
    return None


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

    def pin_ok(self):
        pin = settings.get("controls_pin") or ""
        return not pin or self.headers.get("X-Control-Pin", "") == pin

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
                return self.send(200, {"hosts": out, "settings": {k: v for k, v in settings.items() if k not in ("notify", "controls_pin")},
                                       "notify_on": bool(settings["notify"].get("enabled")), "pin_set": bool(settings.get("controls_pin")), "last_cycle": last_cycle["at"],
                                       "now": time.time(), "ping": bool(PING),
                                       "banner": bool(media_path("banner")), "logo": bool(media_path("logo"))})
        if path.startswith("/api/history/"):
            ip = urllib.parse.unquote(path.rsplit("/", 1)[1])
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            hours = 168 if q.get("hours", ["24"])[0] == "168" else 24
            return self.send(200, history.series(ip, hours, 96 if hours == 24 else 84))
        if path == "/api/report":
            with lock:
                hs, rs = list(hosts), dict(status)
            title, text = build_report(hs, rs)
            return self.send(200, {"title": title, "text": text})
        if path == "/api/scenes":
            return self.send(200, {"categories": scenelib.CATEGORIES, "builtin": scenelib.BUILTIN, "custom": custom_scenes.items})
        if path.startswith("/api/control/") and path.endswith("/wled"):
            ip = urllib.parse.unquote(path.split("/")[3])
            try:
                m = wled_meta(ip)
            except Exception as e:
                return self.send(502, {"error": str(getattr(e, "reason", e))})
            presets = []
            try:
                pj = get_json(ip, "/presets.json")
                presets = sorted(({"id": int(k), "name": v.get("n") or f"Preset {k}"} for k, v in pj.items()
                                  if k != "0" and isinstance(v, dict) and v), key=lambda x: x["id"])
            except Exception:
                pass
            return self.send(200, {"effects": m["effects"], "palettes": m["palettes"], "presets": presets})
        if path.startswith("/api/control/") and path.endswith("/models"):
            ip = urllib.parse.unquote(path.split("/")[3])
            if not self.pin_ok():
                return self.send(401, {"error": "PIN required"})
            try:
                models = get_json(ip, "/api/models?simple=true")
                return self.send(200, {"models": sorted((m if isinstance(m, str) else m.get("Name", "")) for m in models)})
            except Exception as e:
                return self.send(502, {"error": str(getattr(e, "reason", e))})
        if path.startswith("/api/control/") and path.endswith("/playlists"):
            ip = urllib.parse.unquote(path.split("/")[3])
            if not self.pin_ok():
                return self.send(401, {"error": "PIN required"})
            try:
                pls = get_json(ip, "/api/playlists")
                return self.send(200, {"playlists": sorted(p if isinstance(p, str) else p.get("name", "") for p in pls)})
            except Exception as e:
                return self.send(502, {"error": str(getattr(e, "reason", e))})
        if path.startswith("/api/raw/"):
            ip = urllib.parse.unquote(path.rsplit("/", 1)[1])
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
        if self.path.startswith("/api/control/"):
            ip = urllib.parse.unquote(self.path.split("/")[3])
            if not self.pin_ok():
                return self.send(401, {"error": "PIN required"})
            with lock:
                known = next((h for h in hosts if h["ip"] == ip), None)
                kind = (status.get(ip) or {}).get("kind") or (known or {}).get("type")
            if not known:
                return self.send(404, {"error": "Unknown device"})
            err = control(ip, kind, self.jbody())
            if err:
                return self.send(400, {"error": err})
            wake.set()
            return self.send(200, {"ok": True})
        if self.path == "/api/scenes":
            if not self.pin_ok():
                return self.send(401, {"error": "PIN required"})
            try:
                with lock:
                    sc = custom_scenes.upsert(self.jbody())
            except (ValueError, TypeError) as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, sc)
        if self.path == "/api/report/send":
            with lock:
                hs, rs = list(hosts), dict(status)
            title, text = build_report(hs, rs)
            notifier.send("daily_report", title, text, "low", ["bar_chart"], force=True)
            return self.send(200, {"ok": True})
        if self.path == "/api/pin":
            return self.send(200 if self.pin_ok() else 401, {"ok": self.pin_ok()})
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
                    if "controls_pin" in b and b["controls_pin"] != "••••":
                        settings["controls_pin"] = re.sub(r"\D", "", str(b["controls_pin"]))[:8]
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
                for k in ("quiet_start", "quiet_end", "hours_start", "hours_end", "report_time"):
                    h, m = str(cfg[k]).split(":"); cfg[k] = f"{int(h) % 24:02d}:{int(m) % 60:02d}"
                for k in ("season_start", "season_end"):
                    mo, d = str(cfg[k]).split("-"); cfg[k] = f"{int(mo):02d}-{int(d):02d}"
                    if not (1 <= int(mo) <= 12 and 1 <= int(d) <= 31):
                        raise ValueError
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
            ip = urllib.parse.unquote(self.path.rsplit("/", 1)[1])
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
        if self.path.startswith("/api/scenes/"):
            if not self.pin_ok():
                return self.send(401, {"error": "PIN required"})
            with lock:
                ok = custom_scenes.delete(urllib.parse.unquote(self.path.rsplit("/", 1)[1]))
            return self.send(200 if ok else 404, {"ok": ok})
        if self.path.startswith("/api/hosts/"):
            ip = urllib.parse.unquote(self.path.rsplit("/", 1)[1])
            with lock:
                before = len(hosts)
                hosts[:] = [h for h in hosts if h["ip"] != ip]
                status.pop(ip, None); pings.pop(ip, None)
                _save(HOSTS_FILE, hosts)
            if len(hosts) < before:
                history.forget(ip)
            return self.send(200 if len(hosts) < before else 404, {"ok": len(hosts) < before})
        if self.path in ("/api/media/banner", "/api/media/logo"):
            p = media_path(self.path.rsplit("/", 1)[1])
            if p:
                os.remove(p)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    load()
    history = History(os.path.join(DATA_DIR, "history.db"))
    custom_scenes = scenelib.CustomScenes(os.path.join(DATA_DIR, "scenes.json"))
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    threading.Thread(target=poller, daemon=True).start()
    print(f"Show Monitor on :{PORT} watching {len(hosts)} device(s); ping {'available' if PING else 'not found - using TCP timing'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
