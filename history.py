"""History: stores every check in SQLite so the page can draw charts and
the daily report can summarise last night's show."""
import sqlite3
import threading
import time
from collections import Counter

KEEP_DAYS = 30


class History:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS samples (ts INTEGER, ip TEXT, up INTEGER, lat REAL, temp REAL, playing INTEGER);
            CREATE INDEX IF NOT EXISTS samples_ip_ts ON samples(ip, ts);
            CREATE TABLE IF NOT EXISTS plays (id INTEGER PRIMARY KEY, ip TEXT, song TEXT, playlist TEXT, start INTEGER, end INTEGER);
            CREATE INDEX IF NOT EXISTS plays_start ON plays(start);
            CREATE TABLE IF NOT EXISTS outages (id INTEGER PRIMARY KEY, ip TEXT, start INTEGER, end INTEGER);
            CREATE INDEX IF NOT EXISTS outages_start ON outages(start);
        """)
        self.open_play = {}      # ip -> (row id, song)
        self.open_outage = {}    # ip -> row id
        self.last_prune = 0
        with self.lock:          # close anything left open by a restart
            now = int(time.time())
            self.db.execute("UPDATE plays SET end=? WHERE end IS NULL", (now,))
            self.db.execute("UPDATE outages SET end=? WHERE end IS NULL", (now,))
            self.db.commit()

    # ------------------------------------------------------------ recording
    def record(self, hosts, results):
        now = int(time.time())
        rows = []
        with self.lock:
            for h in hosts:
                r = results.get(h["ip"])
                if not r or r.get("state") in (None, "pending"):
                    continue
                ip = h["ip"]
                up = r["state"] == "up"
                temp = max((t["c"] for t in r.get("temps") or []), default=None)
                is_player = r.get("kind") == "fpp" and r.get("mode") != "remote"
                playing = up and r.get("kind") == "fpp" and r.get("play_state") == "playing"
                rows.append((now, ip, 1 if up else 0, r.get("latency_ms"), temp, 1 if playing else 0))

                # songs played (player-mode FPPs only, so remotes don't double count)
                song = (r.get("song") or r.get("sequence") or "") if playing and is_player else ""
                cur = self.open_play.get(ip)
                if cur and cur[1] != song:
                    self.db.execute("UPDATE plays SET end=? WHERE id=?", (now, cur[0]))
                    self.open_play.pop(ip)
                    cur = None
                if song and not cur:
                    c = self.db.execute("INSERT INTO plays (ip, song, playlist, start) VALUES (?,?,?,?)",
                                        (ip, song, r.get("playlist") or "", now))
                    self.open_play[ip] = (c.lastrowid, song)

                # outages
                if not up and ip not in self.open_outage:
                    c = self.db.execute("INSERT INTO outages (ip, start) VALUES (?,?)", (ip, now))
                    self.open_outage[ip] = c.lastrowid
                elif up and ip in self.open_outage:
                    self.db.execute("UPDATE outages SET end=? WHERE id=?", (now, self.open_outage.pop(ip)))
            self.db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?)", rows)
            if now - self.last_prune > 3600:
                cut = now - KEEP_DAYS * 86400
                for t, col in (("samples", "ts"), ("plays", "start"), ("outages", "start")):
                    self.db.execute(f"DELETE FROM {t} WHERE {col} < ?", (cut,))
                self.last_prune = now
            self.db.commit()

    def forget(self, ip):
        with self.lock:
            for t in ("samples", "plays", "outages"):
                self.db.execute(f"DELETE FROM {t} WHERE ip=?", (ip,))
            self.db.commit()
            self.open_play.pop(ip, None)
            self.open_outage.pop(ip, None)

    # ------------------------------------------------------------ charts
    def series(self, ip, hours=24, buckets=96):
        now = int(time.time())
        since = now - hours * 3600
        size = hours * 3600 / buckets
        with self.lock:
            rows = self.db.execute("""
                SELECT CAST((ts - ?) / ? AS INTEGER) b, AVG(up), MAX(temp), AVG(lat), AVG(playing), COUNT(*)
                FROM samples WHERE ip=? AND ts>=? GROUP BY b ORDER BY b""", (since, size, ip, since)).fetchall()
        out = [None] * buckets
        for b, up, temp, lat, playing, n in rows:
            if 0 <= b < buckets:
                out[b] = {"up": round(up, 3), "temp": temp, "lat": round(lat, 1) if lat is not None else None,
                          "play": round(playing, 3)}
        return {"since": since, "until": now, "hours": hours, "buckets": out}

    # ------------------------------------------------------------ daily report
    def report(self, hosts, results, settings, since, until):
        names = {h["ip"]: h.get("name") or (results.get(h["ip"], {}).get("info") or {}).get("hostname") or h["ip"]
                 for h in hosts}
        unit = settings.get("temp_unit", "F")
        ft = (lambda c: f"{c * 9 / 5 + 32:.0f}°F") if unit == "F" else (lambda c: f"{c:.0f}°C")
        clock = lambda ts: time.strftime("%-I:%M %p", time.localtime(ts))
        with self.lock:
            plays = self.db.execute("SELECT ip, song, playlist, start, COALESCE(end, ?) FROM plays "
                                    "WHERE start < ? AND COALESCE(end, ?) > ? ORDER BY start",
                                    (until, until, until, since)).fetchall()
            outs = self.db.execute("SELECT ip, start, COALESCE(end, ?) FROM outages "
                                   "WHERE start < ? AND COALESCE(end, ?) > ? ORDER BY start",
                                   (until, until, until, since)).fetchall()
            temps = self.db.execute("SELECT ip, MAX(temp) FROM samples WHERE ts BETWEEN ? AND ? "
                                    "AND temp IS NOT NULL GROUP BY ip", (since, until)).fetchall()
        lines = []
        # show time = merged play intervals
        if plays:
            spans = []
            for _, _, _, s, e in plays:
                s, e = max(s, since), min(e, until)
                if spans and s <= spans[-1][1] + 120:        # gaps under 2 min between songs = same show
                    spans[-1][1] = max(spans[-1][1], e)
                else:
                    spans.append([s, e])
            spans = [sp for sp in spans if sp[1] - sp[0] >= 120] or spans   # skip test blips under 2 min
            total = sum(e - s for s, e in spans)
            when = ", ".join(f"{clock(s)} – {clock(e)}" for s, e in spans[:3]) + (" …" if len(spans) > 3 else "")
            lines.append(f"🎶 Show ran {when} ({total // 3600}h {total % 3600 // 60}m)")
            songs = Counter(p[1] for p in plays if p[4] - p[3] >= 20)    # ignore blips under 20 s
            if songs:
                top, n = songs.most_common(1)[0]
                lines.append(f"{sum(songs.values())} songs played" + (f" · most played: {top} ({n}×)" if n > 1 else ""))
        else:
            lines.append("💤 No show played.")
        # outages longer than a minute
        real = [(ip, s, e) for ip, s, e in outs if e - s >= 60]
        if real:
            parts = [f"{names.get(ip, ip)} {max(1, (e - s) // 60)} min ({clock(s)})" for ip, s, e in real[:5]]
            lines.append("🔴 Outages: " + "; ".join(parts) + (f" and {len(real) - 5} more" if len(real) > 5 else ""))
        else:
            lines.append("✅ No outages.")
        if temps:
            ip, t = max(temps, key=lambda x: x[1])
            lines.append(f"🌡 Hottest: {names.get(ip, ip)} {ft(t)}")
        down_now = [names[h["ip"]] for h in hosts if results.get(h["ip"], {}).get("state") in ("down", "degraded")]
        lines.append(f"⚠️ Still down: {', '.join(down_now)}" if down_now else f"All {len(hosts)} devices online now.")
        title = "📊 Show report – " + time.strftime("%a %b %-d", time.localtime(since + (until - since) / 2))
        return title, "\n".join(lines)
