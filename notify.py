"""Push notifications: watches check results for events and sends them
to ntfy, Pushover or a Discord webhook."""
import json
import threading
import time
import urllib.parse
import urllib.request
from collections import deque

DEFAULT_NOTIFY = {
    "enabled": False,
    "service": "ntfy",                 # ntfy | pushover | discord
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "ntfy_token": "",
    "pushover_user": "",
    "pushover_token": "",
    "discord_webhook": "",
    "events": {
        "show_started": True,
        "show_stopped": True,
        "device_offline": True,
        "device_online": True,
        "temp_hot": True,
    },
    "offline_after": 2,                # failed checks in a row before alerting
    "quiet_enabled": False,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
}

EVENT_LABELS = {
    "show_started": "Show started", "show_stopped": "Show stopped", "device_offline": "Device offline",
    "device_online": "Device back online", "temp_hot": "Running hot",
}


def merged(cfg):
    out = json.loads(json.dumps(DEFAULT_NOTIFY))
    for k, v in (cfg or {}).items():
        if k == "events" and isinstance(v, dict):
            out["events"].update({e: bool(x) for e, x in v.items() if e in out["events"]})
        elif k in out:
            out[k] = v
    return out


def _mins(hhmm):
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def in_quiet(cfg, now=None):
    if not cfg.get("quiet_enabled"):
        return False
    t = time.localtime(now)
    cur = t.tm_hour * 60 + t.tm_min
    try:
        a, b = _mins(cfg["quiet_start"]), _mins(cfg["quiet_end"])
    except (ValueError, KeyError):
        return False
    return a <= cur < b if a <= b else (cur >= a or cur < b)


def deliver(cfg, title, message, priority="default", tags=None):
    """Send one notification. Raises on failure."""
    svc = cfg.get("service")
    if svc == "ntfy":
        if not cfg.get("ntfy_topic"):
            raise ValueError("Set an ntfy topic first")
        body = {"topic": cfg["ntfy_topic"], "title": title, "message": message,
                "priority": {"low": 2, "default": 3, "high": 4, "urgent": 5}.get(priority, 3),
                "tags": tags or []}
        req = urllib.request.Request(cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/"),
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        if cfg.get("ntfy_token"):
            req.add_header("Authorization", f"Bearer {cfg['ntfy_token']}")
    elif svc == "pushover":
        if not (cfg.get("pushover_user") and cfg.get("pushover_token")):
            raise ValueError("Set your Pushover user key and app token first")
        data = urllib.parse.urlencode({"token": cfg["pushover_token"], "user": cfg["pushover_user"],
                                       "title": title, "message": message,
                                       "priority": 1 if priority in ("high", "urgent") else 0}).encode()
        req = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data, method="POST")
    elif svc == "discord":
        if not cfg.get("discord_webhook", "").startswith("https://"):
            raise ValueError("Paste your Discord webhook URL first")
        req = urllib.request.Request(cfg["discord_webhook"], method="POST",
                                     data=json.dumps({"content": f"**{title}**\n{message}"}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "ShowMonitor"})
    else:
        raise ValueError("Pick a notification service")
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()


class Notifier:
    def __init__(self, get_settings):
        self.get_settings = get_settings
        self.track = {}                 # ip -> event state
        self.log = deque(maxlen=30)

    # -- sending
    def _record(self, event, title, message, result):
        self.log.appendleft({"at": time.time(), "event": event, "title": title, "message": message, "result": result})

    def send(self, event, title, message, priority="default", tags=None):
        cfg = merged(self.get_settings().get("notify"))
        if not cfg["enabled"] or not cfg["events"].get(event, False):
            return
        if in_quiet(cfg):
            self._record(event, title, message, "skipped (quiet hours)")
            return

        def run():
            try:
                deliver(cfg, title, message, priority, tags)
                self._record(event, title, message, "sent")
            except Exception as e:
                self._record(event, title, message, f"failed: {getattr(e, 'reason', e)}")
        threading.Thread(target=run, daemon=True).start()

    def test(self, cfg):
        cfg = merged(cfg)
        try:
            deliver(cfg, "Show Monitor test", "Notifications are working.", "default", ["white_check_mark"])
            self._record("test", "Test notification", "", "sent")
            return None
        except Exception as e:
            err = str(getattr(e, "reason", e))
            self._record("test", "Test notification", "", f"failed: {err}")
            return err

    # -- event detection, called after every check cycle
    def process(self, hosts, results):
        s = self.get_settings()
        cfg = merged(s.get("notify"))
        n_fail = max(1, int(cfg.get("offline_after") or 2))
        unit = s.get("temp_unit", "F")
        fmt_t = (lambda c: f"{c * 9 / 5 + 32:.0f}°F") if unit == "F" else (lambda c: f"{c:.0f}°C")
        live = {h["ip"] for h in hosts}
        for ip in list(self.track):
            if ip not in live:
                del self.track[ip]

        for h in hosts:
            r = results.get(h["ip"])
            if not r:
                continue
            name = h.get("name") or (r.get("info") or {}).get("hostname") or h["ip"]
            ok = r.get("state") == "up"
            playing = r.get("kind") == "fpp" and r.get("play_state") == "playing" and r.get("mode") != "remote"
            hot = max((t["c"] for t in r.get("temps") or []), default=None)
            t = self.track.get(h["ip"])
            if t is None:                       # first look: learn the current state quietly
                self.track[h["ip"]] = {"fails": 0 if ok else 1, "down_sent": False, "down_since": None if ok else time.time(),
                                       "playing": playing, "idle_checks": 0, "show": r.get("playlist") or r.get("song") or "",
                                       "hot_sent": hot is not None and hot >= s.get("temp_hot_c", 75)}
                continue

            # online / offline
            if ok:
                if t["down_sent"]:
                    secs = time.time() - (t["down_since"] or time.time())
                    dur = "under a minute" if secs < 60 else f"{int(secs // 60)} min" if secs < 3600 else f"{secs / 3600:.1f} hours"
                    self.send("device_online", f"🟢 {name} is back online",
                              f"{h['ip']} is responding again (was down {dur}).", "default", ["white_check_mark"])
                t.update(fails=0, down_sent=False, down_since=None)
            else:
                t["fails"] += 1
                t["down_since"] = t["down_since"] or time.time()
                if t["fails"] >= n_fail and not t["down_sent"]:
                    why = r.get("problem") or "Not responding to the network."
                    self.send("device_offline", f"🔴 {name} is {'offline' if r.get('state') == 'down' else 'having a problem'}",
                              f"{h['ip']}: {why}", "high", ["rotating_light"])
                    t["down_sent"] = True

            # show start / stop (player-mode FPP only; remotes follow the master)
            if ok and r.get("kind") == "fpp" and r.get("mode") != "remote":
                if playing:
                    if not t["playing"]:
                        show = r.get("playlist") or r.get("song") or "a sequence"
                        self.send("show_started", "▶️ Show started",
                                  f"{name} is playing {show}" + (f" - first up: {r['song']}" if r.get("playlist") and r.get("song") else ""),
                                  "default", ["arrow_forward"])
                    t.update(playing=True, idle_checks=0, show=r.get("playlist") or r.get("song") or t["show"])
                elif t["playing"]:
                    t["idle_checks"] += 1       # require 2 idle checks so song changes don't count
                    if t["idle_checks"] >= 2:
                        self.send("show_stopped", "⏹️ Show stopped",
                                  f"{name} finished {t['show'] or 'playing'}.", "default", ["stop_button"])
                        t.update(playing=False, idle_checks=0)

            # temperature
            if ok and hot is not None:
                if hot >= s.get("temp_hot_c", 75) and not t["hot_sent"]:
                    self.send("temp_hot", f"🔥 {name} is running hot", f"Temperature is {fmt_t(hot)}.", "high", ["fire"])
                    t["hot_sent"] = True
                elif hot < s.get("temp_warn_c", 60):
                    t["hot_sent"] = False
