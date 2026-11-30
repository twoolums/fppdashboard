"""Push notifications: watches check results for events and sends them
to ntfy, Pushover or a Discord webhook."""
import json
import threading
import time
import urllib.error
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
        "show_missed": True,
        "device_offline": True,
        "device_online": True,
        "temp_hot": True,
        "daily_report": True,
    },
    "offline_after": 2,                # failed checks in a row before alerting
    "quiet_enabled": False,            # mute everything between these times
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "hours_enabled": False,            # device alerts (offline / back online / hot) only between these times
    "hours_start": "16:00",
    "hours_end": "23:59",
    "season_enabled": False,           # send nothing at all outside this date range
    "season_start": "10-01",           # MM-DD
    "season_end": "01-10",
    "report_time": "08:00",            # daily report, covers the previous 24 hours
}

EVENT_LABELS = {
    "show_started": "Show started", "show_stopped": "Show stopped",
    "show_missed": "Scheduled show didn't start", "device_offline": "Device offline",
    "device_online": "Device back online", "temp_hot": "Running hot", "daily_report": "Daily show report",
}
DEVICE_EVENTS = {"device_offline", "device_online", "temp_hot"}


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


def _in_window(start, end, cur):
    return start <= cur < end if start <= end else (cur >= start or cur < end)


def in_quiet(cfg, now=None):
    if not cfg.get("quiet_enabled"):
        return False
    t = time.localtime(now)
    try:
        return _in_window(_mins(cfg["quiet_start"]), _mins(cfg["quiet_end"]), t.tm_hour * 60 + t.tm_min)
    except (ValueError, KeyError):
        return False


def in_show_hours(cfg, now=None):
    if not cfg.get("hours_enabled"):
        return True
    t = time.localtime(now)
    try:
        return _in_window(_mins(cfg["hours_start"]), _mins(cfg["hours_end"]), t.tm_hour * 60 + t.tm_min)
    except (ValueError, KeyError):
        return True


def in_season(cfg, now=None):
    if not cfg.get("season_enabled"):
        return True
    t = time.localtime(now)
    try:
        sm, sd = map(int, cfg["season_start"].split("-"))
        em, ed = map(int, cfg["season_end"].split("-"))
    except (ValueError, KeyError, AttributeError):
        return True
    cur, a, b = (t.tm_mon, t.tm_mday), (sm, sd), (em, ed)
    return a <= cur <= b if a <= b else (cur >= a or cur <= b)


def blocked_reason(cfg, event, now=None):
    """Why this event can't be sent right now, or None if it can."""
    if not cfg.get("enabled"):
        return "notifications off"
    if not cfg["events"].get(event, False):
        return "event turned off"
    if not in_season(cfg, now):
        return "outside show season"
    if in_quiet(cfg, now):
        return "quiet hours"
    if event in DEVICE_EVENTS and not in_show_hours(cfg, now):
        return "outside show hours"
    return None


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
    req.add_header("User-Agent", "ShowMonitor/1.1 (+https://github.com/twoolums/fppdashboard)")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except urllib.error.HTTPError as e:
        # Include the server's own explanation, e.g. ntfy's {"error":"forbidden"} or a proxy's block page
        detail = e.read(300).decode("utf-8", "replace").strip()
        try:
            detail = json.loads(detail).get("error", detail)
        except (ValueError, AttributeError):
            detail = " ".join(detail.split())[:160]
        hint = ""
        if e.code in (401, 403) and svc == "ntfy":
            hint = (" - the ntfy server requires login for this topic; add an access token"
                    if not cfg.get("ntfy_token") else " - this token isn't allowed to publish to this topic")
        raise ValueError(f"HTTP {e.code}: {detail or e.reason}{hint}") from None


class Notifier:
    def __init__(self, get_settings):
        self.get_settings = get_settings
        self.track = {}                 # ip -> event state
        self.log = deque(maxlen=40)

    def cfg(self):
        return merged(self.get_settings().get("notify"))

    # -- sending
    def _record(self, event, title, message, result):
        self.log.appendleft({"at": time.time(), "event": event, "title": title, "message": message, "result": result})

    def can_send(self, event):
        return blocked_reason(self.cfg(), event) is None

    def send(self, event, title, message, priority="default", tags=None, force=False):
        """Queue a notification. Returns True if it was sent (or queued), False if blocked."""
        cfg = self.cfg()
        if not force and blocked_reason(cfg, event):
            return False

        def run():
            try:
                deliver(cfg, title, message, priority, tags)
                self._record(event, title, message, "sent")
            except Exception as e:
                self._record(event, title, message, f"failed: {getattr(e, 'reason', e)}")
        threading.Thread(target=run, daemon=True).start()
        return True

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
        cfg = self.cfg()
        n_fail = max(1, int(cfg.get("offline_after") or 2))
        hot_c, warm_c = s.get("temp_hot_c", 75), s.get("temp_warn_c", 60)
        fmt_t = (lambda c: f"{c * 9 / 5 + 32:.0f}°F") if s.get("temp_unit", "F") == "F" else (lambda c: f"{c:.0f}°C")
        now = time.time()
        live = {h["ip"] for h in hosts}
        for ip in list(self.track):
            if ip not in live:
                del self.track[ip]

        for h in hosts:
            r = results.get(h["ip"])
            if not r or r.get("state") in (None, "pending"):
                continue
            name = h.get("name") or (r.get("info") or {}).get("hostname") or h["ip"]
            ok = r.get("state") == "up"
            is_player = r.get("kind") == "fpp" and r.get("mode") != "remote"
            in_show = is_player and r.get("play_state") in ("playing", "paused")
            hot = max((t["c"] for t in r.get("temps") or []), default=None)
            t = self.track.get(h["ip"])
            if t is None:                       # first look: learn the current state quietly
                self.track[h["ip"]] = {"fails": 0 if ok else 1, "down_sent": False, "down_since": None if ok else now,
                                       "playing": in_show, "idle_checks": 0, "show": r.get("playlist") or r.get("song") or "",
                                       "hot": hot is not None and hot >= hot_c, "hot_sent": hot is not None and hot >= hot_c,
                                       "expect": None, "expect_name": ""}
                continue

            # online / offline (an alert held back by show hours fires once the window opens)
            if ok:
                if t["down_sent"]:
                    secs = now - (t["down_since"] or now)
                    dur = "under a minute" if secs < 60 else f"{int(secs // 60)} min" if secs < 3600 else f"{secs / 3600:.1f} hours"
                    self.send("device_online", f"🟢 {name} is back online",
                              f"{h['ip']} is responding again (was down {dur}).", "default", ["white_check_mark"])
                t.update(fails=0, down_sent=False, down_since=None)
            else:
                t["fails"] += 1
                t["down_since"] = t["down_since"] or now
                if t["fails"] >= n_fail and not t["down_sent"]:
                    why = r.get("problem") or "Not responding to the network."
                    if self.send("device_offline", f"🔴 {name} is {'offline' if r.get('state') == 'down' else 'having a problem'}",
                                 f"{h['ip']}: {why}", "high", ["rotating_light"]):
                        t["down_sent"] = True

            # show start / stop (player-mode FPP only; remotes follow the master)
            if ok and is_player:
                if in_show:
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

            # scheduled show that never started (checked 5 minutes after its start time)
            if is_player:
                if t["expect"] and in_show and now >= t["expect"] - 120:
                    t["expect"] = None                       # it started - all good
                elif t["expect"] and now > t["expect"] + 300:
                    if ok and not in_show:
                        self.send("show_missed", "⚠️ Show didn't start",
                                  f"{t['expect_name'] or 'A playlist'} was scheduled for "
                                  f"{time.strftime('%-I:%M %p', time.localtime(t['expect']))}, but {name} is "
                                  f"{r.get('play_state') or 'idle'}.", "high", ["warning"])
                    t["expect"] = None
                nxt = r.get("next_start")
                if not t["expect"] and nxt and nxt > now and not in_show:
                    t["expect"], t["expect_name"] = nxt, r.get("next_name", "")

            # temperature (held back alerts fire once allowed, like offline)
            if ok and hot is not None:
                if hot >= hot_c and not t["hot_sent"]:
                    if self.send("temp_hot", f"🔥 {name} is running hot", f"Temperature is {fmt_t(hot)}.", "high", ["fire"]):
                        t["hot_sent"] = True
                elif hot < warm_c:
                    t["hot_sent"] = False
