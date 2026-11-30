"""WLED scenes: a built-in library of themed looks plus user-made ones.

Effects and palettes are stored by NAME, not number - WLED renumbers them
between versions - and each scene lists fallbacks in case a device's firmware
doesn't have the first choice."""
import json
import os
import re
import time

# fx: effect names to try in order. pal: palette name ("Colors Only" = just the scene's colors).
# sx = speed, ix = intensity (0-255). bri = brightness 1-100 (optional).
BUILTIN = [
    # ---------------------------------------------------------------- Holidays
    {"id": "xmas-classic", "cat": "Holidays", "icon": "🎄", "name": "Classic Christmas",
     "colors": ["#ff0000", "#00b400", "#ffb46b"], "fx": ["Twinklefox", "Twinkle"], "pal": "Colors Only", "sx": 90, "ix": 170},
    {"id": "xmas-candycane", "cat": "Holidays", "icon": "🍬", "name": "Candy Cane",
     "colors": ["#ff0000", "#ffffff", "#ff0000"], "fx": ["Candy Cane", "Running", "Theater"], "pal": "Colors Only", "sx": 70, "ix": 128},
    {"id": "xmas-c9", "cat": "Holidays", "icon": "🎁", "name": "Retro C9 Bulbs",
     "colors": ["#ff0000", "#00b400", "#0040ff"], "fx": ["Palette", "Solid"], "pal": "C9", "sx": 10, "ix": 128},
    {"id": "xmas-winter", "cat": "Holidays", "icon": "❄️", "name": "Winter Wonderland",
     "colors": ["#a0d8ff", "#ffffff", "#2060ff"], "fx": ["Twinklefox", "Sparkle", "Twinkle"], "pal": "Colors Only", "sx": 70, "ix": 200},
    {"id": "xmas-snowfall", "cat": "Holidays", "icon": "🌨️", "name": "Snowfall",
     "colors": ["#ffffff", "#000020", "#a0d8ff"], "fx": ["Drip", "Meteor", "Twinkle"], "pal": "Colors Only", "sx": 80, "ix": 120},
    {"id": "halloween", "cat": "Holidays", "icon": "🎃", "name": "Halloween",
     "colors": ["#ff5000", "#7a00ff", "#30ff00"], "fx": ["Halloween", "Running Dual", "Running"], "pal": "Colors Only", "sx": 80, "ix": 128},
    {"id": "halloween-flicker", "cat": "Holidays", "icon": "🕯️", "name": "Spooky Flicker",
     "colors": ["#ff5000", "#7a00ff", "#000000"], "fx": ["Candle Multi", "Candle", "Fire Flicker"], "pal": "Colors Only", "sx": 110, "ix": 200},
    {"id": "halloween-eyes", "cat": "Holidays", "icon": "👀", "name": "Glowing Eyes",
     "colors": ["#ff0000", "#000000", "#30ff00"], "fx": ["Halloween Eyes", "Twinkle"], "pal": "Colors Only", "sx": 128, "ix": 128},
    {"id": "thanksgiving", "cat": "Holidays", "icon": "🦃", "name": "Thanksgiving",
     "colors": ["#ff6a00", "#c08000", "#a02000"], "fx": ["Colorwaves", "Palette", "Solid"], "pal": "Autumn", "sx": 40, "ix": 128},
    {"id": "july4", "cat": "Holidays", "icon": "🇺🇸", "name": "Fourth of July",
     "colors": ["#ff0000", "#ffffff", "#0030ff"], "fx": ["Starburst", "Fireworks", "Twinklefox"], "pal": "Colors Only", "sx": 160, "ix": 160},
    {"id": "patriotic", "cat": "Holidays", "icon": "🎖️", "name": "Red, White & Blue",
     "colors": ["#ff0000", "#ffffff", "#0030ff"], "fx": ["Tri Wipe", "Running", "Wipe"], "pal": "Colors Only", "sx": 60, "ix": 128},
    {"id": "newyear", "cat": "Holidays", "icon": "🎆", "name": "New Year's Eve",
     "colors": ["#ffc040", "#ffffff", "#c0c0ff"], "fx": ["Fireworks", "Starburst", "Sparkle"], "pal": "Colors Only", "sx": 170, "ix": 170},
    {"id": "valentines", "cat": "Holidays", "icon": "💘", "name": "Valentine's",
     "colors": ["#ff0020", "#ff3080", "#ffc0d0"], "fx": ["Heartbeat", "Twinklefox", "Breathe"], "pal": "Colors Only", "sx": 90, "ix": 128},
    {"id": "stpatricks", "cat": "Holidays", "icon": "☘️", "name": "St. Patrick's",
     "colors": ["#00c000", "#80ff40", "#ffb000"], "fx": ["Twinklefox", "Colortwinkles", "Twinkle"], "pal": "Colors Only", "sx": 90, "ix": 180},
    {"id": "easter", "cat": "Holidays", "icon": "🐣", "name": "Easter",
     "colors": ["#ffa0c8", "#fff080", "#a0d0ff"], "fx": ["Colortwinkles", "Twinklefox", "Twinkle"], "pal": "Colors Only", "sx": 70, "ix": 160},
    # ---------------------------------------------------------------- Accents
    {"id": "warm-white", "cat": "Accents", "icon": "💡", "name": "Warm White",
     "colors": ["#ffb46b", "#000000", "#000000"], "fx": ["Solid"], "pal": "Default", "sx": 128, "ix": 128, "bri": 70},
    {"id": "cool-white", "cat": "Accents", "icon": "🤍", "name": "Cool White",
     "colors": ["#e6eeff", "#000000", "#000000"], "fx": ["Solid"], "pal": "Default", "sx": 128, "ix": 128, "bri": 70},
    {"id": "candlelight", "cat": "Accents", "icon": "🕯️", "name": "Candlelight",
     "colors": ["#ff8a20", "#000000", "#000000"], "fx": ["Candle Multi", "Candle"], "pal": "Default", "sx": 96, "ix": 200, "bri": 60},
    {"id": "soft-breathe", "cat": "Accents", "icon": "😌", "name": "Soft Breathe",
     "colors": ["#ffb46b", "#000000", "#000000"], "fx": ["Breathe", "Fade"], "pal": "Default", "sx": 60, "ix": 128, "bri": 60},
    {"id": "sunset", "cat": "Accents", "icon": "🌅", "name": "Sunset Glow",
     "colors": ["#ff4000", "#ff9000", "#8000a0"], "fx": ["Colorwaves", "Palette"], "pal": "Sunset", "sx": 30, "ix": 128},
    {"id": "ocean", "cat": "Accents", "icon": "🌊", "name": "Ocean",
     "colors": ["#0040ff", "#00c0ff", "#00ffa0"], "fx": ["Pacifica", "Lake", "Colorwaves"], "pal": "Ocean", "sx": 100, "ix": 128},
    {"id": "aurora", "cat": "Accents", "icon": "🌌", "name": "Northern Lights",
     "colors": ["#00ff80", "#0080ff", "#8000ff"], "fx": ["Aurora", "Colorwaves"], "pal": "Colors Only", "sx": 50, "ix": 128},
    {"id": "rainbow", "cat": "Accents", "icon": "🌈", "name": "Rainbow",
     "colors": ["#ff0000", "#00ff00", "#0000ff"], "fx": ["Rainbow", "Colorloop"], "pal": "Default", "sx": 60, "ix": 128},
    {"id": "fireplace", "cat": "Accents", "icon": "🔥", "name": "Fireplace",
     "colors": ["#ff3000", "#ff9000", "#000000"], "fx": ["Fire 2012", "Fire Flicker", "Candle"], "pal": "Fire", "sx": 120, "ix": 160},
    # ---------------------------------------------------------------- Events
    {"id": "birthday", "cat": "Events", "icon": "🎂", "name": "Birthday",
     "colors": ["#ff3080", "#ffd000", "#00c0ff"], "fx": ["Colortwinkles", "Juggle", "Twinklefox"], "pal": "Party", "sx": 120, "ix": 180},
    {"id": "party", "cat": "Events", "icon": "🎉", "name": "Party",
     "colors": ["#ff00ff", "#00ffff", "#ffff00"], "fx": ["Juggle", "Pride 2015", "Rainbow"], "pal": "Party", "sx": 160, "ix": 160},
    {"id": "gameday-bg", "cat": "Events", "icon": "🏈", "name": "Game Day Black & Gold",
     "colors": ["#ffb000", "#000000", "#ffffff"], "fx": ["Running", "Theater", "Chase"], "pal": "Colors Only", "sx": 110, "ix": 128},
    {"id": "gameday-rw", "cat": "Events", "icon": "🏟️", "name": "Game Day Red & White",
     "colors": ["#ff0000", "#ffffff", "#000000"], "fx": ["Running", "Theater"], "pal": "Colors Only", "sx": 110, "ix": 128},
    {"id": "pink-blue", "cat": "Events", "icon": "🍼", "name": "Pink & Blue",
     "colors": ["#ff70b0", "#60a0ff", "#ffffff"], "fx": ["Dissolve", "Twinklefox", "Twinkle"], "pal": "Colors Only", "sx": 90, "ix": 128},
    {"id": "wedding", "cat": "Events", "icon": "💍", "name": "Wedding Sparkle",
     "colors": ["#fff4e0", "#ffd8a0", "#ffffff"], "fx": ["Twinklefox", "Sparkle", "Twinkle"], "pal": "Colors Only", "sx": 60, "ix": 200},
    {"id": "pride", "cat": "Events", "icon": "🏳️‍🌈", "name": "Pride",
     "colors": ["#ff0000", "#00ff00", "#0000ff"], "fx": ["Pride 2015", "Rainbow"], "pal": "Default", "sx": 100, "ix": 128},
    # ---------------------------------------------------------------- Seasons
    {"id": "autumn", "cat": "Seasons", "icon": "🍂", "name": "Autumn Leaves",
     "colors": ["#ff4000", "#ffa000", "#a01000"], "fx": ["Twinklefox", "Colorwaves"], "pal": "Autumn", "sx": 70, "ix": 170},
    {"id": "spring", "cat": "Seasons", "icon": "🌷", "name": "Spring Garden",
     "colors": ["#ff70c0", "#80ff60", "#fff060"], "fx": ["Colortwinkles", "Twinklefox"], "pal": "Colors Only", "sx": 70, "ix": 160},
    {"id": "summer", "cat": "Seasons", "icon": "☀️", "name": "Summer Night",
     "colors": ["#00c0ff", "#00ffa0", "#ffd000"], "fx": ["Pacifica", "Colorwaves"], "pal": "Colors Only", "sx": 80, "ix": 128},
    {"id": "winter-frost", "cat": "Seasons", "icon": "🧊", "name": "Winter Frost",
     "colors": ["#ffffff", "#a0d8ff", "#4080ff"], "fx": ["Sparkle", "Twinkle"], "pal": "Colors Only", "sx": 40, "ix": 200, "bri": 80},
]
CATEGORIES = ["Holidays", "Accents", "Events", "Seasons"]


def hex_rgb(h):
    h = h.lstrip("#")
    return [int(h[i:i + 2], 16) for i in (0, 2, 4)]


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def resolve(names, available, default=0):
    """Index of the first name the device has (by WLED's effect/palette list)."""
    lookup = {}
    for i, n in enumerate(available or []):
        lookup.setdefault(_norm(n), i)
    for n in names:
        i = lookup.get(_norm(n))
        if i is not None:
            return i, available[i]
    return default, (available[default] if available and len(available) > default else "")


def build_state(scene, effects, palettes, seg_ids, brightness=None, take_over=False):
    """WLED /json/state payload for a scene. Returns (payload, effect name used)."""
    fx_id, fx_name = resolve(scene.get("fx") or ["Solid"], effects, 0)
    pal_name = scene.get("pal") or "Default"
    pal_id, _ = resolve([pal_name, "* " + pal_name], palettes, 0)
    cols = [hex_rgb(c) for c in (scene.get("colors") or ["#ffffff"])[:3]]
    while len(cols) < 3:
        cols.append([0, 0, 0])
    seg = {"fx": fx_id, "sx": int(scene.get("sx", 128)), "ix": int(scene.get("ix", 128)), "pal": pal_id, "col": cols, "on": True}
    bri = brightness if brightness is not None else scene.get("bri")
    payload = {"on": True, "transition": 7,
               "seg": [dict(seg, id=i) for i in (seg_ids or [0])]}
    if bri:
        payload["bri"] = max(1, min(255, round(int(bri) * 2.55)))
    if take_over:
        payload["lor"] = 1          # ignore show data until it stops
    return payload, fx_name


class CustomScenes:
    def __init__(self, path):
        self.path = path
        self.items = []
        if os.path.exists(path):
            with open(path) as f:
                self.items = json.load(f)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.items, f, indent=2)
        os.replace(tmp, self.path)

    def upsert(self, s):
        scene = self.build(s)
        self.items = [x for x in self.items if x["id"] != scene["id"]] + [scene]
        self.save()
        return scene

    @staticmethod
    def build(s):
        """Validate a scene from the editor without saving it."""
        name = str(s.get("name", "")).strip()[:40]
        if not name:
            raise ValueError("Give the scene a name")
        colors = [c for c in (s.get("colors") or []) if re.fullmatch(r"#[0-9a-fA-F]{6}", str(c))][:3]
        if not colors:
            raise ValueError("Pick at least one color")
        fx = str(s.get("fx") or "Solid")[:40]
        scene = {"id": s.get("id") or f"my-{int(time.time() * 1000)}", "cat": "My scenes",
                 "icon": str(s.get("icon") or "⭐")[:4], "name": name, "colors": colors,
                 "fx": [fx, "Solid"], "pal": str(s.get("pal") or "Colors Only")[:40],
                 "sx": max(0, min(255, int(s.get("sx", 128)))), "ix": max(0, min(255, int(s.get("ix", 128))))}
        if s.get("bri"):
            scene["bri"] = max(1, min(100, int(s["bri"])))
        return scene

    def delete(self, sid):
        n = len(self.items)
        self.items = [x for x in self.items if x["id"] != sid]
        self.save()
        return len(self.items) < n

    def get(self, sid):
        return next((x for x in BUILTIN + self.items if x["id"] == sid), None)
