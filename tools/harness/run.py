"""Headless multi-client test harness for the Greenfields addon (WoW Forever 1.60.1 / TOC 16001).

Runs N simulated clients, each in its own real Lua 5.1 (lupa.lua51) runtime that loads the
WoW mock (tools/harness/wow_mock*.lua) and then the addon files in TOC order with
("Greenfields", ns). A virtual clock drives every client in 0.05 s ticks; an addon-message
bus and a chat router carry traffic between clients ("next tick" delivery).

    tools\\.venv\\Scripts\\python.exe tools\\harness\\run.py --scenario all --render OUT --json OUT\\report.json

Scenarios: boot, pages, raid, secrets, misc (comma-separated, or "all").
Exit code is non-zero when any Lua error was recorded (addon-captured or harness-caught)
or the harness itself failed. See README.md.
"""
import argparse
import base64
import calendar
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import zlib

import lupa.lua51 as lua51

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
ADDON_DIR = os.path.join(ROOT, "Greenfields")
ADDON = "Greenfields"
MOCK_FILES = ["wow_mock.lua", "wow_mock_data.lua", "wow_mock_widgets.lua", "wow_mock_anim.lua",
              "wow_mock_api.lua", "wow_mock_game.lua", "wow_mock_scene.lua"]
SYSTEM_PYTHON = r"C:\Python313\python.exe"
TICK = 0.05
REALM = "Arugal"
EPOCH0 = 1796814000          # Wed 9 Dec 2026 19:00 AWST (raids unlock day)
UPTIME0 = 1000.0
MAIN_FRAME = "GreenfieldsMainFrame"

VERBOSE = False


def log(*a):
    print(*a, flush=True)


def vlog(*a):
    if VERBOSE:
        print("   ", *a, flush=True)


def u8(s):
    """Lua string (latin-1 decoded by lupa) -> proper Python text."""
    if s is None:
        return None
    if isinstance(s, bytes):
        return s.decode("utf-8", "replace")
    return s.encode("latin-1", "replace").decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Python -> Lua literal
# ---------------------------------------------------------------------------
def _lua_str(s):
    if isinstance(s, str):
        s = s.encode("utf-8")
    out = ['"']
    for b in s:
        c = chr(b)
        if c == '"' or c == "\\":
            out.append("\\" + c)
        elif 32 <= b < 127:
            out.append(c)
        else:
            out.append("\\%d" % b)
    out.append('"')
    return "".join(out)


def to_lua(v):
    if v is None:
        return "nil"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "0"
        return repr(v)
    if isinstance(v, (str, bytes)):
        return _lua_str(v)
    if isinstance(v, (list, tuple)):
        return "{" + ",".join(to_lua(x) for x in v) + "}"
    if isinstance(v, dict):
        parts = []
        for k, x in v.items():
            if isinstance(k, int):
                parts.append("[%d]=%s" % (k, to_lua(x)))
            else:
                parts.append("[%s]=%s" % (_lua_str(str(k)), to_lua(x)))
        return "{" + ",".join(parts) + "}"
    raise TypeError("cannot convert %r to Lua" % (v,))


# ---------------------------------------------------------------------------
# Addon metadata
# ---------------------------------------------------------------------------
def read_toc():
    files, meta = [], {}
    with open(os.path.join(ADDON_DIR, ADDON + ".toc"), encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith("##"):
                m = re.match(r"##\s*([^:]+):\s*(.*)$", line)
                if m:
                    meta[m.group(1).strip()] = m.group(2).strip()
                continue
            if line.startswith("#"):
                continue
            files.append(line.replace("/", "\\"))
    return files, meta


_MEDIA = None


def addon_media():
    """every file under the addon folder as the client would address it (lower case, no extension)"""
    global _MEDIA
    if _MEDIA is None:
        out = []
        for dirpath, _, names in os.walk(ADDON_DIR):
            for n in names:
                rel = os.path.relpath(os.path.join(dirpath, n), ADDON_DIR)
                base = os.path.splitext(rel)[0].replace("/", "\\")
                out.append(("interface\\addons\\" + ADDON + "\\" + base).lower())
        _MEDIA = sorted(out)
    return _MEDIA


def load_font_metrics():
    p = os.path.join(HERE, "font_metrics.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as fh:
        data = json.load(fh)
    out = {}
    for key, m in data.items():
        adv = {}
        for k, v in m["adv"].items():
            adv[int(k) if k.isdigit() else k] = v
        out[key] = {"adv": adv}
    return out


def scan_buff_data():
    """Spell/item IDs used by Data/Buffs.lua (+ profession cooldown recipes), by running
    the data file in a scratch Lua with a stub namespace."""
    rt = lua51.LuaRuntime(unpack_returned_tuples=True, encoding="latin-1")
    src = open(os.path.join(ADDON_DIR, "Data", "Buffs.lua"), "rb").read()
    fn = rt.eval("function(src) local f, e = loadstring(src, '@Buffs.lua') if not f then error(e) end return f end")(src)
    ns = rt.eval("{ API = { SpellName = function() return nil end } }")
    fn(ADDON, ns)
    D = ns.BuffData
    spells, items = {}, {}

    def lua_list(t):
        return [t[i] for i in range(1, len(t) + 1)] if t is not None else []

    for i in range(1, len(D.categories) + 1):
        c = D.categories[i]
        for sid in lua_list(c.ids) + lua_list(c.probe):
            spells.setdefault(int(sid), u8(c.long))
    for i in range(1, len(D.camp) + 1):
        o = D.camp[i]
        name = u8(o.name)
        for sid in lua_list(o.recipes):
            spells.setdefault(int(sid), name)
        if o.aura:
            spells.setdefault(int(o.aura), name + " (Camp)")
        if o.useSpell:
            spells.setdefault(int(o.useSpell), name)
        for j, iid in enumerate(lua_list(o["items"])):
            items.setdefault(int(iid), "%s%s" % (name, "" if j == 0 else " (Tier %d)" % (j + 1)))
    for i in range(1, len(D.campfires) + 1):
        f = D.campfires[i]
        spells.setdefault(int(f.recipe), u8(f.name))
        items.setdefault(int(f.item), u8(f.name) + " Kit")
        for sid in lua_list(f.useSpells):
            spells.setdefault(int(sid), u8(f.name))
    for k, name in (("CAMP_BENEFITS", "Camp Benefits"), ("WELCOMING_CAMPFIRE", "Welcoming Campfire"),
                    ("CAMPFIRE_NEARBY", "Campfire Nearby")):
        if D[k]:
            spells.setdefault(int(D[k]), name)
    for sid in lua_list(D.CAMP_PLACE_SPELLS):
        spells.setdefault(int(sid), "Camp placement")
    prof_src = open(os.path.join(ADDON_DIR, "Modules", "Professions.lua"), encoding="utf-8", errors="replace").read()
    for m in re.finditer(r"\{\s*id\s*=\s*(\d+),\s*cd\s*=\s*\d+[^}]*\}\s*,?\s*--\s*([^\n]+)", prof_src):
        spells.setdefault(int(m.group(1)), m.group(2).strip())
    for m in re.finditer(r"\{\s*id\s*=\s*(\d+),\s*cd\s*=", prof_src):
        spells.setdefault(int(m.group(1)), "Profession cooldown %s" % m.group(1))
    return spells, items


# ---------------------------------------------------------------------------
# The simulated world: characters, guild, clients
# ---------------------------------------------------------------------------
def guid_for(name):
    return "Player-1-" + hashlib.md5(name.encode()).hexdigest()[:8].upper()


PROF = {  # skillLine -> (name, icon fileID)
    164: ("Blacksmithing", 136241), 165: ("Leatherworking", 133611), 171: ("Alchemy", 136240),
    182: ("Herbalism", 136246), 186: ("Mining", 136248), 197: ("Tailoring", 136249), 202: ("Engineering", 136243),
    333: ("Enchanting", 136244), 393: ("Skinning", 134366), 129: ("First Aid", 135966), 185: ("Cooking", 133971),
    356: ("Fishing", 136245),
}


def prof(line, rank, mx=300):
    return {"skillLine": line, "name": PROF[line][0], "rank": rank, "max": mx, "icon": PROF[line][1]}


BASE_CLIENTS = [
    dict(name="Spencer", cls="WARRIOR", race="Human", level=60, rank=0, money=12345678, zone="Stormwind City",
         profs={"prof1": prof(164, 300), "prof2": prof(186, 300), "firstAid": prof(129, 225), "fishing": prof(356, 75),
                "cooking": prof(185, 150)},
         known=[6673, 25289, 78, 2457, 2018, 2657, 3304, 16153, 2660, 1230171, 2575, 2580, 2656, 3273, 3275, 18630,
                1230117, 2550, 8604, 2538, 2540, 1229737, 7620],
         bags=[(6948, 1), (279981, 2), (12404, 10), (12359, 20), (13446, 5), (4471, 1), (4470, 10)],
         pvp=(412, 3, 7)),
    dict(name="Bazza", cls="PRIEST", race="Dwarf", level=60, rank=1, money=5678901, zone="Ironforge",
         profs={"prof1": prof(197, 300), "prof2": prof(333, 280), "firstAid": prof(129, 300), "cooking": prof(185, 300)},
         known=[1243, 10938, 21562, 21564, 14752, 27841, 27681, 976, 10958, 27683, 2050, 588, 2006, 3908, 3914, 2387,
                18560, 1229504, 7411, 7418, 14293, 1230643, 3273, 3275, 18630, 1230117, 2550, 1229737, 1283400, 1291341],
         bags=[(6948, 1), (14047, 20), (14047, 20), (14342, 2), (279961, 1), (14530, 10), (21023, 5), (4470, 5)],
         pvp=(37, 0, 2)),
    dict(name="Shazza", cls="MAGE", race="Gnome", level=60, rank=3, money=890123, zone="Stormwind City",
         profs={"prof1": prof(171, 300), "prof2": prof(182, 300), "fishing": prof(356, 150), "cooking": prof(185, 75)},
         known=[1459, 10157, 23028, 133, 118, 168, 2259, 2330, 2331, 17187, 11479, 1230564, 2366, 2383, 1229705,
                7620, 1229745, 2550, 1229737],
         bags=[(6948, 1), (12360, 1), (13444, 5), (13512, 1), (17056, 20), (20748, 2)],
         pvp=(5, 0, 0)),
]
EXTRA_CLIENTS = [
    dict(name="Kev", cls="PALADIN", race="Human", level=60, rank=2, money=2000000, zone="Ironforge",
         profs={"prof1": prof(165, 300), "prof2": prof(393, 300)}, known=[20217, 25898, 19740, 19742, 465, 1038, 1229432, 1229517],
         bags=[(6948, 1)], pvp=(0, 0, 0)),
    dict(name="Trish", cls="DRUID", race="NightElf", level=60, rank=3, money=300000, zone="Darnassus",
         profs={"prof1": prof(182, 250), "prof2": prof(171, 220)}, known=[1126, 9885, 21849, 24858, 24907, 17007],
         bags=[(6948, 1)], pvp=(0, 0, 0)),
    dict(name="Mick", cls="HUNTER", race="Dwarf", level=60, rank=3, money=100000, zone="Ironforge",
         profs={"prof1": prof(202, 300), "prof2": prof(186, 280)}, known=[19506, 20043], bags=[(6948, 1)], pvp=(0, 0, 0)),
    dict(name="Wayne", cls="SHAMAN", race="Dwarf", level=60, rank=3, money=100000, zone="Ironforge",
         profs={"prof1": prof(393, 300), "prof2": prof(165, 300)}, known=[8075, 8835, 8512, 5675], bags=[(6948, 1)], pvp=(0, 0, 0)),
    dict(name="Gaz", cls="WARLOCK", race="Gnome", level=60, rank=3, money=100000, zone="Stormwind City",
         profs={"prof1": prof(197, 300), "prof2": prof(333, 300)}, known=[688, 6307], bags=[(6948, 1)], pvp=(0, 0, 0)),
    dict(name="Deb", cls="ROGUE", race="Human", level=60, rank=3, money=100000, zone="Stormwind City",
         profs={"prof1": prof(186, 300), "prof2": prof(164, 300)}, known=[], bags=[(6948, 1)], pvp=(0, 0, 0)),
]

# name, class, race, level, rankIndex, zone, public note, officer note, online
FAKE_MEMBERS = [
    ("Davo", "WARRIOR", "Dwarf", 60, 2, "Ironforge", "Main tank. Brings the snags.", "", True),
    ("Kylie", "PALADIN", "Human", 60, 2, "Ironforge", "Holy pally", "", True),
    ("Macca", "HUNTER", "NightElf", 60, 3, "Tanaris", "", "", True),
    ("Robbo", "ROGUE", "Human", 58, 3, "Stranglethorn Vale", "", "", False),
    ("Sheila", "DRUID", "NightElf", 60, 3, "Moonglade", "resto", "", True),
    ("Gazza", "SHAMAN", "Dwarf", 60, 3, "Ironforge", "", "", True),
    ("Tazza", "WARLOCK", "Gnome", 60, 3, "Stormwind City", "", "", True),
    ("Wazza", "WARRIOR", "Human", 45, 4, "Arathi Highlands", "alt of Davo", "", False),
    ("Dazza", "PRIEST", "Human", 60, 3, "Winterspring", "", "reliable, ask before benching", False),
    ("Kezza", "MAGE", "Gnome", 60, 3, "Stormwind City", "Shazza's alt", "", False),
    ("Jacko", "HUNTER", "Dwarf", 52, 4, "Feralas", "", "", True),
    ("Smithy", "ROGUE", "Gnome", 60, 3, "Ironforge", "", "", False),
    ("Bluey", "SHAMAN", "Dwarf", 38, 4, "Wetlands", "alt: Gazza", "", False),
    ("Bingo", "DRUID", "NightElf", 60, 3, "Felwood", "", "", True),
    ("Chook", "WARLOCK", "Human", 60, 3, "Burning Steppes", "", "", False),
    ("Stevo", "PALADIN", "Dwarf", 60, 2, "Ironforge", "", "raid lead backup", True),
    ("Muzza", "PRIEST", "Dwarf", 27, 4, "Duskwood", "alt of Bazza", "", False),
    ("Noddy", "WARRIOR", "Gnome", 10, 4, "Dun Morogh", "", "", True),
    ("Jono", "MAGE", "Human", 60, 3, "Stormwind City", "", "", True),
    ("Tommo", "HUNTER", "NightElf", 60, 3, "Moonglade", "", "", False),
    ("Fitzy", "ROGUE", "Human", 60, 4, "Booty Bay", "", "", False),
    ("Spenny", "DRUID", "NightElf", 33, 4, "Ashenvale", "alt of Spencer", "", False),
]
PUG = dict(name="Randy", cls="ROGUE", race="Human", level=60, realm="Yojamba")   # no surname: Sim.add_pug makes pugs with one
GUILD_SURNAME = "Greenfield"
RAID_FAKES = ["Davo", "Kylie", "Macca", "Sheila", "Gazza", "Tazza", "Randy"]
GUILD_RANKS = ["Guild Master", "Officer", "Veteran", "Member", "Initiate"]
HYJAL = {"name": "Hyjal Summit", "type": "raid", "difficultyID": 1, "difficultyName": "Normal", "maxPlayers": 20,
         "instanceID": 2400, "groupSize": 20}
LOOT_ITEMS = [281001, 281002, 281003]

BAZZA_TAILORING = {
    "skillLine": 197, "child": 2942, "name": "Tailoring", "rank": 300, "max": 300,
    "recipes": [
        {"recipeID": 3914, "name": "Brown Linen Pants", "learned": True, "item": 4343, "difficulty": 3, "skillUps": 0},
        {"recipeID": 2387, "name": "Linen Cloak", "learned": True, "item": 2570, "difficulty": 3, "skillUps": 0},
        {"recipeID": 18560, "name": "Mooncloth", "learned": True, "item": 14342, "difficulty": 0, "skillUps": 1},
        {"recipeID": 1229504, "name": "Faction Banner", "learned": True, "item": 279972, "difficulty": 2, "skillUps": 1},
        {"recipeID": 1263032, "name": "Spinning Wheel", "learned": False, "item": 279943, "difficulty": 1, "skillUps": 1},
        {"recipeID": 18451, "name": "Felcloth Robe", "learned": True, "item": 14106, "difficulty": 1, "skillUps": 1},
        {"recipeID": 18453, "name": "Felcloth Shoulders", "learned": False, "item": 14112, "difficulty": 1, "skillUps": 1},
    ],
}


def build_world(n_clients):
    defs = (BASE_CLIENTS + EXTRA_CLIENTS)[:n_clients]
    while len(defs) < n_clients:
        i = len(defs) + 1
        defs.append(dict(name="Client%d" % i, cls="WARRIOR", race="Human", level=60, rank=3, money=1000, zone="Stormwind City",
                         profs={}, known=[], bags=[(6948, 1)], pvp=(0, 0, 0)))
    world = []
    # guildies go by "Name Greenfield", the way GetGuildRosterInfo spells them (UnitFullName agrees)
    for d in defs:
        world.append({"name": d["name"], "surname": GUILD_SURNAME, "realm": REALM, "class": d["cls"], "race": d["race"],
                      "faction": "Alliance", "level": d["level"], "guid": guid_for(d["name"]), "sex": 2, "client": True})
    for (name, cls, race, level, *_rest) in FAKE_MEMBERS:
        world.append({"name": name, "surname": GUILD_SURNAME, "realm": REALM, "class": cls, "race": race,
                      "faction": "Alliance", "level": level, "guid": guid_for(name), "sex": 2, "client": False})
    world.append({"name": PUG["name"], "realm": PUG["realm"], "class": PUG["cls"], "race": PUG["race"],
                  "faction": "Alliance", "level": PUG["level"], "guid": guid_for(PUG["name"] + "-" + PUG["realm"]),
                  "sex": 2, "client": False})
    members = []
    for d in defs:
        members.append({"name": d["name"], "rankIndex": d["rank"], "note": "", "officerNote": "", "online": False,
                        "mobile": False, "zone": d["zone"], "ap": 0})
    for (name, cls, race, level, rank, zone, note, onote, online) in FAKE_MEMBERS:
        members.append({"name": name, "rankIndex": rank, "note": note, "officerNote": onote, "online": online,
                        "mobile": False, "zone": zone, "ap": 0})
    members.sort(key=lambda m: m["name"])
    return defs, world, members


# ---------------------------------------------------------------------------
# Wire decoding (comm stats per op)
# ---------------------------------------------------------------------------
OP_RE = re.compile(r"^\^\{\^N1;\^S(\d+):")


def wire_op(full):
    """Greenfields wire: enc char ('r' serialized | 'z' base64(deflate)) + Serialize({op, payload, proto})."""
    if not full:
        return "?"
    enc, data = full[0], full[1:]
    if enc == "z":
        try:
            raw = base64.b64decode(data + "=" * (-len(data) % 4))
            try:
                data = zlib.decompress(raw, -15).decode("latin-1")
            except Exception:
                data = raw.decode("latin-1")   # the mock's CompressString is the identity
        except Exception:
            return "?z"
    m = OP_RE.match(data)
    if not m:
        return "?"
    n = int(m.group(1))
    return data[m.end():m.end() + n]


# ---------------------------------------------------------------------------
# One client
# ---------------------------------------------------------------------------
class Client:
    def __init__(self, sim, d, world, members, toc_files, toc_meta, metrics, spells, items, seed):
        self.sim = sim
        self.name = d["name"]
        self.d = d
        self.online = False
        self.pending = []           # deliveries for the next tick: (kind, args)
        self.reasm = {}             # (sender, channel) -> parts   (comm stats)
        rt = lua51.LuaRuntime(unpack_returned_tuples=True, encoding="latin-1")
        self.rt = rt
        loader = rt.eval("function(src, name) local f, e = loadstring(src, name) if not f then error(e, 0) end return f end")
        guild_members = []
        for m in members:
            mm = dict(m)
            if mm["name"] == self.name:
                mm["online"] = True
            guild_members.append(mm)
        cfg = {
            "name": self.name, "realm": REALM, "seed": seed, "epoch": EPOCH0, "uptime": UPTIME0,
            "world": world, "guild": {"name": "Greenfields", "ranks": GUILD_RANKS, "members": guild_members},
            "money": d["money"], "zone": d["zone"],
            "professions": d.get("profs", {}), "known": d.get("known", []),
            "bags": {0: [[i, c] for (i, c) in d.get("bags", [])]},
            "pvp": {"hk": d["pvp"][0], "dk": d["pvp"][1], "rank": d["pvp"][2]},
            "addonName": ADDON, "toc": toc_meta, "fontMetrics": metrics, "addonMedia": addon_media(),
            "continent": "Eastern Kingdoms", "continentID": 0,
        }
        cfg_tbl = rt.execute("return " + to_lua(cfg))
        self.MOCK = rt.eval("{}")
        for f in MOCK_FILES:
            src = open(os.path.join(HERE, f), "rb").read()
            loader(src, "@mock/" + f)(self.MOCK, cfg_tbl)
        M = self.MOCK
        for sid, name in sorted(spells.items()):
            M.AddSpell(sid, name)
        for iid, name in sorted(items.items()):
            if not M["items"][iid]:
                M.AddItem(iid, name, 1, 30, 20, "Miscellaneous", "Other", 1, "", 134400 + iid % 900, 100, 15, 4, 0, None)
        M.AddItem(2570, "Linen Cloak", 1, 10, 5, "Armor", "Cloth", 1, "INVTYPE_CLOAK", 133762, 30, 4, 1, 2, None)
        M.AddItem(14106, "Felcloth Robe", 3, 61, 56, "Armor", "Cloth", 1, "INVTYPE_ROBE", 132683, 9000, 4, 1, 2, None)
        M.AddItem(14112, "Felcloth Shoulders", 3, 62, 57, "Armor", "Cloth", 1, "INVTYPE_SHOULDER", 135056, 8000, 4, 1, 2, None)
        M.AddSpell(18451, "Felcloth Robe")
        M.AddSpell(18453, "Felcloth Shoulders")
        M.Setup()
        self.G = rt.globals()
        self.Game = M.Game
        self.json_of = rt.eval("function(M, v) return M.JSON(v) end")
        # addon
        self.ns = rt.eval("{}")
        self.load_ok = True
        for rel in toc_files:
            path = os.path.join(ADDON_DIR, rel)
            if not os.path.exists(path):
                self.harness_error("TOC lists a missing file: %s" % rel)
                continue
            src = open(path, "rb").read()
            if src.startswith(b"\xef\xbb\xbf"):
                src = src[3:]
            chunk = "@" + ADDON + "/" + rel.replace("\\", "/")
            ok = M.LoadAddonFile(src, chunk, ADDON, self.ns)
            if not ok:
                self.load_ok = False
        self.harness_errors = []

    # --- helpers -------------------------------------------------------------
    def harness_error(self, msg):
        if not hasattr(self, "harness_errors"):
            self.harness_errors = []
        self.harness_errors.append(msg)
        log("  !! [%s] harness: %s" % (self.name, msg))

    def lua(self, code, *args):
        """Runs a Lua snippet (as harness code) with ... = args; errors recorded, never raised."""
        fn = self.rt.eval("function(M, code, ...) local f, e = loadstring(code, '=harness') if not f then error(e) end "
                          "return M.HarnessCall('harness snippet', f, ...) end")
        return fn(self.MOCK, code, *args)

    def lua_hw(self, code, *args):
        """Like lua() but as a hardware event (the user clicked the button that does this)."""
        fn = self.rt.eval("function(M, code, ...) local f, e = loadstring(code, '=harness') if not f then error(e) end "
                          "return M.HardwareCall('harness snippet', f, ...) end")
        return fn(self.MOCK, code, *args)

    def fire(self, event, *args):
        try:
            return self.MOCK.FireEvent(event, *args)
        except lua51.LuaError as e:
            self.harness_error("FireEvent(%s): %s" % (event, u8(str(e))))
            return 0

    def call(self, label, fn, *args):
        return self.MOCK.HarnessCall(label, fn, *args)

    def jsonv(self, v):
        return json.loads(u8(self.json_of(self.MOCK, v)))

    def eval_json(self, expr):
        s = self.rt.eval("function(M) local ok, v = pcall(function() return %s end) if not ok then return M.JSON({__error = tostring(v)}) end return M.JSON(v) end" % expr)(self.MOCK)
        return json.loads(u8(s))

    def set_scenario(self, label):
        self.MOCK.scenario = label

    def unit_menu(self, token, which=None, secret=False):
        """Right-clicks the unit frame for `token` (Game.OpenUnitMenu): every Menu.ModifyMenu callback for
        the menu's tag runs (MENU_UNIT_PARTY for partyN, MENU_UNIT_RAID_PLAYER for raidN, ...; `which`
        picks another), with contextData = {which, unit, name, surname}; secret=True makes name and surname
        secret. Returns what the addon added: [{"kind": "divider"|"title"|"button", "text", "enabled",
        "where", "entries"}] (entries: a submenu). click_menu clicks one of the buttons."""
        opts = {"secret": bool(secret)}
        if which:
            opts["which"] = which
        menu = self.Game.OpenUnitMenu(token, self.rt.execute("return " + to_lua(opts)))
        return self.jsonv(menu.entries)

    def click_menu(self, text):
        """Clicks the button labelled `text` (exact, else the first containing it) on the menu unit_menu
        opened last, as a hardware event. Returns (True, None) or (False, "missing"|"disabled"|"no menu")."""
        r = self.Game.ClickMenu(text)
        if isinstance(r, tuple):
            return bool(r[0]), (u8(r[1]) if len(r) > 1 else None)
        return bool(r), None

    @property
    def GF(self):
        return self.G.Greenfields

    @property
    def UI(self):
        gf = self.GF
        return gf.UI if gf is not None else None


# ---------------------------------------------------------------------------
# The simulation: clock, bus, chat router, group server
# ---------------------------------------------------------------------------
class Sim:
    made = []   # every Sim this run built, for the run-wide guards

    def __init__(self, n_clients, label):
        self.label = label
        self.epoch = float(EPOCH0)
        self.uptime = UPTIME0
        toc_files, toc_meta = read_toc()
        self.toc_files = toc_files
        metrics = load_font_metrics()
        spells, items = scan_buff_data()
        defs, world, members = build_world(n_clients)
        self.world = {w["name"]: w for w in world}
        self.defs = {d["name"]: d for d in defs}
        self.clients = []
        t0 = time.time()
        for i, d in enumerate(defs):
            seed = (zlib.crc32(d["name"].encode()) & 0x7fffffff) or 1
            self.clients.append(Client(self, d, world, members, toc_files, toc_meta, metrics, spells, items, seed))
        self.by_name = {c.name: c for c in self.clients}
        vlog("built %d clients in %.1fs" % (len(self.clients), time.time() - t0))
        self.group = None          # {"kind", "members": [ {...} ]}
        self.scheduled = []        # (due uptime, seq, fn)
        self.seq = 0
        self.comm = {}             # op -> {"count", "bytes", "chunks"}
        self.comm_by_client = {}   # client -> op -> {...}
        self.chat_routed = []
        self.invites = []
        self.whispered = {}        # op -> addon whispers that actually arrived
        self.bounced = []          # whispers the "server" refused: {from, target, op, bare}
        self.bare_on_purpose = False   # a test sending a bare name itself: the run-wide guard leaves it alone
        self.pugs = {}             # pugs by full name (add_pug)
        self.ticks = 0
        Sim.made.append(self)

    # --- time ----------------------------------------------------------------
    def schedule(self, delay, fn):
        self.seq += 1
        self.scheduled.append((self.uptime + delay, self.seq, fn))
        self.scheduled.sort()

    def tick(self):
        self.ticks += 1
        self.uptime = round(self.uptime + TICK, 4)
        self.epoch = self.epoch + TICK
        while self.scheduled and self.scheduled[0][0] <= self.uptime + 1e-9:
            _, _, fn = self.scheduled.pop(0)
            fn()
        self.route()
        for c in self.clients:
            if not c.online:
                continue
            pend, c.pending = c.pending, []
            for kind, args in pend:
                try:
                    if kind == "addon":
                        c.Game.DeliverAddon(*args)
                    elif kind == "chat":
                        c.Game.DeliverChat(*args)
                    elif kind == "call":
                        args[0]()
                except lua51.LuaError as e:
                    c.harness_error("delivery %s: %s" % (kind, u8(str(e))))
            try:
                c.MOCK.Tick(int(self.epoch), self.uptime, TICK)
            except lua51.LuaError as e:
                c.harness_error("Tick: %s" % u8(str(e)))

    def advance(self, sec):
        n = int(round(sec / TICK))
        for _ in range(n):
            self.tick()
        self.route()

    def online_clients(self):
        return [c for c in self.clients if c.online]

    # --- routing --------------------------------------------------------------
    def group_names(self):
        return [m["name"] for m in self.group["members"]] if self.group else []

    def route(self):
        for c in self.online_clients():
            out = c.Game.TakeOutbox()
            for i in range(1, len(out) + 1):
                m = out[i]
                self.route_addon(c, u8(m.prefix), m.text, u8(m.chatType), u8(m.target) if m.target else None, bool(m.logged))
            reqs = c.Game.TakeRequests()
            for i in range(1, len(reqs) + 1):
                self.handle_request(c, reqs[i])

    def reach(self, target):
        """Who a whisper to `target` gets to, the way the real client works it out: Forever wants the
        full "Name Surname" the guild roster shows. A pug (add_pug) is only found by their exact full
        name; a guildie by the first word, and a "Name Surname" with someone else's surname bounces.
        Returns (client or None, bounced, bare). No client and no bounce: someone online without the addon."""
        t = target or ""
        bare = " " not in t and "-" not in t       # "Randy-Yojamba" is what the raid list hands over
        first = re.split(r"[ -]", t)[0]
        if bare:
            return None, True, True
        if t in self.pugs:
            return None, not self.pugs[t].get("online", True), False
        if self.wrong_surname(t):
            return None, True, False
        c = self.by_name.get(first)
        if c:
            return (c, False, False) if c.online else (None, True, False)
        return None, first not in self.world, False

    def wrong_surname(self, target):
        """True when `target` is "First Surname" and nobody goes by it: the first name's world record has
        another surname (a guildie's is Greenfield), or the first name only belongs to pugs."""
        m = re.match(r"^([^ -]+) (.+)$", target or "")
        if not m or target in self.pugs:
            return False
        first, surname = m.groups()
        w = self.world.get(first)
        if w is not None and w.get("surname"):
            return w["surname"] != surname
        return any(p["name"] == first for p in self.pugs.values())

    def add_pug(self, first, surname, cls, race, level, guild=None, guid=None, online=True):
        """A pug: someone outside the guild, with a surname, whom the clients only know once they meet.
        Registered in sim.world and sim.pugs under the full name, and in every client's MOCK.world
        (W.byFull, never W.byName, so they can share a guildie's first name). guid defaults to
        guid_for(full name), distinct from everyone's. Whispers and invites reach them only on the exact
        full name (online=False: they bounce). set_group takes the full name; GetGuildInfo answers
        `guild`. Returns their record."""
        full = "%s %s" % (first, surname)
        if full in self.world:
            raise ValueError("add_pug: %s is already in the world" % full)
        g = guid or guid_for(full)
        if guid is None and any(w.get("guid") == g for w in self.world.values()):
            raise ValueError("add_pug: guid clash for %s" % full)
        rec = {"name": first, "surname": surname, "realm": REALM, "class": cls, "race": race, "faction": "Alliance",
               "level": level, "guid": g, "sex": 2, "client": False}
        if guild:
            rec["guildName"] = guild
        for c in self.clients:
            c.Game.AddPlayer(c.rt.execute("return " + to_lua(rec)))
        rec = dict(rec, online=online, full=full)
        self.world[full] = rec
        self.pugs[full] = rec
        return rec

    def pug_whisper(self, c, full, text, sender=None, guid=True):
        """Pug `full` whispers client c (CHAT_MSG_WHISPER next tick). sender: the raw sender string the
        event carries, untouched (default the full name; try "Randy", "Randy-Arugal"). guid: True = theirs
        as arg 12, a string = that one, None/False = none."""
        p = self.pugs[full]
        g = p["guid"] if guid is True else (guid or None)
        opts = {"rawSender": True}
        if g:
            opts["guid"] = g
        raw = sender if sender is not None else full
        self.chat_to([c], "CHAT_MSG_WHISPER", text.encode("utf-8"), raw.encode("utf-8"), opts)

    def bounce(self, c, target, op):
        self.bounced.append({"from": c.name, "target": target, "op": op, "bare": " " not in (target or "") and "-" not in (target or ""),
                             "onPurpose": self.bare_on_purpose})
        self.chat_to([c], "CHAT_MSG_SYSTEM", u8(c.G.ERR_CHAT_PLAYER_NOT_FOUND_S) % target, "")

    def comm_note(self, sender, channel, text):
        # reassemble to count logical messages per op; returns the op once a message is whole
        stats = self.comm_by_client.setdefault(sender.name, {})
        h, body = text[:1], text[1:]
        key = (channel,)
        full = None
        if h == "1":
            full = body
        elif h == "2":
            sender.reasm[key] = [body]
        elif h == "3":
            sender.reasm.setdefault(key, []).append(body)
        elif h == "4":
            parts = sender.reasm.pop(key, [])
            parts.append(body)
            full = "".join(parts)
        op = None
        nparts = 0
        if full is not None:
            op = wire_op(full)
            nparts = 1 if h == "1" else len(full) // 250 + 1
        for table in (self.comm, stats):
            if op is not None:
                e = table.setdefault(op, {"count": 0, "bytes": 0, "parts": 0})
                e["count"] += 1
                e["parts"] += nparts
            e2 = table.setdefault("_all", {"count": 0, "bytes": 0, "parts": 0})
            e2["parts"] += 1
            e2["bytes"] += len(text)
            if op is not None:
                e2["count"] += 1
        if op is not None:
            size = len(full) + (len(text) - len(body))
            for table in (self.comm, stats):
                table[op]["bytes"] += size
        return op

    def route_addon(self, sender, prefix, text, chat_type, target, logged):
        op = self.comm_note(sender, chat_type, text)
        sender_full = sender.name + "-" + REALM
        recips = []
        if chat_type in ("GUILD", "OFFICER"):
            for c in self.online_clients():
                if chat_type == "OFFICER" and self.defs[c.name]["rank"] > 1:
                    continue
                recips.append(c)
        elif chat_type in ("RAID", "PARTY", "INSTANCE_CHAT"):
            names = self.group_names()
            for c in self.online_clients():
                if c.name in names:
                    recips.append(c)
        elif chat_type == "WHISPER":
            c, bounced, _ = self.reach(target)
            if c:
                recips.append(c)
                if op:
                    self.whispered[op] = self.whispered.get(op, 0) + 1
            elif bounced:
                self.bounce(sender, target, op or "part")
        for c in recips:
            c.pending.append(("addon", (prefix, text, chat_type, sender_full, target or "", logged)))

    def chat_to(self, clients, event, text, sender, opts=None):
        for c in clients:
            if opts:
                c.pending.append(("call", (lambda c=c: c.Game.DeliverChat(event, text, sender, c.rt.execute("return " + to_lua(opts))),)))
            else:
                c.pending.append(("chat", (event, text, sender)))

    def group_clients(self):
        names = self.group_names()
        return [c for c in self.online_clients() if c.name in names]

    def handle_request(self, c, r):
        kind = u8(r.kind)
        if kind == "chat":
            ct, text, target = u8(r.chatType), r.text, u8(r.target) if r.target else None
            self.chat_routed.append({"from": c.name, "chatType": ct, "text": u8(text), "target": target})
            leader = self.group_leader()
            if ct in ("GUILD", "OFFICER"):
                self.chat_to(self.online_clients(), "CHAT_MSG_" + ct, text, c.name)
            elif ct in ("RAID", "RAID_WARNING", "PARTY", "INSTANCE_CHAT"):
                ev = "CHAT_MSG_" + ct
                if ct in ("RAID", "PARTY", "INSTANCE_CHAT") and leader == c.name:
                    ev += "_LEADER"
                self.chat_to(self.group_clients(), ev, text, c.name)
            elif ct == "WHISPER":
                tc, bounced, _ = self.reach(target)
                if bounced:
                    self.bounce(c, target, "chat")
                else:
                    if tc:
                        self.chat_to([tc], "CHAT_MSG_WHISPER", text, c.name)
                    self.chat_to([c], "CHAT_MSG_WHISPER_INFORM", text, target)
            elif ct in ("SAY", "YELL", "EMOTE"):
                self.chat_to([c], "CHAT_MSG_" + ct, text, c.name)
        elif kind == "roll":
            fmt = u8(c.G.RANDOM_ROLL_RESULT) or "%s rolls %d (%d-%d)"
            text = fmt % (u8(r.name), int(r.roll), int(r.lo), int(r.hi))
            targets = self.group_clients() if self.group and c.name in self.group_names() else [c]
            self.chat_to(targets, "CHAT_MSG_SYSTEM", text, "")
        elif kind == "lootline":
            link = u8(c.MOCK.ItemLink(int(r.item)))
            text = "%s receives loot: %s." % (c.name, link)
            self.chat_to([x for x in self.group_clients() if x is not c], "CHAT_MSG_LOOT", text, c.name)
        elif kind == "invite":
            target = u8(r.target) or ""
            inv = {"from": c.name, "target": target, "onPurpose": self.bare_on_purpose}
            self.invites.append(inv)
            # a pug only on their exact full name, and a wrong surname finds nobody; for guildies
            # nobody's proven whether invites need the full name, so the sim takes either
            if target in self.pugs or self.wrong_surname(target):
                if target in self.pugs and self.pugs[target].get("online", True):
                    inv["pug"] = True
                else:
                    inv["bounced"] = True
                    self.chat_to([c], "CHAT_MSG_SYSTEM", u8(c.G.ERR_BAD_PLAYER_NAME_S) % target, "")
                return
            t = self.by_name.get(re.split(r"[ -]", target)[0])
            if t and t.online:
                t.pending.append(("call", (lambda t=t, n=c.name: t.fire("PARTY_INVITE_REQUEST", n, False, False, False, False, False, None, False, None),)))
        elif kind == "convert":
            if self.group and self.group["kind"] == "party" and self.group_leader() == c.name:
                self.group["kind"] = "raid"
                self.push_group()
                self.chat_to(self.group_clients(), "CHAT_MSG_SYSTEM", "Party converted to Raid", "")
        elif kind in ("subgroup", "swap"):
            g = self.group
            if g and g["kind"] == "raid":
                if kind == "subgroup":
                    i, sg = int(r.index), int(r.subgroup)
                    if 1 <= i <= len(g["members"]):
                        if sum(1 for m in g["members"] if m["subgroup"] == sg) < 5:
                            g["members"][i - 1]["subgroup"] = sg
                else:
                    a, b = int(r.a), int(r.b)
                    if 1 <= a <= len(g["members"]) and 1 <= b <= len(g["members"]):
                        ma, mb = g["members"][a - 1], g["members"][b - 1]
                        ma["subgroup"], mb["subgroup"] = mb["subgroup"], ma["subgroup"]
                self.schedule(0.2, self.push_group)
        elif kind == "readycheck":
            for x in self.group_clients():
                x.pending.append(("call", (lambda x=x, n=c.name: x.Game.ReadyCheck(n, 35),)))
        elif kind == "opentradeskill":
            line = int(r.line)
            spec = BAZZA_TAILORING if (c.name == "Bazza" and line == 197) else self.tradeskill_spec(c, line)
            c.pending.append(("call", (lambda c=c, s=spec: c.Game.OpenTradeSkill(c.rt.execute("return " + to_lua(s))),)))
        # emote / typed / rollonloot / readyconfirm / lead / assist / leave: logged only
        else:
            vlog("[%s] request %s" % (c.name, kind))

    def tradeskill_spec(self, c, line):
        d = self.defs[c.name]
        p = None
        for slot, pr in d.get("profs", {}).items():
            if pr["skillLine"] == line:
                p = pr
        recipes = [{"recipeID": sid, "name": "", "learned": True, "difficulty": 2, "skillUps": 1} for sid in d.get("known", [])[:6]]
        return {"skillLine": line, "name": (p or {}).get("name", "?"), "rank": (p or {}).get("rank", 1),
                "max": (p or {}).get("max", 300), "recipes": recipes}

    # --- group server ----------------------------------------------------------
    def group_leader(self):
        if not self.group:
            return None
        for m in self.group["members"]:
            if m.get("rank") == 2:
                return m["name"]
        return None

    def push_group(self):
        for c in self.online_clients():
            spec = None
            if self.group:
                spec = c.rt.execute("return " + to_lua(self.group))
            try:
                c.Game.SetGroup(spec)
            except lua51.LuaError as e:
                c.harness_error("SetGroup: %s" % u8(str(e)))

    def set_group(self, kind, names, leader, assists=(), subgroups=None):
        """names: first names for clients and guildies, full "First Surname" for pugs (add_pug); the
        leader and assists are named the same way. A member's name is how set_member finds them."""
        members = []
        for i, n in enumerate(names):
            w = self.world[n]
            sg = subgroups[i] if subgroups else (i // 5) + 1
            role = {"WARRIOR": "TANK", "PRIEST": "HEALER", "PALADIN": "HEALER", "DRUID": "HEALER", "SHAMAN": "HEALER"}.get(w["class"], "DAMAGER")
            if n == "Spencer":
                role = "TANK"
            m = {"name": n, "realm": w["realm"], "subgroup": sg,
                 "rank": 2 if n == leader else (1 if n in assists else 0),
                 "combatRole": role, "role": "MAINTANK" if n == leader and w["class"] == "WARRIOR" else None,
                 "isML": False, "online": True, "dead": False, "zone": None, "level": w["level"]}
            if n in self.pugs:
                # the clients split the full name; the rest is for one that somehow doesn't know them
                m.update({"surname": w["surname"], "class": w["class"], "race": w["race"], "guid": w["guid"]})
                if w.get("guildName"):
                    m["guildName"] = w["guildName"]
            members.append(m)
        self.group = {"kind": kind, "category": 1, "members": members}
        self.push_group()

    def clear_group(self):
        self.group = None
        self.push_group()

    def set_member(self, name, **kw):
        """Changes a group member on every client: dead=True, online=False, far=True (out of range: no
        guild through GetGuildInfo or UnitIsInMyGuild), ... name as set_group took it."""
        if not self.group:
            return
        for m in self.group["members"]:
            if m["name"] == name:
                m.update(kw)
        for c in self.online_clients():
            for k, v in kw.items():
                c.Game.SetMemberState(name, k, v)

    # --- login -------------------------------------------------------------------
    def login(self, c, ui_reload=False):
        """Logs c in. ui_reload=True is a /reload instead: PLAYER_ENTERING_WORLD says (false, true)."""
        c.online = True
        c.set_scenario("boot")
        enter = (False, True) if ui_reload else (True, False)
        for ev, args in (("ADDON_LOADED", (ADDON,)), ("SPELLS_CHANGED", ()), ("PLAYER_LOGIN", ()),
                         ("PLAYER_ENTERING_WORLD", enter), ("ZONE_CHANGED_NEW_AREA", ()), ("BAG_UPDATE_DELAYED", ())):
            c.fire(ev, *args)

        def roster():
            c.Game.RosterLoaded()
            c.fire("PLAYER_GUILD_UPDATE", "player")
            c.fire("GUILD_ROSTER_UPDATE", False)
        self.schedule(1.0, roster)
        for o in self.online_clients():
            if o is c:
                continue
            o.Game.SetMemberOnline(c.name, True, c.d["zone"])
            c.Game.SetMemberOnline(o.name, True, o.d["zone"])
            self.chat_to([o], "CHAT_MSG_SYSTEM", "|Hplayer:%s|h[%s]|h has come online." % (c.name, c.name), "")
            o.pending.append(("call", (lambda o=o: o.fire("GUILD_ROSTER_UPDATE", False),)))

    def boot(self, stagger=7.0, settle=120.0):
        for i, c in enumerate(self.clients):
            self.login(c)
            if i < len(self.clients) - 1:
                self.advance(stagger)
        self.advance(settle)

    # --- data views ----------------------------------------------------------------
    def store_of(self, c):
        return c.eval_json("(function() local GF = rawget(_G, 'Greenfields') local db = rawget(_G, 'GreenfieldsDB') "
                           "if not (GF and db and db.guilds) then return {} end return db.guilds[GF.gdbKey] and db.guilds[GF.gdbKey].store or {} end)()")


# ---------------------------------------------------------------------------
# Results collection
# ---------------------------------------------------------------------------
class Results:
    def __init__(self):
        self.scenarios = {}
        self.clients = {}       # "<sim>/<client>" -> report
        self.renders = []
        self.harness_failures = []

    def scenario(self, name):
        return self.scenarios.setdefault(name, {"status": "ok", "notes": [], "checks": []})


def compare_datasets(sim, names=None):
    stores = {c.name: sim.store_of(c) for c in sim.online_clients()}
    mismatches = []
    datasets = set()
    for s in stores.values():
        datasets.update(s.keys())
    if names:
        datasets = [d for d in datasets if d in names] + [d for d in names if d not in datasets]
    summary = {}
    for ds in sorted(datasets):
        ids = set()
        for s in stores.values():
            ids.update((s.get(ds) or {}).keys())
        summary[ds] = {"docs": len(ids)}
        for doc_id in sorted(ids):
            seen = {}
            for cname, s in stores.items():
                rec = (s.get(ds) or {}).get(doc_id)
                seen[cname] = None if rec is None else json.dumps([rec.get("r"), rec.get("a"), rec.get("x"), rec.get("d")], sort_keys=True)
            if len(set(seen.values())) > 1:
                detail = {}
                for cname, v in seen.items():
                    if v is None:
                        detail[cname] = "missing"
                    else:
                        r = json.loads(v)
                        detail[cname] = "rev %s by %s%s" % (r[0], r[1], " (deleted)" if r[2] else "")
                mismatches.append({"dataset": ds, "id": doc_id, "clients": detail})
        if not ids:
            summary[ds]["note"] = "no documents on any client"
    return mismatches, summary


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
def scenario_boot(sim, res, verify=True):
    t0 = time.time()
    sim.boot()
    sc = res.scenario("boot")
    sc["time"] = round(time.time() - t0, 1)
    for c in sim.clients:
        gk = c.eval_json("rawget(_G, 'Greenfields') and Greenfields.gdbKey")
        sc["checks"].append({"client": c.name, "guildKey": gk, "addonLoaded": c.load_ok})
    if verify:
        mism, summary = compare_datasets(sim, ["profile", "stats"])
        sc["datasets"] = summary
        sc["mismatches"] = mism
        if mism:
            sc["status"] = "mismatch"
            sc["notes"].append("%d profile/stats docs differ between clients after 120 s" % len(mism))
        for ds in ("profile", "stats"):
            n = summary.get(ds, {}).get("docs", 0)
            if n < len(sim.clients):
                sc["notes"].append("%s: only %d docs for %d clients" % (ds, n, len(sim.clients)))
                if sc["status"] == "ok":
                    sc["status"] = "incomplete"


def page_list(c):
    pl = c.UI.pageList
    out = []
    for i in range(1, len(pl) + 1):
        d = pl[i]
        hidden = False
        if d.hidden:
            try:
                hidden = bool(c.call("page hidden()", d.hidden))
            except lua51.LuaError:
                hidden = True
        out.append((u8(d.key), hidden))
    return out


CANCEL_RE = re.compile(r"\b(cancel|nah|close|no|done|back|ok|okay)\b", re.I)


def main_frame(c):
    return c.G[MAIN_FRAME]


def ensure_page(sim, c, key, arg):
    mf = main_frame(c)
    if mf is None:
        return False
    UI = c.UI
    if not c.MOCK.IsVisible(mf) or u8(UI.CurrentPage(UI) or "") != key:
        c.MOCK.HideSpecials(MAIN_FRAME)
        c.call("ShowPage " + key, UI.ShowPage, UI, key, arg)
        c.MOCK.Flush()
        return True
    return False


def dismiss(sim, c, budget):
    """After a click: answer popups once (type + primary for prompts, cancel otherwise), then
    Escape everything except the main window."""
    M = c.MOCK
    if M.focus is not None:
        M.UserKey(M.focus, "ESCAPE")
        if M.focus is not None:
            M.ClearFocus(M.focus)
    specials = M.VisibleSpecials(MAIN_FRAME)
    if len(specials) > 0 and budget["popups"] > 0:
        budget["popups"] -= 1
        f = specials[1]
        boxes = M.CollectVisible(f, "EditBox")
        buttons = M.CollectVisible(f, "Button,CheckButton")
        typed = False
        for i in range(1, len(boxes) + 1):
            type_text(sim, c, boxes[i], "Fuzzy 123")
            typed = True
        choice = None
        cancels, others = [], []
        for i in range(1, len(buttons) + 1):
            b = buttons[i]
            t = u8(M.ButtonText(b) or "")
            (cancels if CANCEL_RE.search(t) else others).append(b)
        if typed and others:
            choice = others[-1]
        elif cancels:
            choice = cancels[0]
        elif others:
            choice = others[0]
        if choice is not None and M.IsVisible(choice):
            c.Game.CursorTo(choice)
            M.UserClick(choice, "LeftButton")
        sim.tick()
    M.HideSpecials(MAIN_FRAME)
    tt = c.G.GameTooltip
    if tt is not None and tt.IsShown(tt):
        tt.Hide(tt)


def type_text(sim, c, box, text):
    """Types like a fast typist: clear, then one character per tick (20 chars/s), so
    debounced handlers see realistic timing."""
    M = c.MOCK
    M.UserType(box, "", True)
    for ch in text:
        if not M.IsVisible(box):
            break
        M.UserType(box, ch, False)
        sim.tick()


def click_button(sim, c, key, arg, b, stats, budget, button="LeftButton"):
    M = c.MOCK
    ensure_page(sim, c, key, arg)
    if not M.IsVisible(b):
        stats["skipped"] = stats.get("skipped", 0) + 1
        return False
    c.Game.CursorTo(b)
    M.UserEnter(b)
    M.UserLeave(b)
    if not M.IsVisible(b):
        return False
    M.UserClick(b, button)
    stats["clicks"] = stats.get("clicks", 0) + 1
    sim.tick()
    if button == "LeftButton" and M.IsVisible(b) and M.RegisteredFor(b, "RightButton"):
        ensure_page(sim, c, key, arg)
        if M.IsVisible(b):
            M.UserClick(b, "RightButton")
            stats["clicks"] += 1
            sim.tick()
    dismiss(sim, c, budget)
    return True


def fuzz_root(sim, c, key, arg, root, stats, label, max_buttons=400, shift_pass=40):
    """Hover + click every visible Button/CheckButton under root (a second pass picks up
    buttons the first pass revealed), a shift-click pass, hover every mouse-aware frame,
    type into every EditBox (+ Enter), and wheel every scrollable frame."""
    M = c.MOCK
    budget = {"popups": 16}
    done = set()
    for pass_no in (1, 2):
        ensure_page(sim, c, key, arg)
        targets = M.CollectVisible(root, "Button,CheckButton,DropdownButton")
        n = len(targets)
        buttons = []
        for i in range(1, n + 1):
            oid = int(M.ObjId(targets[i]))
            if oid not in done:
                done.add(oid)
                buttons.append(targets[i])
        if len(buttons) > max_buttons:
            stats.setdefault("notes", []).append("%s pass %d: %d buttons, fuzzed first %d" % (label, pass_no, len(buttons), max_buttons))
            buttons = buttons[:max_buttons]
        stats["buttons"] = stats.get("buttons", 0) + len(buttons)
        for b in buttons:
            click_button(sim, c, key, arg, b, stats, budget)
    if shift_pass:
        ensure_page(sim, c, key, arg)
        targets = M.CollectVisible(root, "Button,CheckButton")
        c.Game.SetModifiers(True, False, False)
        for i in range(1, min(len(targets), shift_pass) + 1):
            click_button(sim, c, key, arg, targets[i], stats, budget)
            stats["shiftClicks"] = stats.get("shiftClicks", 0) + 1
        c.Game.SetModifiers(False, False, False)
        dismiss(sim, c, budget)
    ensure_page(sim, c, key, arg)
    hov = M.CollectHoverables(root)
    for i in range(1, min(len(hov), 300) + 1):
        f = hov[i]
        if not M.IsVisible(f):
            continue
        c.Game.CursorTo(f)
        M.UserEnter(f)
        M.UserLeave(f)
        stats["hovers"] = stats.get("hovers", 0) + 1
    ensure_page(sim, c, key, arg)
    boxes = M.CollectVisible(root, "EditBox")
    for i in range(1, len(boxes) + 1):
        box = boxes[i]
        for text in ("Bazza", "12345 the quick brown fox", ""):
            ensure_page(sim, c, key, arg)
            if not M.IsVisible(box):
                break
            type_text(sim, c, box, text)
            M.UserKey(box, "ENTER")
            sim.tick()
            stats["typed"] = stats.get("typed", 0) + 1
            if M.IsVisible(box):
                M.UserKey(box, "ESCAPE")
            dismiss(sim, c, budget)
    ensure_page(sim, c, key, arg)
    wheels = M.CollectWheel(root)
    for i in range(1, len(wheels) + 1):
        w = wheels[i]
        for delta in (-1, -1, -1, -1, 1, 1, 1, 1):
            if M.IsVisible(w):
                M.UserWheel(w, delta)
                stats["wheels"] = stats.get("wheels", 0) + 1
    sim.tick()


def export_scene(c, path):
    s = c.json_of(c.MOCK, c.MOCK.ExportScene(None))
    data = u8(s)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(data)
    return json.loads(data)


def queue_render(res, c, scene, scene_path, out_png, crop_frame=MAIN_FRAME, pad=30):
    crop = None
    frames = scene.get("frames", [])
    for f in frames:
        if f.get("name") == crop_frame:
            x, y, w, h = f["rect"]
            crop = [max(0, x - pad), max(0, y - pad), w + 2 * pad, h + 2 * pad]
    res.renders.append({"scene": scene_path, "out": out_png, "crop": crop})
    toast = any(f.get("type") == "Button" and "UI/Toast.lua" in (f.get("where") or "") for f in frames)
    if toast:
        res.renders.append({"scene": scene_path, "out": out_png.replace(".png", "-screen.png"), "crop": None})
    return toast


def error_count(c):
    n1 = c.rt.eval("function(M) return #M.errors end")(c.MOCK)
    n2 = c.rt.eval("function() local GF = rawget(_G, 'Greenfields') return GF and GF.errors and #GF.errors or 0 end")()
    return int(n1), int(n2)


def scenario_pages(sim, res, render_dir, sizes=True, name="pages", clients=None, combat=False, arg_key="Bazza",
                   render_clients=None, suffix=""):
    sc = res.scenario(name)
    t0 = time.time()
    sc.setdefault("pages", {})
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)
    for c in (clients or sim.clients):
        UI = c.UI
        if UI is None:
            c.harness_error("Greenfields.UI missing; pages skipped")
            continue
        c.set_scenario(name + ":open")
        c.call("UI:OpenMain", UI.OpenMain, UI)
        sim.advance(1.0)
        if combat:
            c.Game.SetCombat(True)
            sim.advance(0.5)
        pages = page_list(c)
        for key, hidden in pages:
            label = name + ":" + key
            c.set_scenario(label)
            e0 = error_count(c)
            arg = arg_key if key == "profile" else None
            stats = {"hidden": hidden}
            c.MOCK.HideSpecials(MAIN_FRAME)
            c.call("ShowPage " + key, UI.ShowPage, UI, key, arg)
            sim.advance(1.0)
            c.MOCK.CheckLayout()
            if scene_dir and (render_clients is None or c.name in render_clients):
                sp = os.path.join(scene_dir, "%s-%s%s.json" % (c.name, key, suffix))
                scene = export_scene(c, sp)
                png = os.path.join(render_dir, "%s-%s%s.png" % (c.name, key, suffix))
                stats["toast"] = queue_render(res, c, scene, sp, png)
                stats["items"] = len(scene.get("items", []))
            page = UI.pages[key]
            pf = page.frame if page is not None else None
            if pf is not None:
                try:
                    fuzz_root(sim, c, key, arg, pf, stats, label)
                except Exception:
                    tb = traceback.format_exc()
                    res.harness_failures.append("fuzz %s/%s: %s" % (c.name, key, tb))
                    log(tb)
                    stats["harnessFailure"] = tb.strip().splitlines()[-1]
            if sizes:
                mf = main_frame(c)
                for (w, h) in ((900, 580), (1400, 900)):
                    c.set_scenario("%s@%dx%d" % (label, w, h))
                    mf.SetSize(mf, w, h)
                    c.MOCK.Flush()
                    c.call("ShowPage " + key, UI.ShowPage, UI, key, arg)
                    sim.advance(0.5)
                    c.MOCK.CheckLayout()
                    if scene_dir and key == "home":
                        sp = os.path.join(scene_dir, "%s-%s-%dx%d.json" % (c.name, key, w, h))
                        scene = export_scene(c, sp)
                        queue_render(res, c, scene, sp, os.path.join(render_dir, "%s-%s-%dx%d.png" % (c.name, key, w, h)))
                mf.SetSize(mf, 1040, 680)
                c.MOCK.Flush()
                c.set_scenario(label)
            e1 = error_count(c)
            stats["newErrors"] = {"harness": e1[0] - e0[0], "addon": e1[1] - e0[1]}
            sc["pages"]["%s/%s" % (c.name, key)] = stats
            vlog("[%s] %s %-12s buttons=%s clicks=%s new errors=%s" % (c.name, name, key, stats.get("buttons"), stats.get("clicks"), stats["newErrors"]))
        # main window chrome (header buttons, nav, me card, grip)
        c.set_scenario(name + ":chrome")
        e0 = error_count(c)
        c.call("ShowPage home", UI.ShowPage, UI, "home", None)
        sim.advance(0.5)
        mf = main_frame(c)
        stats = {}
        content = mf.content
        chrome = c.MOCK.CollectVisible(mf, "Button,CheckButton")
        lst = [chrome[i] for i in range(1, len(chrome) + 1) if not c.MOCK.IsDescendant(chrome[i], content)]
        budget = {"popups": 6}
        for b in lst:
            click_button(sim, c, "home", None, b, stats, budget)
        e1 = error_count(c)
        stats["newErrors"] = {"harness": e1[0] - e0[0], "addon": e1[1] - e0[1]}
        sc["pages"]["%s/(chrome)" % c.name] = stats
        # the changelog popup: long wrapped notes must size the dialog (rendered for the first client)
        if scene_dir and c is (clients or sim.clients)[0]:
            c.set_scenario(name + ":changelog")
            c.lua_hw("SlashCmdList.GREENFIELDS('changelog')")
            sim.advance(0.5)
            c.MOCK.CheckLayout()
            sp = os.path.join(scene_dir, "%s-changelog%s.json" % (c.name, suffix))
            queue_render(res, c, export_scene(c, sp), sp, os.path.join(render_dir, "%s-changelog%s.png" % (c.name, suffix)),
                         crop_frame="GreenfieldsModal")
            c.lua_hw("Greenfields.UI:CloseModal()")
            sim.advance(0.2)
        if combat:
            c.Game.SetCombat(False)
        c.MOCK.HideSpecials(None)
        sim.advance(1.0)
    sc["time"] = round(sc.get("time", 0) + time.time() - t0, 1)
    bad = [k for k, v in sc["pages"].items() if (v.get("newErrors") or {}).get("harness") or (v.get("newErrors") or {}).get("addon")]
    sc["pagesWithErrors"] = bad
    if bad:
        sc["status"] = "errors"


def raid_sequence(sim, res, sc_name):
    sc = res.scenario(sc_name)
    clients = sim.clients
    names = [c.name for c in clients]
    sp, bz, sh = (sim.by_name.get(n) for n in ("Spencer", "Bazza", "Shazza"))
    host = sp or clients[0]
    for c in clients:
        c.set_scenario(sc_name)
    # raid-night prep through the addon's own public APIs (what the officer/raiders would
    # click): an event starting in 10 minutes, sign-ups, an SR session and two reserves
    prep = sc.setdefault("prep", {})
    r = host.lua_hw("local R = Greenfields.Raids if not (R and R.CreateEvent) then return false, 'no GF.Raids' end "
                    "local ok, ids = R:CreateEvent({ title = 'Hyjal Wednesday', instance = 'Hyjal Summit', "
                    "time = GetServerTime() + 600, duration = 10800, srLimit = 2, notes = 'Bring flasks.' }, 1) "
                    "return ok, type(ids) == 'table' and ids[1] or ids")
    event_id = None
    if isinstance(r, tuple) and len(r) >= 3 and r[1]:
        event_id = u8(r[2])
    prep["event"] = event_id or u8(str(r[2] if isinstance(r, tuple) and len(r) > 2 else r))
    sim.advance(5)
    if event_id:
        for c in clients:
            status = "late" if c.name == "Shazza" else "yes"
            c.lua_hw("local R = Greenfields.Raids return R:SetSignup(..., '%s', nil, 'keen as')" % status, event_id)
        sim.advance(5)
    r = host.lua_hw("local SR = Greenfields.SR if not (SR and SR.Start) then return false, 'no GF.SR' end "
                    "return SR:Start({ title = 'Hyjal SR', instance = 'Hyjal Summit', eventId = ..., limit = 2 })", event_id)
    prep["srSession"] = [u8(x) if isinstance(x, (str, bytes)) else x for x in (r if isinstance(r, tuple) else (r,))]
    sim.advance(5)
    for c, item in ((bz, LOOT_ITEMS[0]), (sh, LOOT_ITEMS[1])):
        if c is not None:
            c.lua_hw("local SR = Greenfields.SR return SR and SR.AddReserve and SR:AddReserve(...)", item)
    sim.advance(10)
    # form the group: party first, then convert to raid and fill up
    party = names[:min(5, len(names))]
    while len(party) < 5:
        party.append(RAID_FAKES[len(party) - len(names)])
    sim.set_group("party", party[:5], host.name)
    sim.advance(2)
    raid = names + [n for n in RAID_FAKES][:max(0, 10 - len(names))]
    sim.set_group("raid", raid, host.name, assists=("Bazza",) if "Bazza" in names else ())
    sim.chat_to(sim.group_clients(), "CHAT_MSG_SYSTEM", "Party converted to Raid", "")
    for n in raid:
        if n != host.name:
            sim.chat_to([host], "CHAT_MSG_SYSTEM", "%s has joined the raid group." % n, "")
    sim.advance(5)
    # buffs on everyone (as each client would see them)
    auras = {
        "Spencer": [{"spellId": 25289, "duration": 180, "remaining": 150}, {"spellId": 10938, "duration": 3600, "remaining": 3000},
                    {"spellId": 10157, "duration": 3600, "remaining": 2900}],
        "Bazza": [{"spellId": 10938, "duration": 3600, "remaining": 3000}, {"spellId": 27841, "duration": 3600, "remaining": 3100},
                  {"spellId": 10157, "duration": 3600, "remaining": 2900}],
        "Shazza": [{"spellId": 10938, "duration": 3600, "remaining": 3000}, {"spellId": 10157, "duration": 3600, "remaining": 2900},
                   {"spellId": 1229741, "duration": 3600, "remaining": 1800}, {"spellId": 1229513, "duration": 3600, "remaining": 1800, "hidden": True}],
        "Davo": [{"spellId": 25289, "duration": 180, "remaining": 150}],
        "Kylie": [{"spellId": 25898, "duration": 3600, "remaining": 3000}],
    }
    for c in sim.online_clients():
        for who, lst in auras.items():
            c.Game.SetAuras(who, c.rt.execute("return " + to_lua(lst)))
    sim.advance(1)
    # enter Hyjal Summit
    for c in sim.group_clients():
        c.Game.EnterInstance(c.rt.execute("return " + to_lua(HYJAL)))
    sim.advance(5)
    # ready check
    rc = sim.group_clients()
    for c in rc:
        c.Game.ReadyCheck(host.name, 35)
    sim.advance(1)
    for n in raid:
        for c in rc:
            c.Game.ReadyConfirm(n, n != "Randy")
    sim.advance(1)
    for c in rc:
        c.Game.ReadyFinished()
    sim.advance(2)

    def all_fire(ev, *args):
        for c in sim.group_clients():
            c.fire(ev, *args)

    # pull 1: wipe (Shazza dies first)
    for c in sim.group_clients():
        c.Game.SetCombat(True)
    all_fire("ENCOUNTER_START", 3001, "Bandalar", 1, 20)
    sim.advance(8)
    if sh:
        sh.Game.Die()
        sim.set_member("Shazza", dead=True)
    sim.advance(10)
    for n in raid:
        sim.set_member(n, dead=True)
    all_fire("ENCOUNTER_END", 3001, "Bandalar", 1, 20, 0)
    for c in sim.group_clients():
        c.Game.SetCombat(False)
    sim.advance(3)
    if sh:
        sh.Game.Release()
        sim.advance(2)
        sh.Game.Resurrect()
    for n in raid:
        sim.set_member(n, dead=False)
    sim.advance(20)
    # pull 2: kill
    for c in sim.group_clients():
        c.Game.SetCombat(True)
    all_fire("ENCOUNTER_START", 3001, "Bandalar", 1, 20)
    sim.advance(30)
    all_fire("ENCOUNTER_END", 3001, "Bandalar", 1, 20, 1)
    all_fire("BOSS_KILL", 3001, "Bandalar")
    for c in sim.group_clients():
        c.Game.SetCombat(False)
    sim.advance(3)
    # loot on the host: 3 rare/epic items + coin + a common
    slots = [{"kind": "item", "id": i, "count": 1} for i in LOOT_ITEMS] + \
            [{"kind": "money", "copper": 352718}, {"kind": "item", "id": 14047, "count": 3}]
    host.Game.OpenLoot(host.rt.execute("return " + to_lua(slots)), None)
    sim.advance(1)
    for idx, item in enumerate(LOOT_ITEMS):
        for c in sim.group_clients():
            c.Game.StartRoll(101 + idx, item, 60000, 1)
    sim.advance(2)
    winners = [n for n in ("Spencer", "Bazza", "Shazza") if n in sim.by_name] or [host.name]
    for idx, item in enumerate(LOOT_ITEMS):
        roll_fmt = u8(host.G.RANDOM_ROLL_RESULT) or "%s rolls %d (%d-%d)"
        for j, n in enumerate(raid):
            roll = (37 * (idx + 3) + 53 * (j + 1)) % 100 + 1
            sim.chat_to(sim.group_clients(), "CHAT_MSG_SYSTEM", roll_fmt % (n, roll, 1, 100), "")
        sim.advance(1)
    for idx, item in enumerate(LOOT_ITEMS):
        winner = winners[idx % len(winners)]
        wc = sim.by_name[winner]
        link = u8(wc.MOCK.ItemLink(item))
        for c in sim.group_clients():
            c.Game.EndRoll(101 + idx)
            if c.name == winner:
                c.Game.AddItem(item, 1)
                c.Game.DeliverChat("CHAT_MSG_LOOT", "You receive loot: %s." % link, winner)
            else:
                c.Game.DeliverChat("CHAT_MSG_LOOT", "%s receives loot: %s." % (winner, link), winner)
            cls = sim.world[winner]["class"]
            c.fire("ENCOUNTER_LOOT_RECEIVED", 3001, item, link, 1, winner, cls)
        sim.advance(1)
    for i in range(4, 6):
        host.lua("LootSlot(...)", i)
    sim.advance(1)
    host.Game.CloseLoot()
    sim.advance(5)
    # whispers to the host
    host.Game.DeliverChat("CHAT_MSG_WHISPER", "!sr 12345", "Kylie")
    host.Game.DeliverChat("CHAT_MSG_WHISPER", "!sr [Bark of Bandalar]", "Randy-Yojamba")
    host.Game.DeliverChat("CHAT_MSG_WHISPER", "!sr", "Davo")
    sim.advance(3)
    # leave the instance; camp + hearth back in the world
    for c in sim.group_clients():
        c.Game.LeaveInstance("Mount Hyjal")
    sim.advance(3)
    camp_caster = bz or host
    camp_caster.Game.Cast(1307227, camp_caster.rt.execute("return " + to_lua({"cooldown": 300, "itemCooldown": 300, "item": 279981})))
    sim.advance(2)
    for c in sim.online_clients():
        for n in raid[:5]:
            c.Game.SetAuras(n, c.rt.execute("return " + to_lua([{"spellId": 1289723, "duration": 60, "remaining": 60}])))
    sim.advance(5)
    for c in sim.online_clients():
        for n in raid[:5]:
            c.Game.SetAuras(n, c.rt.execute("return " + to_lua([{"spellId": 1229741, "duration": 3600, "remaining": 3600},
                                                                 {"spellId": 1230172, "duration": 3600, "remaining": 3600, "hidden": True}])))
    sim.advance(3)
    host.Game.Cast(8690, host.rt.execute("return " + to_lua({"cooldown": 1800, "itemCooldown": 1800, "item": 6948})))
    sim.advance(2)
    # trade skill window on Bazza
    if bz:
        bz.Game.OpenTradeSkill(bz.rt.execute("return " + to_lua(BAZZA_TAILORING)))
        sim.advance(2)
        bz.fire("TRADE_SKILL_LIST_UPDATE")
        sim.advance(1)
        bz.Game.LearnRecipe(18453)
        sim.advance(1)
        bz.Game.CloseTradeSkill()
        sim.advance(1)
    # money, level, merchant, quest
    for c in sim.online_clients():
        c.Game.SetMoney(c.d["money"] + 352718 // max(1, len(clients)))
    sim.advance(1)
    if sh:
        sh.Game.SetLevel(60)
    sim.advance(1)
    host.Game.OpenMerchant(host.rt.execute("return " + to_lua({"canRepair": True, "repairCost": 45120})))
    sim.advance(1)
    host.Game.SetMoney(host.d["money"] - 45120)
    host.Game.RemoveItem(14047, 3)
    sim.advance(1)
    host.Game.CloseMerchant()
    sim.advance(1)
    (bz or host).fire("QUEST_TURNED_IN", 96101, 4200, 1500)
    (bz or host).Game.SetMoney((bz or host).d["money"] + 9999)
    sim.advance(1)
    # let everything replicate (the lazy datasets flush every 60 s / 300 s: stats is lazy = 300)
    sim.advance(360)
    mism, summary = compare_datasets(sim)
    sc["datasets"] = summary
    sc["mismatches"] = mism
    if mism:
        sc["status"] = "mismatch"
        sc["notes"].append("%d dataset docs differ between clients after the raid" % len(mism))
    sc["chatSent"] = [x for x in sim.chat_routed]
    sim.clear_group()
    sim.advance(2)


def scenario_raid(sim, res):
    t0 = time.time()
    raid_sequence(sim, res, "raid")
    res.scenario("raid")["time"] = round(time.time() - t0, 1)


def scenario_secrets(res, n_clients):
    sim = Sim(n_clients, "secrets")
    t0 = time.time()
    sim.boot()
    for c in sim.clients:
        for cat in ("names", "guids", "roster", "rosterfields", "auras", "chat", "encounter", "spell"):
            c.Game.SetSecret(cat, True)
    raid_sequence(sim, res, "secrets")
    scenario_pages(sim, res, None, sizes=False, name="secrets-ui", clients=sim.clients[:1], combat=True, arg_key="Shazza")
    sc = res.scenario("secrets")
    sc["time"] = round(time.time() - t0, 1)
    sc["categories"] = ["names", "guids", "roster", "rosterfields", "auras", "chat", "encounter", "spell"]
    return sim


def scenario_gate(res, render_dir):
    """The guild lock (Core/Gate.lua): who it shuts out, and that it never shuts out a guildie. Only a
    failed check fails the run, so everything here is written as what should be true."""
    sc = res.scenario("gate")
    t0 = time.time()
    sim = Sim(7, "gate")
    spencer, bazza, shazza, kev, trish, mick, wayne = sim.clients[:7]     # the last two log in late
    for c in sim.clients:
        c.set_scenario("gate")
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("gate: %s (got %r)" % (name, got))

    def why(c):
        return c.eval_json("Greenfields.Gate:Why()")

    def shown(c, name):
        return c.eval_json("(rawget(_G, '%s') and %s:IsShown()) and true or false" % (name, name))

    def main_up(c):
        return shown(c, MAIN_FRAME)

    def gate_up(c):
        return shown(c, "GreenfieldsGate")

    def heading(c):
        return c.eval_json("rawget(_G, 'GreenfieldsGate') and GreenfieldsGate.heading:GetText()")

    def stats(c):
        return c.eval_json("{ sent = Greenfields.Comm.stats.sent, recv = Greenfields.Comm.stats.recv, queued = Greenfields.Comm:QueueSize() }")

    def prints(c, text):
        return sum(1 for l in c.jsonv(c.MOCK.printLog) if text in str(l))

    def toast_up(c):
        scene = json.loads(u8(c.json_of(c.MOCK, c.MOCK.ExportScene(None))))
        return any(f.get("type") == "Button" and "UI/Toast.lua" in (f.get("where") or "") for f in scene.get("frames", []))

    def slash(c, msg):
        c.lua("SlashCmdList.GREENFIELDS(...)", msg)
        sim.advance(0.2)

    def render(c, label):
        if not render_dir:
            return
        sp = os.path.join(scene_dir, "gate-%s.json" % label)
        scene = export_scene(c, sp)
        queue_render(res, c, scene, sp, os.path.join(render_dir, "gate-%s.png" % label), crop_frame="GreenfieldsGate")

    # --- logging in -------------------------------------------------------------------
    bazza.Game.SetGuild("Greenfields", True)     # a guildie whose guild name is slow to turn up
    shazza.Game.SetGuild(None)                   # a guildie the client says has no guild, at first
    kev.Game.SetGuild("Gooner Gang", True)       # in someone else's guild, name not through yet
    trish.Game.SetGuild(None)                    # in no guild at all
    for c in sim.clients[:5]:
        sim.login(c)
    sim.advance(0.5)
    check("guildie is open at login", why(spencer) is None, why(spencer))
    check("slow guild name doesn't shut anything", why(bazza) is None, why(bazza))
    check("no guild starts out as checking", why(trish) == "checking", why(trish))
    check("another guild reads as open until its name is known", why(kev) is None, why(kev))
    sim.advance(2)
    kev.Game.SetGuild("Gooner Gang")
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    check("another guild shuts as soon as its name is known", why(kev) == "other", why(kev))
    check("the gate knows who they're with", kev.eval_json("Greenfields.Gate:Guild()") == "Gooner Gang")

    kev.lua("Greenfields.UI:ToggleMain()")
    check("other guild: toggling gets the gate, not the window", gate_up(kev) and not main_up(kev))
    render(kev, "other")
    kev.lua("Greenfields.UI:ToggleMain()")
    check("other guild: toggling closes the gate again", not gate_up(kev))

    trish.lua("Greenfields.UI:ToggleMain()")
    check("checking: the window says so", gate_up(trish) and heading(trish) == "Hang on a sec", heading(trish))
    render(trish, "checking")
    slash(trish, "update")
    check("a how-to box can open while checking", shown(trish, "GreenfieldsModal"))

    sim.advance(10)
    shazza.Game.SetGuild("Greenfields")
    shazza.fire("PLAYER_GUILD_UPDATE", "player")
    check("late guild turns up: open again", why(shazza) is None, why(shazza))
    check("a guildie who was only checking never hears residents only", prints(shazza, "Residents only") == 0)
    check("nor gets the welcome", not toast_up(shazza))

    sim.advance(15)
    check("no guild is still only checking at 27 s", why(trish) == "checking", why(trish))
    sim.advance(9)
    check("no guild shuts after the grace", why(trish) == "noguild", why(trish))
    check("the open gate changes its words by itself", heading(trish) == "Residents only", heading(trish))
    check("checking turning into shut leaves that box alone", shown(trish, "GreenfieldsModal"))
    trish.lua("Greenfields.UI:CloseModal()")
    check("it's not in chat yet, in case it fixes itself", prints(trish, "Residents only") == 0)
    sim.advance(6)
    check("then it's said once in chat", prints(trish, "Residents only") == 1)
    sim.advance(30)
    check("and only once", prints(trish, "Residents only") == 1)
    render(trish, "noguild")
    check("slow guild name still hasn't shut anything", why(bazza) is None, why(bazza))
    bazza.Game.SetGuild("Greenfields")
    bazza.fire("PLAYER_GUILD_UPDATE", "player")
    check("slow guild name arrives: open", why(bazza) is None, why(bazza))

    # --- what shut means --------------------------------------------------------------
    sim.advance(90)
    for c, label in ((kev, "other guild"), (trish, "no guild")):
        st = stats(c)
        check(label + ": nothing sent, nothing heard, nothing queued", st["sent"] == 0 and st["recv"] == 0 and st["queued"] == 0, st)
        check(label + ": sends are refused", c.eval_json("Greenfields.Comm:Guild('HI', {})") is False)
        got = c.eval_json("(function() local ok, w = Greenfields.API.SendChat('oi', 'SAY') return { ok = ok, why = w } end)()")
        check(label + ": chat is refused", got.get("ok") is False and got.get("why") == "gate", got)
    st = stats(spencer)
    check("guildies talk among themselves meanwhile", st["sent"] > 0 and st["recv"] > 0, st)
    check("guildies never hear of them", spencer.eval_json("Greenfields.Comm:HasAddon('Trish') == nil and Greenfields.Comm:HasAddon('Kev') == nil") is True)

    for msg in ("raids", "", "toast", "nonsense"):
        trish.lua("GreenfieldsGate:Hide()")
        slash(trish, msg)
        check("/gf %s gets the gate" % msg, gate_up(trish) and not main_up(trish))
    trish.lua("GreenfieldsGate:Hide()")
    trish.lua("Greenfields.UI:ShowPage('raids')")
    check("ShowPage gets the gate", gate_up(trish) and not main_up(trish))
    trish.lua("GreenfieldsGate:Hide()")
    trish.lua("Greenfields.UI:OpenMain('settings')")
    check("OpenMain gets the gate", gate_up(trish) and not main_up(trish))
    trish.lua("GreenfieldsGate:Hide()")
    n = len(trish.jsonv(trish.MOCK.printLog))
    slash(trish, "version")
    check("/gf version still answers", len(trish.jsonv(trish.MOCK.printLog)) > n and not gate_up(trish))
    slash(trish, "doctor")
    check("/gf doctor still answers", prints(trish, "Guild lock: Shut") == 1 and not gate_up(trish))
    n = prints(trish, "not in a guild")
    slash(trish, "gate")
    check("/gf gate says why", prints(trish, "not in a guild") == n + 1 and not gate_up(trish))
    for msg in ("update", "changelog"):
        slash(trish, msg)
        check("/gf %s opens its box, not the gate" % msg, shown(trish, "GreenfieldsModal") and not gate_up(trish) and not main_up(trish))
        if msg == "update":
            check("/gf update owns up that it can't hear about new versions",
                  trish.eval_json("Greenfields.UI ~= nil") is True and "Updating" in str(trish.eval_json("GreenfieldsModal.dialog and GreenfieldsModal.dialog.title:GetText()")))
        trish.lua("Greenfields.UI:CloseModal()")
    slash(trish, "report")
    check("/gf report opens its box, not the gate", shown(trish, "GreenfieldsModal") and not gate_up(trish) and not main_up(trish))
    check("/gf report says why", "not in a guild" in str(trish.eval_json("GreenfieldsModal.dialog.edit:GetText()")))
    trish.lua("Greenfields.UI:CloseModal()")
    slash(trish, "mic")
    check("/gf mic gets the gate", gate_up(trish) and not main_up(trish))
    trish.lua("GreenfieldsGate:Hide()")
    for msg in ("errors", "debug", "debug", "comm"):
        n = len(trish.jsonv(trish.MOCK.printLog))
        slash(trish, msg)
        check("/gf %s still answers" % msg, len(trish.jsonv(trish.MOCK.printLog)) > n and not gate_up(trish))

    trish.lua("Greenfields.UI:Toast({ title = 'oi', text = 'oi', force = true })")
    sim.advance(0.5)
    check("no signs", not toast_up(trish))
    trish.lua("Greenfields.gateTipRan = false; Greenfields.API.TooltipPostCall('Item', function() Greenfields.gateTipRan = true end)")
    trish.lua("GameTooltip:SetOwner(UIParent, 'ANCHOR_NONE'); GameTooltip:SetItemByID(6948)")
    check("no tooltip lines", trish.eval_json("Greenfields.gateTipRan") is False)
    spencer.lua("Greenfields.gateTipRan = false; Greenfields.API.TooltipPostCall('Item', function() Greenfields.gateTipRan = true end)")
    spencer.lua("GameTooltip:SetOwner(UIParent, 'ANCHOR_NONE'); GameTooltip:SetItemByID(6948)")
    check("guildies still get them", spencer.eval_json("Greenfields.gateTipRan") is True)
    btn = "GreenfieldsMinimapButton"
    trish.MOCK.UserClick(trish.G[btn], "RightButton")
    check("minimap right-click gets the gate, not the menu", gate_up(trish))
    trish.MOCK.UserClick(trish.G[btn], "LeftButton")
    check("minimap left-click closes it", not gate_up(trish))

    # --- joining while the game's running ---------------------------------------------
    trish.lua("Greenfields.UI:ShowGate()")
    trish.Game.SetGuild("Greenfields")
    trish.fire("PLAYER_GUILD_UPDATE", "player")
    trish.fire("GUILD_ROSTER_UPDATE", False)
    check("join: open straight away", why(trish) is None, why(trish))
    check("join: the gate turns into the window", main_up(trish) and not gate_up(trish))
    sim.advance(0.5)
    check("join: a welcome sign", toast_up(trish))
    check("join: and a chat line", prints(trish, "You're on the street") == 1)
    trish.lua("Greenfields.UI:HideMain()")
    sim.advance(170)
    check("join: on the guild's partition", trish.eval_json("Greenfields.gdbKey") == "Greenfields|Alliance", trish.eval_json("Greenfields.gdbKey"))
    check("join: guildies hear hello", spencer.eval_json("Greenfields.Comm:HasAddon('Trish') ~= nil") is True)
    check("join: caught up on the street's data", trish.eval_json("Greenfields.Store:Count('profile')") >= 4, trish.eval_json("Greenfields.Store:Count('profile')"))
    check("join: guildies get theirs", spencer.eval_json("Greenfields.Store:Get('profile', 'Trish') ~= nil") is True)
    kev.Game.SetGuild("Greenfields")
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    check("swapping to our guild opens too", why(kev) is None, why(kev))
    sim.advance(170)

    # --- leaving -----------------------------------------------------------------------
    bazza.lua("Greenfields.UI:OpenMain('raids')")
    bazza.Game.SetGuild(None)
    bazza.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(10)
    check("kicked: a blip doesn't slam the window shut", main_up(bazza) and why(bazza) is None, why(bazza))
    sim.advance(26)
    check("kicked: shut after the grace", why(bazza) == "noguild", why(bazza))
    check("kicked: the gate takes the window's place", gate_up(bazza) and not main_up(bazza))
    st1 = stats(bazza)
    sim.advance(60)
    st2 = stats(bazza)
    check("kicked: gone quiet", st2["sent"] == st1["sent"] and st2["recv"] == st1["recv"] and st2["queued"] == 0, [st1, st2])
    check("kicked: their saved data's still there", bazza.eval_json("GreenfieldsDB.guilds['Greenfields|Alliance'] ~= nil") is True)
    bazza.Game.SetGuild("Greenfields")
    bazza.fire("PLAYER_GUILD_UPDATE", "player")
    check("reinvited: back in", why(bazza) is None and main_up(bazza) and not gate_up(bazza))
    got = bazza.eval_json("(function() local ok, w = Greenfields.Attendance:Start(true) return tostring(w) end)()")
    check("reinvited: roll call isn't stuck loading", got != "loading", got)
    bazza.lua("Greenfields.UI:HideMain()")
    sim.advance(5)
    # a member who drops for a blip and comes back inside the grace never notices
    spencer.lua("Greenfields.UI:OpenMain('home')")
    spencer.Game.SetGuild(None)
    spencer.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(6)
    spencer.Game.SetGuild("Greenfields")
    spencer.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(40)
    check("guildie blip: never shut", why(spencer) is None and main_up(spencer) and prints(spencer, "Residents only") == 0)
    spencer.lua("Greenfields.UI:HideMain()")

    # --- false alarms ------------------------------------------------------------------
    # the client gives a wrong guild for a moment, then the right one: nobody ever hears about it
    n = prints(spencer, "Residents only")
    spencer.Game.SetGuild("Someone Else")
    spencer.lua("Greenfields.Gate:Check()")
    check("false alarm: shuts on the evidence", why(spencer) == "other", why(spencer))
    sim.advance(2)
    spencer.Game.SetGuild("Greenfields")
    spencer.lua("Greenfields.Gate:Check()")
    sim.advance(0.5)
    check("false alarm: open again, no chat", why(spencer) is None and prints(spencer, "Residents only") == n and prints(spencer, "You're on the street") == 0)
    check("false alarm: no welcome sign", not toast_up(spencer))
    # time spent on a loading screen doesn't count against the grace
    kev.Game.SetGuild(None)
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(25)
    check("zoning: not shut at 25 s", why(kev) is None, why(kev))
    kev.fire("PLAYER_ENTERING_WORLD", False, False)
    sim.advance(25)
    check("zoning: the clock started again", why(kev) is None, why(kev))
    sim.advance(15)
    check("zoning: still shuts once it's had its grace", why(kev) == "noguild", why(kev))
    # invited, but the guild's name won't come through: it has to open eventually
    kev.lua("GreenfieldsGate:Hide()")
    kev.Game.SetGuild("Greenfields", True)
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(10)
    check("invited, name not through: stays shut for now", why(kev) == "noguild", why(kev))
    sim.advance(25)
    check("invited, name never through: opens", why(kev) is None, why(kev))
    kev.Game.SetGuild("Greenfields")
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    check("name turns up: still open", why(kev) is None, why(kev))
    sim.advance(5)

    # --- which names count ------------------------------------------------------------
    for name, ok in (("Greenfields", True), ("GREENFIELDS", True), ("greenfields", True), ("The Greenfields", True),
                     ("Green Fields WA", True), ("Greenfields Mandurah", True), ("Greenfield", True), ("Green Field WA", True),
                     ("Evergreen", False), ("Green Acres", False), ("Fields Of Green", False)):
        trish.Game.SetGuild(name)
        trish.lua("Greenfields.Gate:Check()")
        check("guild named %r %s" % (name, "opens" if ok else "stays shut"), (why(trish) is None) == ok, why(trish))
    trish.Game.SetGuild("Greenfields")
    trish.lua("Greenfields.Gate:Check()")

    # --- before launch, everyone's in ------------------------------------------------
    trish.Game.SetGuild("Gooner Gang")
    trish.lua("Greenfields.Gate:Check()")
    check("other guild is shut after launch", why(trish) == "other")
    trish.MOCK.SetClock(1793833200 - 1, sim.uptime)
    trish.lua("Greenfields.Gate:Check()")
    check("anyone's open the second before launch", why(trish) is None, why(trish))
    check("and it says so", "until Forever goes live" in str(trish.eval_json("Greenfields.Gate:Status()")))
    trish.MOCK.SetClock(1793833200, sim.uptime)
    trish.lua("Greenfields.Gate:Check()")
    check("the second it's live the lock's on", why(trish) == "other", why(trish))
    sim.advance(6)

    # --- a guild name we can't read --------------------------------------------------
    trish.Game.SetGuild("Greenfields")
    trish.lua("Greenfields.Gate:Check()")
    trish.Game.SetSecret("guildname", True)
    sim.advance(10)
    check("guildie with a secret guild name stays open", why(trish) is None, why(trish))
    trish.Game.SetGuild("Gooner Gang")
    sim.advance(40)
    check("a name we can't read never shuts it", why(trish) is None, why(trish))
    trish.Game.SetGuild(None)
    sim.advance(40)
    check("a no-guild we can't read never shuts it", why(trish) is None, why(trish))
    trish.Game.SetGuild("Gooner Gang")
    trish.Game.SetSecret("guildname", False)
    sim.advance(6)
    check("readable again: it's a straight answer", why(trish) == "other", why(trish))
    trish.Game.SetGuild("Greenfields")
    sim.advance(6)
    trish.Game.SetGuild("")
    trish.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(6)
    check("a blank guild name isn't another guild", why(trish) is None, why(trish))
    check("nor does it make a guild called nothing", trish.eval_json("GreenfieldsDB.guilds['|Alliance'] == nil") is True)
    trish.Game.SetGuild("Greenfields")
    trish.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(6)
    check("the real name brings the guild's data back", trish.eval_json("Greenfields.gdbKey") == "Greenfields|Alliance", trish.eval_json("Greenfields.gdbKey"))

    # --- the test switch --------------------------------------------------------------
    spencer.lua("Greenfields.UI:OpenMain('home')")
    n = prints(spencer, "You're on the street")
    slash(spencer, "gate test")
    check("test: shuts it for a guildie", why(spencer) == "noguild" and spencer.eval_json("Greenfields.gateShut") is True)
    check("test: shows the gate", gate_up(spencer) and not main_up(spencer))
    check("test: says how to get out", "gate test" in str(spencer.eval_json("GreenfieldsGate.note:GetText()")))
    sim.advance(10)
    check("test: holds", why(spencer) == "noguild")
    slash(spencer, "gate test")
    check("test over: open", why(spencer) is None and main_up(spencer) and not gate_up(spencer))
    sim.advance(0.5)
    check("test over: no welcome", not toast_up(spencer) and prints(spencer, "You're on the street") == n)
    spencer.lua("Greenfields.UI:HideMain()")

    # --- guild data only goes to the guild -------------------------------------------
    spencer.lua("Greenfields.gateSent = {}; local C = Greenfields.Comm; local w = C.Whisper; Greenfields.gateRealWhisper = w; "
                "C.Whisper = function(self, target, op, ...) table.insert(Greenfields.gateSent, target .. ':' .. op) return w(self, target, op, ...) end")

    def asks(op, sender, payload, in_group=False):
        spencer.lua("Greenfields.gateSent = {}; local R = Greenfields.Roster; local ig = R.InGroup; "
                    "if %s then R.InGroup = function() return true end end; "
                    "Greenfields.Comm.handlers.%s.fn(%s, %r, 'WHISPER'); R.InGroup = ig" % (("true" if in_group else "false"), op, payload, sender))
        return spencer.eval_json("Greenfields.gateSent")

    code = spencer.eval_json("Greenfields.Store.defs.profile.code")
    sq = "{ c = { '%s' } }" % code
    sg = "{ c = '%s', i = { 'Spencer' } }" % code
    sx = "{ c = '%s', x = {} }" % code
    for op, payload in (("SQ", sq), ("SG", sg), ("SX", sx)):
        check("%s from a stranger: nothing back" % op, not asks(op, "Randy", payload))
        check("%s from a stranger in my party: nothing back" % op, not asks(op, "Randy", payload, True))
        check("%s from a guildie: answered" % op, len(asks(op, "Shazza", payload)) > 0)
    spencer.lua("Greenfields.Comm.Whisper = Greenfields.gateRealWhisper")
    check("refusals show in the doctor's list", spencer.eval_json("(Greenfields.Store.rejected.Randy or 0) >= 6") is True)

    # --- only guildies get listened to ------------------------------------------------
    # someone with an edited copy, in a party with Spencer, forging a config doc "by" the GM
    def forged(c, sender, channel, officer_rank=9):
        c.lua("local S = Greenfields.Serialize; local G = Greenfields; "
              "local text = '1r' .. S.Encode({ 'SU', { c = G.Store.defs.config.code, l = { { 'guild', 99999999999, 'Spencer', GetServerTime(), "
              "{ officerRank = %d } } } }, 1 }); Greenfields.gateText = text" % officer_rank)
        text = c.eval_json("Greenfields.gateText")
        c.Game.DeliverAddon("GRNFLDS", text, channel, sender, "", False)
        sim.advance(0.1)

    def rank(c):
        return c.eval_json("Greenfields.Roster:Config().officerRank")

    def ignored(c, who):
        return c.eval_json("Greenfields.Comm.ignored.%s or 0" % who)

    before = rank(shazza)
    forged(shazza, "Randy-Yojamba", "PARTY")
    check("stranger in a party can't forge guild data", rank(shazza) == before, rank(shazza))
    check("and it's counted for the doctor", ignored(shazza, "Randy") == 1, ignored(shazza, "Randy"))
    forged(shazza, "Randy-Yojamba", "WHISPER")
    check("nor by whisper", rank(shazza) == before and ignored(shazza, "Randy") == 2, rank(shazza))
    hello = ("local S = Greenfields.Serialize; Greenfields.gateText = '1r' .. S.Encode({ 'HI', { v = '9.9.9', p = 1 }, 1 })")
    shazza.lua(hello)
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "WHISPER", "Randy-Yojamba", "", False)
    sim.advance(5)
    check("nor fake an update nag", shazza.eval_json("Greenfields.Update:Newest() == nil") is True)
    n = shazza.eval_json("Greenfields.Comm.stats.recv")
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Bazza-" + REALM, "", False)
    sim.advance(0.1)
    check("guildies are heard on the raid channel", shazza.eval_json("Greenfields.Comm.stats.recv") == n + 1)
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Shazza-" + REALM, "", False)
    sim.advance(0.1)
    check("and so is your own echo", ignored(shazza, "Shazza") == 0)
    # Bazza's row drops out of the roster mid-raid, the way hidden fields would drop it
    shazza.lua("local R = Greenfields.Roster; local get = R.IsMember; R.IsMember = function() return false end; Greenfields.gateIsMember = get")
    n = shazza.eval_json("Greenfields.Comm.stats.recv")
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Bazza-" + REALM, "", False)
    sim.advance(0.1)
    check("a guildie whose roster row went missing is still heard", shazza.eval_json("Greenfields.Comm.stats.recv") == n + 1)
    shazza.lua("Greenfields.Roster.IsMember = Greenfields.gateIsMember")
    # before the whole roster's been read, or before launch, the rule doesn't apply
    shazza.lua("local R = Greenfields.Roster; local c = R.ReadAll; R.ReadAll = function() return false end; Greenfields.gateReadAll = c")
    n = ignored(shazza, "Randy")
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Randy-Yojamba", "", False)
    sim.advance(0.1)
    check("roster not read yet: nobody's turned away", ignored(shazza, "Randy") == n)
    shazza.lua("Greenfields.Roster.ReadAll = Greenfields.gateReadAll")
    n = ignored(shazza, "Randy")
    shazza.MOCK.SetClock(1793833200 - 1, sim.uptime)
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Randy-Yojamba", "", False)
    check("the second before launch: nobody's turned away", ignored(shazza, "Randy") == n)
    shazza.MOCK.SetClock(1793833200, sim.uptime)
    shazza.Game.DeliverAddon("GRNFLDS", shazza.eval_json("Greenfields.gateText"), "RAID", "Randy-Yojamba", "", False)
    check("the second it's live: they are", ignored(shazza, "Randy") == n + 1)
    sim.advance(1)

    # a first scan that can't read every row: nobody can be ruled out yet
    mick.Game.HideRosterRow("Spencer", True)
    mick.MOCK.SetClock(int(sim.epoch), sim.uptime)
    sim.login(mick)
    sim.advance(5)
    check("partial roster: read some, not all", mick.eval_json("Greenfields.Roster:Count() > 0 and not Greenfields.Roster:ReadAll()") is True)
    mick.lua(hello)
    text = mick.eval_json("Greenfields.gateText")
    n = mick.eval_json("Greenfields.Comm.stats.recv")
    mick.Game.DeliverAddon("GRNFLDS", text, "RAID", "Spencer-" + REALM, "", False)
    check("partial roster: the guildie whose row's hidden is heard", mick.eval_json("Greenfields.Comm.stats.recv") == n + 1 and ignored(mick, "Spencer") == 0)
    mick.Game.DeliverAddon("GRNFLDS", text, "RAID", "Randy-Yojamba", "", False)
    check("partial roster: nobody's ruled out yet", ignored(mick, "Randy") == 0)
    mick.Game.HideRosterRow("Spencer", False)
    mick.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(1)
    mick.Game.DeliverAddon("GRNFLDS", text, "RAID", "Randy-Yojamba", "", False)
    check("full roster: now strangers are turned away", mick.eval_json("Greenfields.Roster:ReadAll()") is True and ignored(mick, "Randy") == 1)
    mick.Game.HideRosterRow("Spencer", True)
    mick.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(1)
    n = mick.eval_json("Greenfields.Comm.stats.recv")
    mick.Game.DeliverAddon("GRNFLDS", text, "RAID", "Spencer-" + REALM, "", False)
    check("a row hidden after a full read is still heard", mick.eval_json("Greenfields.Comm.stats.recv") == n + 1)
    check("and the doctor can count it", mick.eval_json("Greenfields.Roster:HiddenRows()") == 1)
    mick.Game.HideRosterRow("Spencer", False)

    # asked for data before the roster was in: the answers were refused, so it has to ask again
    wayne.Game.SetSecret("roster", True)
    wayne.MOCK.SetClock(int(sim.epoch), sim.uptime)
    sim.login(wayne)
    sim.advance(3)
    spencer.lua("Greenfields.Store:SyncNow()")
    sim.advance(60)
    check("blind: only what's been broadcast has come through", wayne.eval_json("Greenfields.Roster:Count() == 0 and Greenfields.Store:Count('profile') <= 3") is True,
          wayne.eval_json("Greenfields.Store:Count('profile')"))
    wayne.Game.SetSecret("roster", False)
    wayne.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(25)
    check("blind: catches up as soon as the roster's in", wayne.eval_json("Greenfields.Store:Count('profile')") >= 6, wayne.eval_json("Greenfields.Store:Count('profile')"))

    # --- leaving test mode, from outside the guild --------------------------------------
    trish.Game.SetGuild("Gooner Gang")
    trish.lua("Greenfields.Gate:Check()")
    trish.lua("Greenfields.gateFlips = 0; Greenfields:On('GF_GATE_CHANGED', function(shut) if not shut then Greenfields.gateFlips = Greenfields.gateFlips + 1 end end)")
    n = prints(trish, "Residents only")
    slash(trish, "gate test")
    slash(trish, "gate test")
    check("outsider ending a test: it never opens along the way", trish.eval_json("Greenfields.gateFlips") == 0, trish.eval_json("Greenfields.gateFlips"))
    check("outsider ending a test: still shut, real reason back", why(trish) == "other" and not main_up(trish) and gate_up(trish), why(trish))
    check("outsider ending a test: the test note's gone", "gate test" not in str(trish.eval_json("GreenfieldsGate.note:GetText()")))
    check("outsider ending a test: no second residents-only line", prints(trish, "Residents only") == n)
    trish.lua("GreenfieldsGate:Hide()")
    trish.Game.SetGuild(None)
    sim.advance(36)
    trish.lua("Greenfields.gateFlips = 0")
    slash(trish, "gate test")
    slash(trish, "gate test")
    check("no guild ending a test: same again", trish.eval_json("Greenfields.gateFlips") == 0 and why(trish) == "noguild" and gate_up(trish), why(trish))
    check("no guild ending a test: test note gone", "gate test" not in str(trish.eval_json("GreenfieldsGate.note:GetText()")))

    # invited while the test's on: leaving it is a normal welcome
    n = prints(trish, "You're on the street")
    sent = stats(trish)["sent"]
    slash(trish, "gate test")
    trish.Game.SetGuild("Greenfields")
    trish.fire("PLAYER_GUILD_UPDATE", "player")
    check("invite during a test: the test holds", why(trish) == "noguild", why(trish))
    slash(trish, "gate test")
    check("invite during a test: open once it's over", why(trish) is None and main_up(trish), why(trish))
    check("invite during a test: told they're in", prints(trish, "You're on the street") == n + 1)
    sim.advance(0.5)
    check("invite during a test: and the sign", toast_up(trish))
    sim.advance(25)
    check("invite during a test: hello and sync go out", stats(trish)["sent"] > sent)
    trish.lua("Greenfields.UI:HideMain()")

    # a guildie ending a test when the guild's name can't be read just then: nothing to report
    spencer.Game.SetGuild("Greenfields", True)
    n = prints(spencer, "Residents only")
    slash(spencer, "gate test")
    sim.advance(6)
    slash(spencer, "gate test")
    check("guildie ending a test, name unreadable: straight back open", why(spencer) is None, why(spencer))
    sim.advance(6)
    check("and no false residents-only line", prints(spencer, "Residents only") == n and prints(spencer, "You're on the street") == 0)
    spencer.Game.SetGuild("Greenfields")
    spencer.lua("Greenfields.Gate:Check(); Greenfields.UI:HideMain()")
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_whispers(res):
    """Whispers the way the real client does them: the full name gets there, a bare first name or someone
    who's gone gets the 'No player named' line, and catching up on sync really runs over them. On its own
    clients, because it bounces whispers on purpose, so it checks for its own Lua errors."""
    sc = res.scenario("whispers")
    t0 = time.time()
    sim = Sim(3, "whispers")
    spencer, bazza, shazza = sim.clients

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("whispers: %s (got %r)" % (name, got))

    def heard(c, sender):
        return c.eval_json("(Greenfields.Comm.peers.%s or {}).version" % sender) == "7.7.7"

    def lines(c):
        return [str(l) for l in c.jsonv(c.G.Greenfields.sysLines)]

    def whisper(c, target):
        c.lua("Greenfields.API.SendAddon('GRNFLDS', Greenfields.helloText, 'WHISPER', %s)" % to_lua(target))
        sim.advance(0.2)

    # --- catching up: someone who logs in late pulls what they missed over whispers -----
    sim.login(spencer)
    sim.login(bazza)
    sim.advance(60)
    sim.login(shazza)
    sim.advance(120)
    for op in ("SQ", "SX", "SG"):
        check("catching up: %s arrives" % op, sim.whispered.get(op, 0) > 0, sim.whispered)
    check("catching up: the data got there", shazza.eval_json("Greenfields.Store:Get('profile', 'Spencer') ~= nil") is True)
    check("catching up: both ways", spencer.eval_json("Greenfields.Store:Get('profile', 'Shazza') ~= nil") is True)
    # every whisper the addon sends itself has to be one the real client would deliver
    check("nothing bounced in a normal sync", not sim.bounced, sim.bounced)
    check("a hello gets answered over a whisper", sim.whispered.get("HI", 0) > 0, sim.whispered)
    check("so someone new learns who has the addon without waiting on the half-hourly hello",
          shazza.eval_json("Greenfields.Comm.peers.Spencer.version ~= nil and Greenfields.Comm.peers.Bazza.version ~= nil") is True)

    # --- what the server does with a target ----------------------------------------------
    for c in sim.clients:
        c.lua("local G = Greenfields; G.sysLines = {}; G:RegisterEvent('CHAT_MSG_SYSTEM', function(_, m) table.insert(G.sysLines, m) end); "
              "G.helloText = '1r' .. G.Serialize.Encode({ 'HI', { v = '7.7.7', p = 1, r = 1 }, 1 })")
    sim.bare_on_purpose = True
    whisper(spencer, "Bazza")
    sim.bare_on_purpose = False
    sim.advance(0.2)
    check("a bare first name doesn't arrive", not heard(bazza, "Spencer"))
    check("a bare first name bounces", "No player named 'Bazza' is currently playing." in lines(spencer), lines(spencer))
    whisper(spencer, "Bazza Greenfield")
    sim.advance(0.2)
    check("the full name arrives", heard(bazza, "Spencer"))
    check("and doesn't bounce", len(lines(spencer)) == 1, lines(spencer))
    whisper(spencer, "Davo Greenfield")
    sim.advance(0.2)
    check("someone online without the addon doesn't bounce", len(lines(spencer)) == 1, lines(spencer))
    whisper(spencer, "Nobody Greenfield")
    sim.advance(0.2)
    check("someone who doesn't exist bounces", "No player named 'Nobody Greenfield' is currently playing." in lines(spencer), lines(spencer))
    shazza.online = False
    whisper(spencer, "Shazza Greenfield")
    sim.advance(0.2)
    shazza.online = True
    check("someone who's logged off bounces", "No player named 'Shazza Greenfield' is currently playing." in lines(spencer), lines(spencer))

    # the same for whispers typed out as chat
    bazza.lua("local G = Greenfields; G.tells = {}; G:RegisterEvent('CHAT_MSG_WHISPER', function(_, m) table.insert(G.tells, m) end)")
    sim.bare_on_purpose = True
    spencer.lua_hw("C_ChatInfo.SendChatMessage('oi', 'WHISPER', nil, 'Bazza')")
    sim.advance(0.2)
    sim.bare_on_purpose = False
    check("chat to a bare name doesn't arrive", bazza.eval_json("#Greenfields.tells") == 0)
    check("chat to a bare name bounces", lines(spencer).count("No player named 'Bazza' is currently playing.") == 2, lines(spencer))
    spencer.lua_hw("Greenfields.API.SendChat('oi', 'WHISPER', 'Bazza')")
    sim.advance(0.2)
    check("the addon's own chat whispers use the full name", bazza.eval_json("#Greenfields.tells") == 1)

    # --- the addon's side of it ---------------------------------------------------------
    n = len(sim.bounced)
    spencer.lua("Greenfields.Comm:Whisper('Bazza', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 })")
    sim.advance(0.5)
    check("Comm:Whisper sends the full name", len(sim.bounced) == n, sim.bounced[n:])
    # the chat frame hides the bounce for a name we just whispered, and nothing else
    spencer.lua("Greenfields.Comm:NoteWhisper('Bazza Greenfield')")
    filt = spencer.MOCK.chatFilters.CHAT_MSG_SYSTEM[1]
    check("a bounce from our own whisper is hidden", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Bazza Greenfield' is currently playing.") is True)
    check("anyone else's isn't", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Gary' is currently playing.") is False
          and filt(None, "CHAT_MSG_SYSTEM", "Bazza has come online.") is False)
    spencer.lua("Greenfields.Comm:NoteWhisper('Kaghul Doomskull')")
    check("bounce filter: the line with the full name is hidden", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Kaghul Doomskull' is currently playing.") is True)
    check("bounce filter: so is the line with just the first name", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Kaghul' is currently playing.") is True)
    check("bounce filter: the surname on its own isn't ours", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Doomskull' is currently playing.") is False)
    spencer.lua("Greenfields.Comm:NoteWhisper('Trish Harbour-Realm')")
    check("bounce filter: a realm on what we sent still hides the name without it",
          filt(None, "CHAT_MSG_SYSTEM", "No player named 'Trish Harbour' is currently playing.") is True
          and filt(None, "CHAT_MSG_SYSTEM", "No player named 'Trish' is currently playing.") is True)
    sim.advance(16)
    check("bounce filter: both forms wear off", filt(None, "CHAT_MSG_SYSTEM", "No player named 'Kaghul Doomskull' is currently playing.") is False
          and filt(None, "CHAT_MSG_SYSTEM", "No player named 'Kaghul' is currently playing.") is False)
    # someone the roster can't name in full yet: a bare name would only bounce, so it isn't sent
    n = len(sim.bounced)
    got = spencer.eval_json("Greenfields.Comm:Whisper('Stranger', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 })")
    sim.advance(0.5)
    check("no full name known: nothing sent", got is False and len(sim.bounced) == n, [got, sim.bounced[n:]])

    # --- how many answer a hello -----------------------------------------------------------
    # a watch on Comm:Whisper that still really calls it
    bazza.lua("local C = Greenfields.Comm; C.ownWhisper = C.Whisper; C.tried = {}; "
              "C.Whisper = function(self, target, op, p, prio) "
              "local ok = C.ownWhisper(self, target, op, p, prio) "
              "table.insert(C.tried, { target = target, op = op, r = p and p.r, sent = ok and true or false }) return ok end")

    def hellos(users, n, payload="{ v = '1.0.0', p = 1 }", channel="GUILD"):
        bazza.lua("local G = Greenfields; G.Comm.tried = {}; G.Comm.ownUsers = G.Comm.OnlineUsers; "
                  "G.Comm.OnlineUsers = function() return %d end; "
                  "for i = 1, %d do G.Comm.handlers.HI.fn(%s, 'Spencer', '%s') end; "
                  "G.Comm.OnlineUsers = G.Comm.ownUsers" % (users, n, payload, channel))
        sim.advance(8)
        return bazza.eval_json("Greenfields.Comm.tried")

    tried = hellos(20, 50)
    check("20 addon users online: everyone answers every hello", len(tried) == 50 and all(t["op"] == "HI" and t["r"] == 1 for t in tried), len(tried))
    tried = hellos(3, 50)
    check("a small guild: everyone answers every hello", len(tried) == 50, len(tried))
    tried = hellos(40, 400)
    check("40 addon users online: about 3 in 39 answer", 12 <= len(tried) <= 55, len(tried))
    tried = hellos(21, 400)
    check("just over the line: about 3 in 20 answer", 30 <= len(tried) <= 95, len(tried))
    check("an answer doesn't get answered", not hellos(3, 5, "{ v = '1.0.0', p = 1, r = 1 }"))
    check("a whispered hello doesn't get answered", not hellos(3, 5, channel="WHISPER"))
    # launch morning: 40 online, only a few with the addon. It's the addon users that get counted
    bazza.lua("local R = Greenfields.Roster; R.ownOnline = R.OnlineCount; R.OnlineCount = function() return 40 end; "
              "R.ownAll = R.All; R.All = function() local t = {} for i = 1, 40 do t['Extra' .. i] = { online = true } end "
              "for i = 1, 10 do Greenfields.Comm.peers['Extra' .. i] = { version = '1.0.0' } end "
              "t.Gone = { online = false }; Greenfields.Comm.peers.Gone = { version = '1.0.0' } return t end")
    check("the count is online people with the addon, nobody else", bazza.eval_json("Greenfields.Comm:OnlineUsers()") == 10,
          bazza.eval_json("Greenfields.Comm:OnlineUsers()"))
    bazza.lua("local G = Greenfields; G.Comm.tried = {}; for i = 1, 50 do G.Comm.handlers.HI.fn({ v = '1.0.0', p = 1 }, 'Spencer', 'GUILD') end")
    sim.advance(8)
    tried = bazza.eval_json("Greenfields.Comm.tried")
    check("40 online, 10 with the addon: everyone answers every hello", len(tried) == 50, len(tried))
    bazza.lua("local R, C = Greenfields.Roster, Greenfields.Comm; R.OnlineCount = R.ownOnline; R.All = R.ownAll; R.ownOnline = nil; R.ownAll = nil; "
              "for i = 1, 10 do C.peers['Extra' .. i] = nil end; C.peers.Gone = nil")

    # a hello from someone who isn't on our roster yet: nothing to whisper, so it tries once more
    def roster_changed(c):
        c.fire("GUILD_ROSTER_UPDATE", False)
        sim.advance(1)

    bazza.Game.RemoveMember("Davo", None)
    roster_changed(bazza)
    bazza.lua("local G = Greenfields; G.Comm.tried = {}; G.Comm.handlers.HI.fn({ v = '1.0.0', p = 1 }, 'Davo', 'GUILD')")
    sim.advance(8)
    tried = bazza.eval_json("Greenfields.Comm.tried")
    check("a hello from someone not on the roster: can't answer yet", len(tried) == 1 and tried[0]["sent"] is False, tried)
    bazza.Game.AddMember("Davo", None, 2, True)
    roster_changed(bazza)
    sim.advance(21)
    tried = bazza.eval_json("Greenfields.Comm.tried")
    check("and answers once they're on it", len(tried) == 2 and tried[1]["sent"] is True, tried)
    sim.advance(30)
    check("and only tries the once", len(bazza.eval_json("Greenfields.Comm.tried")) == 2)
    bazza.lua("local G = Greenfields; G.Comm.tried = {}; G.Comm.handlers.HI.fn({ v = '1.0.0', p = 1 }, 'Stranger', 'GUILD')")
    sim.advance(90)
    tried = bazza.eval_json("Greenfields.Comm.tried")
    check("someone who never turns up gets two tries and nothing sent", len(tried) == 2 and not tried[0]["sent"] and not tried[1]["sent"], tried)
    bazza.lua("local C = Greenfields.Comm; C.Whisper = C.ownWhisper; C.ownWhisper = nil")

    # --- invites use the full name ---------------------------------------------------------------
    n = len(sim.invites)
    spencer.lua_hw("Greenfields.API.Invite('Bazza')")
    sim.advance(0.5)
    check("an invite goes to the full name", [i["target"] for i in sim.invites[n:]] == ["Bazza Greenfield"], sim.invites[n:])
    spencer.lua("Greenfields.gateShut = true")
    got = spencer.lua_hw("return Greenfields.API.Invite('Bazza') and true or false")
    spencer.lua("Greenfields.gateShut = nil")
    sim.advance(0.5)
    check("no invites with the gate shut", len(sim.invites) == n + 1, sim.invites[n:])

    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])

    # --- a roster that hasn't caught up ---------------------------------------------------------
    # Sim.login tells everyone straight away, and nothing says the real client does. The rows here stay
    # offline, so a hello or a digest is the only sign the newcomer's turned up.
    stale = Sim(3, "stale roster")
    first, second, late = stale.clients
    stale.login(first)
    stale.login(second)
    stale.advance(60)
    for c in (first, second):
        c.Game.SetMemberOnline(late.name, False)
        c.fire("GUILD_ROSTER_UPDATE", False)
    stale.advance(2)
    check("stale roster: nobody whispers someone offline they haven't heard from",
          first.eval_json("Greenfields.Comm:Whisper('Shazza', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 })") is False)
    stale.login(late)
    for c in (first, second):
        c.Game.SetMemberOnline(late.name, False)
    stale.advance(25)
    check("stale roster: the rows really do say offline", first.eval_json("Greenfields.Roster:IsOnline('Shazza')") is False
          and second.eval_json("Greenfields.Roster:IsOnline('Shazza')") is False)
    check("stale roster: the hello still gets answered", stale.whispered.get("HI", 0) >= 2, stale.whispered)
    check("stale roster: the newcomer learns who has the addon",
          late.eval_json("Greenfields.Comm.peers.Spencer.version ~= nil and Greenfields.Comm.peers.Bazza.version ~= nil") is True)
    senders = late.eval_json("Greenfields.Comm.senders")
    check("stale roster: the doctor can see the whisper came in", "WHISPER" in (senders.get("Spencer-Arugal") or {}).get("channel", ""), senders)
    stale.advance(35)
    for op in ("SQ", "SX"):
        check("stale roster: catching up still runs: %s" % op, stale.whispered.get(op, 0) > 0, stale.whispered)
    second.lua("Greenfields.Comm.senders = {}")
    first.lua("Greenfields.Comm:Guild('HI', { v = Greenfields.VERSION, p = 1, r = 1 }, 'ALERT')")
    stale.advance(1)
    first.lua("Greenfields.Comm:Whisper('Bazza', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 }, 'ALERT')")
    stale.advance(1)
    senders = second.eval_json("Greenfields.Comm.senders")
    check("stale roster: a whisper from someone heard on the guild channel shows too",
          (senders.get("Spencer-Arugal") or {}).get("channel") == "GUILD+WHISPER", senders)
    check("stale roster: the data got there", late.eval_json("Greenfields.Store:Get('profile', 'Spencer') ~= nil") is True)
    check("stale roster: nothing bounced", not stale.bounced, stale.bounced)
    first.lua("Greenfields.Comm.peers.Shazza.seen = Greenfields.API.ServerTime() - 61")
    check("stale roster: not heard from in a minute, the row wins again",
          first.eval_json("Greenfields.Comm:Whisper('Shazza', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 })") is False)
    for c in stale.clients:
        rep = collect_client_report(c)
        check("stale roster: no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])

    # --- a guild-switcher: read another guild's roster, leave, join ours, no /reload ----------
    switch = Sim(2, "whispers-switcher")
    mover = switch.clients[1]
    mover.Game.SetGuild("Gooner Gang")
    mover.Game.AddMember("Oldmate", "Gooner", 3, False)
    switch.login(mover)
    switch.advance(10)
    mover.Game.HideRosterRow("Davo", True)
    mover.fire("GUILD_ROSTER_UPDATE", False)
    switch.advance(1)
    check("guild-switcher: the old guild's been read in full",
          mover.eval_json("Greenfields.Roster:ReadAll() and Greenfields.Roster:WasMember('Oldmate') and Greenfields.Roster:HiddenRows() == 1") is True)
    mover.Game.HideRosterRow("Davo", False)
    mover.lua("Greenfields.realIsInGuild = IsInGuild; IsInGuild = function() return MOCK.Secret(false) end")
    mover.fire("GUILD_ROSTER_UPDATE", False)
    switch.advance(2)
    check("guild-switcher: a no-guild we can't read keeps the roster", mover.eval_json("Greenfields.Roster:Count() > 0 and Greenfields.Roster:ReadAll()") is True)
    mover.lua("IsInGuild = Greenfields.realIsInGuild; Greenfields.realIsInGuild = nil")
    mover.Game.SetGuild(None)
    mover.fire("PLAYER_GUILD_UPDATE", "player")
    switch.advance(2)
    check("guild-switcher: leaving forgets the roster was read", mover.eval_json("Greenfields.Roster:ReadAll()") is False)
    check("guild-switcher: and who was on it", mover.eval_json("Greenfields.Roster:WasMember('Oldmate')") is False)
    check("guild-switcher: and the hidden row count", mover.eval_json("Greenfields.Roster:HiddenRows()") == 0)
    mover.Game.SetGuild("Greenfields")
    mover.Game.RemoveMember("Oldmate", "Gooner")
    mover.Game.AddMember("Newmate", "Greenfield", 3, True)
    mover.fire("PLAYER_GUILD_UPDATE", "player")     # the scan's still on its way
    check("guild-switcher: the gate's open and the roster isn't read yet",
          mover.eval_json("not Greenfields.gateShut and Greenfields.Roster:Count() == 0") is True)
    mover.lua("Greenfields.gateText = '1r' .. Greenfields.Serialize.Encode({ 'HI', { v = Greenfields.VERSION, p = 1, r = 1 }, 1 })")
    text = mover.eval_json("Greenfields.gateText")
    n = mover.eval_json("Greenfields.Comm.stats.recv")
    mover.Game.DeliverAddon("GRNFLDS", text, "WHISPER", "Newmate-" + REALM, "", False)
    check("guild-switcher: a whispered hello reply is heard before the first new scan",
          mover.eval_json("Greenfields.Comm.stats.recv") == n + 1 and mover.eval_json("Greenfields.Comm.ignored.Newmate or 0") == 0,
          mover.eval_json("Greenfields.Comm.ignored"))
    switch.advance(3)
    mover.Game.DeliverAddon("GRNFLDS", text, "WHISPER", "Randy-Yojamba", "", False)
    check("guild-switcher: once the new roster's read, strangers are turned away again",
          mover.eval_json("Greenfields.Roster:ReadAll()") is True and mover.eval_json("Greenfields.Comm.ignored.Randy or 0") == 1)
    rep = collect_client_report(mover)
    check("guild-switcher: no Lua errors", not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_clash(res):
    """Two guildies with one first name (Core/Roster.lua). Blizzard lets first names repeat and keys are
    first names, so the addon can't tell them apart: nobody on that name gets rights, a whisper or an
    invite, and everyone else carries on as normal. Only the GM's side can be a real client here: the
    sim's clients go by first name, so the namesake is a roster row, and their sends are Spencer's."""
    sc = res.scenario("clash")
    t0 = time.time()
    sim = Sim(3, "clash")
    spencer, bazza, shazza = sim.clients

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("clash: %s (got %r)" % (name, got))

    def roster(*clients):
        for c in clients:
            if c.online:
                c.fire("GUILD_ROSTER_UPDATE", False)
        sim.advance(1)

    def add(name, surname, rank, online=True):
        for c in sim.clients:
            c.Game.AddMember(name, surname, rank, online)
        roster(*sim.clients)

    def remove(name, surname):
        for c in sim.clients:
            c.Game.RemoveMember(name, surname)
        roster(*sim.clients)

    def prints(c, text):
        return sum(1 for l in c.jsonv(c.MOCK.printLog) if text in str(l))

    def doctor_line(c):
        c.MOCK.HardwareCall("/gf doctor", c.G.SlashCmdList.GREENFIELDS, "doctor")
        sim.advance(0.2)
        return next(str(l) for l in c.eval_json("GreenfieldsDB.doctor.lines") if str(l).startswith("Repeated first names"))

    def motd(c):
        return c.eval_json("Greenfields.Roster:Config().motd")

    def is_gm(c, key="Spencer"):
        return c.eval_json("Greenfields.Roster:IsGM('%s')" % key)

    # the guild lock is live for all of this, so hears() and the gate are really being asked
    for c in sim.clients:
        c.lua("Greenfields.Gate.IsLive = function() return true end")
    sim.login(spencer)
    sim.login(bazza)
    sim.advance(60)
    count, online = bazza.eval_json("Greenfields.Roster:Count()"), bazza.eval_json("Greenfields.Roster:OnlineCount()")

    # --- nobody's sharing yet: the GM's edits go through ----------------------------------------
    check("no clash: the GM's the GM", is_gm(bazza) is True and is_gm(spencer) is True)
    check("no clash: nothing flagged", bazza.eval_json("Greenfields.Roster:Clash('Spencer')") is None)
    check("no clash: the doctor says none", "Repeated first names: none in" in doctor_line(bazza))
    check("no clash: nobody told", prints(spencer, "answer to") == 0)
    check("the GM's edit is allowed", spencer.eval_json("Greenfields.Store:Put('config', 'guild', { motd = 'before' })") is True)
    sim.advance(5)
    check("the GM's edit lands", motd(bazza) == "before", motd(bazza))

    # --- a recruit with the GM's first name, while Shazza's offline --------------------------------
    joined = "Greenfields:On('GF_MEMBER_JOINED', function(k) Greenfields.movers[#Greenfields.movers + 1] = 'in ' .. k end); " \
             "Greenfields:On('GF_MEMBER_LEFT', function(k) Greenfields.movers[#Greenfields.movers + 1] = 'out ' .. k end); Greenfields.movers = {}"
    bazza.lua(joined)
    add("Spencer", "Smith", 4)
    names = ["Spencer Greenfield", "Spencer Smith"]
    check("the clash is seen", bazza.eval_json("Greenfields.Roster:Clash('Spencer')") == names, bazza.eval_json("Greenfields.Roster:Clash('Spencer')"))
    check("and by the namesake's own client", spencer.eval_json("Greenfields.Roster:Clash('Spencer')") == names)
    check("the roster counts them as two people", bazza.eval_json("Greenfields.Roster:Count()") == count + 1)
    check("and both online", bazza.eval_json("Greenfields.Roster:OnlineCount()") == online + 1)
    check("nobody's mistaken for a new face", bazza.eval_json("#Greenfields.movers") == 0, bazza.eval_json("Greenfields.movers"))
    for c, who in ((bazza, "someone else's client"), (spencer, "their own client")):
        check("no GM rights on " + who, is_gm(c) is False)
        check("no officer rights on " + who, c.eval_json("Greenfields.Roster:IsOfficer('Spencer')") is False)
        check("no rank on " + who, c.eval_json("Greenfields.Roster:RankIndex('Spencer')") == 99)
    check("no raid tool rights", bazza.eval_json("Greenfields.Roster:CanManage('Spencer')") is False)
    sim.set_group("party", ["Spencer", "Bazza"], "Spencer")
    sim.advance(1)
    check("not even for leading the group", bazza.eval_json("Greenfields.Roster:CanManage('Spencer')") is False)
    check("someone else leading a group still counts", spencer.eval_json("Greenfields.Roster:CanManage('Bazza')") is True)
    sim.clear_group()
    sim.advance(1)
    check("someone else's rights are untouched", bazza.eval_json("Greenfields.Roster:IsOfficer('Bazza')") is True and is_gm(bazza, "Bazza") is False)

    # the GM is told, once, and nobody else
    check("the GM gets told", prints(spencer, "2 residents answer to Spencer (Spencer Greenfield, Spencer Smith)") == 1)
    check("nobody else does", prints(bazza, "answer to") == 0)
    roster(spencer)
    roster(spencer)
    check("once, however many scans", prints(spencer, "answer to") == 1)
    check("the doctor warns", "Spencer x2 (Spencer Greenfield, Spencer Smith)" in doctor_line(bazza) and "WARNING" in doctor_line(bazza), doctor_line(bazza))

    # the GM edit: refused at home, and refused on everyone else if it's forged
    check("the GM's edit is refused while it's a clash", spencer.eval_json("Greenfields.Store:Put('config', 'guild', { motd = 'during' })") is False)
    forged = "'1r' .. Greenfields.Serialize.Encode({ 'SU', { c = 'cf', l = { { 'guild', 2000000000, 'Spencer', 1, { motd = 'forged' } } } }, 1 })"
    spencer.lua("Greenfields.API.SendAddon('GRNFLDS', %s, 'GUILD')" % forged)
    sim.advance(1)
    check("a namesake's edit doesn't land on anyone", motd(bazza) == "before", motd(bazza))

    # --- no whispers, no invites ---------------------------------------------------------------------
    n, b, w = len(sim.invites), len(sim.bounced), sim.whispered.get("HI", 0)
    check("no addon whisper", bazza.eval_json("Greenfields.Comm:Whisper('Spencer', 'HI', { v = Greenfields.VERSION, p = 1, r = 1 })") is False)
    check("no whisper name", bazza.eval_json("Greenfields.API.WhisperName('Spencer')") is None)
    bazza.lua_hw("Greenfields.chatWent = { Greenfields.API.SendChat('oi', 'WHISPER', 'Spencer') }")
    check("no chat whisper", bazza.eval_json("Greenfields.chatWent") == [False, "clash"], bazza.eval_json("Greenfields.chatWent"))
    bazza.lua_hw("Greenfields.inviteWent = { Greenfields.API.Invite('Spencer') }")
    check("no invite", bazza.eval_json("Greenfields.inviteWent") == [False, "clash"], bazza.eval_json("Greenfields.inviteWent"))
    bazza.lua_hw("Greenfields.UI:Whisper('Spencer')")
    check("a Whisper button says why", prints(bazza, "won't guess") == 1)
    sim.advance(1)
    check("none of it reached anyone", len(sim.invites) == n and len(sim.bounced) == b and sim.whispered.get("HI", 0) == w,
          [sim.invites[n:], sim.bounced[b:]])

    # --- everyone else carries on: nobody's locked out, and sync still runs ---------------------------
    for c in (spencer, bazza):
        check("the gate stays open for " + c.name, c.eval_json("Greenfields.Gate:Why()") is None and not c.eval_json("Greenfields.gateShut"))
    check("the name's still a guildie", bazza.eval_json("Greenfields.Roster:IsMember('Spencer')") is True and bazza.eval_json("Greenfields.Roster:WasMember('Spencer')") is True)
    sim.bounced.clear()
    sim.whispered.clear()
    sim.login(shazza)
    sim.advance(120)
    check("the gate opens for someone logging in", shazza.eval_json("Greenfields.Gate:Why()") is None and not shazza.eval_json("Greenfields.gateShut"))
    check("they see the clash from their first scan", shazza.eval_json("Greenfields.Roster:Clash('Spencer')") == names and is_gm(shazza) is False)
    for op in ("SQ", "SX", "SG"):
        check("someone outside the clash still catches up: %s" % op, sim.whispered.get(op, 0) > 0, sim.whispered)
    check("Bazza's data reaches them", shazza.eval_json("Greenfields.Store:Get('profile', 'Bazza') ~= nil") is True)
    check("and the other way", bazza.eval_json("Greenfields.Store:Get('profile', 'Shazza') ~= nil") is True)
    # what the GM wrote before the clash has no rights behind it while it lasts, so someone catching up
    # gets it after: the 'they leave' checks below. Slow, not lost.
    check("the GM's old edit waits for the clash to end", motd(shazza) is None, motd(shazza))
    check("hello answers still go out", sim.whispered.get("HI", 0) > 0, sim.whispered)
    check("nothing bounced", not sim.bounced, sim.bounced)
    # the clash doesn't stop the namesake's guild traffic being heard, or them whispering out
    for c in (bazza, shazza):
        check("nobody's ignored on " + c.name, c.eval_json("next(Greenfields.Comm.ignored) == nil") is True, c.eval_json("Greenfields.Comm.ignored"))
    spencer.lua("Greenfields.Comm:Guild('HI', { v = '8.8.8', p = 1 })")
    sim.advance(1)
    check("the name's still heard", bazza.eval_json("Greenfields.Comm.peers.Spencer.version") == "8.8.8")
    check("the namesake can still whisper out", spencer.eval_json("Greenfields.Comm:Whisper('Bazza', 'HI', { v = '8.8.9', p = 1, r = 1 })") is True)
    sim.advance(1)
    check("and it's heard", bazza.eval_json("Greenfields.Comm.peers.Spencer.version") == "8.8.9")

    # a raid's invite list leaves the name out, and the sign says what really happened
    n = len(sim.invites)
    r = bazza.lua_hw("local ok, ids = Greenfields.Raids:CreateEvent({ title = 'Clash night', instance = 'Hyjal Summit', "
                     "time = GetServerTime() + 600, duration = 10800, srLimit = 2 }, 1) return type(ids) == 'table' and ids[1] or ids")
    id_ = u8(r[1])
    sim.advance(5)
    for c in (spencer, shazza):
        c.lua_hw("Greenfields.Raids:SetSignup(..., 'yes', nil, 'keen as')", id_)
    sim.advance(5)
    got = bazza.eval_json("Greenfields.Raids:InviteCandidates(%s)" % to_lua(id_))
    check("the invite list skips the name", got == ["Shazza"], got)
    bazza.lua_hw("local G = Greenfields; G.UI:ShowPage('raids', ...); "
                 "local own = G.UI.OpenMenu; G.UI.OpenMenu = function(_, _, items) G.menuItems = items end; "
                 "local function find(f) if f.toolsBtn then return f end "
                 "for _, k in ipairs({ f:GetChildren() }) do local r = find(k) if r then return r end end end; "
                 "local page = find(%s); page.toolsBtn:GetScript('OnClick')(page.toolsBtn, 'LeftButton'); G.UI.OpenMenu = own; "
                 "G.ownToast = G.UI.Toast; G.UI.Toast = function(self, o) G.toasted = o; return G.ownToast(self, o) end; "
                 "for _, it in ipairs(G.menuItems or {}) do if it.text and it.text:find('Invite the signed', 1, true) then it.func() end end; "
                 "G.UI.Toast = G.ownToast" % MAIN_FRAME, id_)
    toasted = bazza.eval_json("Greenfields.toasted and Greenfields.toasted.text")
    check("Invite signed says they're sent, not that anyone's in",
          toasted is not None and "1 invite on the way" in str(toasted) and "Nobody's in" in str(toasted), toasted)
    sim.advance(1)
    check("and the one invite goes to the full name", [i["target"] for i in sim.invites[n:]] == ["Shazza Greenfield"], sim.invites[n:])

    # the pages that show ranks and names cope with a row that has neither
    for page, arg in (("roster", None), ("settings", None), ("home", None)):
        spencer.lua("Greenfields.UI:ShowPage(...)", page, arg)
        bazza.lua("Greenfields.UI:ShowPage(...)", page, arg)
        sim.advance(0.5)
    bazza.lua("Greenfields.UI:OpenProfile('Spencer')")
    sim.advance(0.5)
    bazza.lua_hw("local G = Greenfields; G.ownToast = G.UI.Toast; G.toasted = nil; G.UI.Toast = function(self, o) G.toasted = o; return G.ownToast(self, o) end; "
                 "local function find(f) if f.invite and f.whisper then return f end "
                 "for _, k in ipairs({ f:GetChildren() }) do local r = find(k) if r then return r end end end; "
                 "local h = find(%s); h.invite:GetScript('OnClick')(h.invite, 'LeftButton'); G.UI.Toast = G.ownToast" % MAIN_FRAME)
    toasted = bazza.eval_json("Greenfields.toasted and Greenfields.toasted.text")
    check("the Invite button says why, not 'try again in a sec'", toasted is not None and "won't guess" in str(toasted), toasted)

    # --- half the pair goes out of sight: the rights don't come back ---------------------------------
    bazza.Game.HideRosterRow("Spencer Smith", True)
    roster(bazza)
    check("a hidden row: still a clash", bazza.eval_json("Greenfields.Roster:Clash('Spencer')") == names)
    check("a hidden row: still no GM", is_gm(bazza) is False)
    check("a hidden row: the doctor still warns", "from an earlier scan" in doctor_line(bazza) and "WARNING" in doctor_line(bazza), doctor_line(bazza))
    bazza.Game.HideRosterRow("Spencer Smith", False)
    bazza.Game.HideRosterRow("Spencer", True)
    roster(bazza)
    check("the other row hidden: still no GM on what's left", is_gm(bazza) is False and bazza.eval_json("Greenfields.Roster:Clash('Spencer')") == names)
    bazza.Game.HideRosterRow("Spencer", False)
    bazza.lua("local A = Greenfields.API; A.ownMembers = A.GuildMembers; A.GuildMembers = function() local all, h = A.ownMembers(); local out = {} "
              "for _, m in ipairs(all) do if m.name == 'Spencer Greenfield' then out[1] = m end end return out, h end")
    roster(bazza)
    check("a partial roster: still no GM", is_gm(bazza) is False and bazza.eval_json("Greenfields.Roster:Clash('Spencer')") == names)
    bazza.lua("local A = Greenfields.API; A.GuildMembers = A.ownMembers; A.ownMembers = nil")
    roster(bazza)
    check("back to normal: still the clash", is_gm(bazza) is False)

    # the same full name twice is a stutter in the roster, not two people
    bazza.lua("local A = Greenfields.API; A.ownMembers = A.GuildMembers; A.GuildMembers = function() local all, h = A.ownMembers(); "
              "for _, m in ipairs(all) do if m.name == 'Shazza Greenfield' then all[#all + 1] = m; break end end return all, h end")
    roster(bazza)
    check("one name read twice isn't a clash", bazza.eval_json("Greenfields.Roster:Clash('Shazza')") is None)
    check("or two people", bazza.eval_json("Greenfields.Roster:Count()") == count + 1)   # that's Spencer Smith
    check("and the doctor agrees", "Shazza x" not in doctor_line(bazza), doctor_line(bazza))
    bazza.lua("local A = Greenfields.API; A.GuildMembers = A.ownMembers; A.ownMembers = nil")
    roster(bazza)

    # --- the gate's shut: the GM hears about it when it opens, not before ------------------------------
    spencer.lua("Greenfields.gateShut = true")
    spencer.Game.AddMember("Shazza", "Jones", 4, True)
    roster(spencer)
    check("gate shut: the GM's not told", prints(spencer, "answer to Shazza") == 0)
    spencer.lua("Greenfields.gateShut = false")
    roster(spencer)
    check("gate open: now they are", prints(spencer, "answer to Shazza") == 1)
    spencer.Game.RemoveMember("Shazza", "Jones")
    roster(spencer)

    # --- the recruit leaves: the next scan puts it all back --------------------------------------------
    n = len(sim.invites)
    bazza.lua("Greenfields.movers = {}")
    remove("Spencer", "Smith")
    check("they leave: the clash clears", bazza.eval_json("Greenfields.Roster:Clash('Spencer')") is None)
    check("they leave: the GM's the GM again", is_gm(bazza) is True and is_gm(spencer) is True and is_gm(shazza) is True)
    check("they leave: the count's right", bazza.eval_json("Greenfields.Roster:Count()") == count, bazza.eval_json("Greenfields.Roster:Count()"))
    check("they leave: the real one didn't move out", bazza.eval_json("#Greenfields.movers") == 0, bazza.eval_json("Greenfields.movers"))
    check("they leave: the doctor's clear", "Repeated first names: none in" in doctor_line(bazza))
    check("they leave: the GM's edit is allowed again", spencer.eval_json("Greenfields.Store:Put('config', 'guild', { motd = 'after' })") is True)
    sim.advance(5)
    check("they leave: the GM's edit lands", motd(bazza) == "after" and motd(shazza) == "after", [motd(bazza), motd(shazza)])
    check("they leave: whispers are back", bazza.eval_json("Greenfields.API.WhisperName('Spencer')") == "Spencer Greenfield")
    bazza.lua_hw("Greenfields.API.Invite('Spencer')")
    sim.advance(0.5)
    check("they leave: invites are back", [i["target"] for i in sim.invites[n:]] == ["Spencer Greenfield"], sim.invites[n:])
    # and if it happens again the GM hears again
    add("Spencer", "Jones", 4)
    check("another one: the GM's told again", prints(spencer, "answer to Spencer") == 2)
    remove("Spencer", "Jones")

    for inv in sim.invites:
        check("no bare-name invites", " " in inv["target"], inv)
    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_forever(res):
    """Telling Forever from anything else if the client changes on us: the 'Camelot' name is due to be
    renamed. The mock defines every signal, so this loads Core/Compat.lua on its own against made-up
    ones, then runs a whole client with both name checks gone."""
    sc = res.scenario("forever")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("forever: %s (got %r)" % (name, got))

    sim = Sim(3, "forever")
    spencer, bazza = sim.clients[:2]
    src = open(os.path.join(ADDON_DIR, "Core", "Compat.lua"), "rb").read().decode("latin-1")
    probe = spencer.rt.eval("""function(src, pid, camelot, toc, regional, tocFails, tocSecret)
        local fake = { WOW_PROJECT_ID = pid, WOW_PROJECT_CAMELOT = camelot }
        if toc then fake.GetBuildInfo = function() if tocFails then error('nope') end return '1.60.1', '70425', 'Oct 16 2026', toc end end
        if tocSecret then fake.issecretvalue = function(v) return v == toc end end
        if regional ~= nil then fake.RegionalUniqueNamesEnabled = function() return regional end end
        local f = assert(loadstring(src, '=compat'))
        setfenv(f, setmetatable({ _G = fake }, { __index = _G }))
        local ns = {}
        f('Greenfields', ns)
        return ns.API.IsForever(), ns.API.UniqueNames(), ns.API.Key('Kaghul Doomskull')
    end""")
    #       label                                 pid   camelot toc    regional fails  secret forever unique
    for label, pid, camelot, toc, regional, fails, secret, forever, unique in (
        ("the names as they are",                  18,  18,     16001, True,    False, False, True,   True),
        ("Camelot renamed, TOC 16001",             99,  None,   16001, None,    False, False, True,   True),
        ("no project at all, TOC 16002",           None, None,  16002, None,    False, False, True,   True),
        ("bottom of the range",                    99,  None,   16000, None,    False, False, True,   True),
        ("top of the range",                       99,  None,   19999, None,    False, False, True,   True),
        ("just under the range",                   99,  None,   15999, None,    False, False, False,  False),
        ("just over the range",                    99,  None,   20000, None,    False, False, False,  False),
        ("classic era",                            2,   None,   11508, None,    False, False, False,  False),
        ("retail",                                 1,   None,   120000, None,   False, False, False,  False),
        ("no build info at all",                   99,  None,   None,  None,    False, False, False,  False),
        ("build info that throws",                 99,  None,   16001, None,    True,  False, False,  False),
        ("a secret TOC number",                    99,  None,   16001, None,    False, True,  False,  False),
        ("project mismatch, in range",             1,   18,     16001, None,    False, False, True,   True),
        ("regional names alone",                   99,  None,   11508, True,    False, False, False,  True),
    ):
        got = probe(src, pid, camelot, toc, regional, fails, secret)
        got = (got[0], got[1], u8(got[2]))
        key = "Kaghul" if unique else "Kaghul Doomskull"
        check(label, got == (forever, unique, key), got)

    # a whole client with both name checks gone: keys stay bare, so sync and whispers still work
    for c in (spencer, bazza):
        c.lua("WOW_PROJECT_CAMELOT = nil; RegionalUniqueNamesEnabled = nil; WOW_PROJECT_ID = 99")
    sim.login(spencer)
    sim.login(bazza)
    sim.advance(60)
    check("whole client: still Forever", spencer.eval_json("Greenfields.API.IsForever()") is True)
    check("whole client: roster keys have no surnames", spencer.eval_json("Greenfields.Roster:IsMember('Bazza')") is True
          and spencer.eval_json("Greenfields.Roster:IsMember('Bazza Greenfield')") is False)
    check("whole client: data syncs", bazza.eval_json("Greenfields.Store:Get('profile', 'Spencer') ~= nil") is True)
    check("whole client: nothing bounced", not sim.bounced, sim.bounced)

    # the TOC line, and release.py still reading it
    _, meta = read_toc()
    check("the TOC lists both builds", meta.get("Interface") == "16001, 16002", meta.get("Interface"))
    spec = importlib.util.spec_from_file_location("gf_release", os.path.join(ROOT, "tools", "release.py"))
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    check("release.py reads the first build", release.read_toc_interface() == 16001, release.read_toc_interface())
    for c in (spencer, bazza):
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_muster(res):
    """The roster as text for the guild's raid sign-up site (Modules/Muster.lua). The site's reader
    goes by this format line for line, so a change here is a change over there too."""
    sc = res.scenario("muster")
    t0 = time.time()
    sim = Sim(3, "muster")
    spencer, bazza, shazza = sim.clients

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("muster: %s (got %r)" % (name, got))

    def roster_text(c):
        got = c.eval_json("(function() local t, a, b = Greenfields.Muster:RosterText() return { t = t or false, a = a, b = b } end)()")
        return (str(got["t"]) if got["t"] else None), got.get("a"), got.get("b")

    def modal_up(c):
        return c.eval_json("GreenfieldsModal ~= nil and GreenfieldsModal:IsShown() and true or false")

    def modal_text(c):
        return str(c.eval_json("GreenfieldsModal.dialog.edit:GetText()"))

    def slash(c):
        c.MOCK.HardwareCall("/gf muster", c.G.SlashCmdList.GREENFIELDS, "muster")
        sim.advance(0.2)

    def button_shown(c):
        c.lua_hw("Greenfields.UI:OpenMain('roster')")
        sim.advance(0.5)
        return c.eval_json("(function() local p = Greenfields.UI.pages and Greenfields.UI.pages.roster local b = p and p.frame and p.frame.musterBtn "
                           "if not b then return 'missing' end return b:IsShown() and true or false end)()")

    for c in sim.clients:
        sim.login(c)
    sim.advance(60)

    text, read, total = roster_text(spencer)
    lines = (text or "").split("\n")
    chars = [l.split(";", 6) for l in lines if l.startswith("char;")]
    by_key = {c[1]: c for c in chars}
    check("it starts by saying what it is", lines[:1] == ["GREENFIELDS-ROSTER;1"], lines[:1])
    check("the guild, who copied it and when", "guild;Greenfields" in lines and "by;Spencer" in lines
          and any(re.match(r"^at;\d{9,}$", l) for l in lines), lines[1:4])
    check("a line each", len(chars) == 25 and read == 25 and total == 25, (len(chars), read, total))
    check("it ends with the count", lines[-1:] == ["end;25;25"], lines[-1:])
    check("every line has its seven fields", all(len(c) == 7 for c in chars), [c for c in chars if len(c) != 7][:3])
    check("the GM", by_key.get("Spencer") == ["char", "Spencer", "WARRIOR", "60", "0", "", "Spencer Greenfield"], by_key.get("Spencer"))
    check("an alt names its main", by_key.get("Wazza", [None] * 7)[5] == "Davo" and by_key.get("Kezza", [None] * 7)[5] == "Shazza"
          and by_key.get("Bluey", [None] * 7)[5] == "Gazza", [by_key.get(k) for k in ("Wazza", "Kezza", "Bluey")])
    check("a main names nobody", by_key.get("Davo", [None] * 7)[5] == "", by_key.get("Davo"))
    check("the ranks in use, once each", [l for l in lines if l.startswith("rank;")]
          == ["rank;0;Guild Master", "rank;1;Officer", "rank;2;Veteran", "rank;3;Member", "rank;4;Initiate"],
          [l for l in lines if l.startswith("rank;")])
    check("in order, so two copies of one roster match", [c[1] for c in chars] == sorted(c[1] for c in chars))
    check("no notes, zones or colour codes", not any(s in (text or "") for s in ("alt of", "snags", "reliable", "Ironforge", "|c", "|r")))
    check("the same from a member's seat", roster_text(shazza)[0] is not None
          and [l for l in roster_text(shazza)[0].split("\n") if l.startswith("char;")] == [l for l in lines if l.startswith("char;")])

    # the copy box, by slash
    slash(spencer)
    check("/gf muster opens the copy box", modal_up(spencer))
    # the clock's moved on since, so everything but the "at" line
    timeless = lambda t: [l for l in (t or "").split("\n") if not l.startswith("at;")]
    check("with the roster in it", modal_up(spencer) and timeless(modal_text(spencer)) == timeless(text))
    spencer.lua_hw("Greenfields.UI:CloseModal()")
    sim.advance(0.2)

    # the button on Residents is an officer's
    check("the GM gets the button", button_shown(spencer) is True, button_shown(spencer))
    check("an officer gets the button", button_shown(bazza) is True, button_shown(bazza))
    check("a member doesn't", button_shown(shazza) is False, button_shown(shazza))

    # a name with the separator or a line break in it can't shift the fields
    for c in sim.clients:
        c.Game.AddMember("Semi", "Co;lon", 3, True)
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(1)
    text2, read2, total2 = roster_text(spencer)
    semi = [l.split(";", 6) for l in (text2 or "").split("\n") if l.startswith("char;Semi;")]
    check("a ';' in a surname stays in the last field", len(semi) == 1 and len(semi[0]) == 7 and semi[0][6] == "Semi Co;lon" and read2 == 26, semi)

    # a short copy says so: the client says more than could be read
    spencer.lua("local real = GetNumGuildMembers; GetNumGuildMembers = function() local a, b, c = real() return a + 40, b, c end")
    text3, read3, total3 = roster_text(spencer)
    check("a short copy carries both numbers", read3 == 26 and total3 == 66 and (text3 or "").endswith("end;26;66"), (read3, total3))
    slash(spencer)
    said = str(spencer.eval_json("(function() local d = GreenfieldsModal.dialog for _, r in ipairs({ d:GetRegions() }) do "
                                 "if r.GetText and r:GetText() and r:GetText():find('Only', 1, true) then return r:GetText() end end return '' end)()"))
    check("and the box says it's short", "Only 26 of 66" in said, said)
    spencer.lua_hw("Greenfields.UI:CloseModal()")

    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_wanted(res, render_dir):
    """Most Wanted (Modules/Nemesis*.lua): an enemy player kills guildies, the poster goes up on every
    client, the bounty climbs, a guildie collects it, a hand in it counts, revenge counts double, and
    nobody gets put on a poster for walking past a mob that killed you."""
    sc = res.scenario("wanted")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("wanted: %s (got %r)" % (name, got))

    sim = Sim(3, "wanted")
    spencer, bazza, shazza = sim.clients[:3]
    for c in sim.clients:
        c.set_scenario("wanted")
        sim.login(c)
    sim.advance(60)
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

    mine = spencer.eval_json("UnitFactionGroup('player')")
    enemy = "Horde" if mine == "Alliance" else "Alliance"
    for c in sim.clients:
        c.lua("Greenfields.db.settings.wantedAsk = false")

    def stranger(name, **kw):
        rec = {"name": name, "race": "NightElf", "class": "ROGUE", "faction": enemy, "level": 60, "sex": 2,
               "guid": "Player-1-0A11%04X" % (sum(map(ord, name)) % 65536), "guildName": "Darnassus Neighbourhood Watch"}
        rec.update(kw)
        return rec

    def put(c, token, rec):
        c.Game.SetUnit(token, c.rt.execute("return " + to_lua(rec)) if rec is not None else None)

    def board(c, expr):
        return c.eval_json("(function() local N = Greenfields.Nemesis local b = N:Board() return %s end)()" % expr)

    def guid(c):
        return c.MOCK.world.byName[c.name].guid

    def honour(c, name):
        c.Game.DeliverChat("CHAT_MSG_COMBAT_HONOR_GAIN", "%s dies, honorable kill Rank: Private (Estimated Honor Points: 12)" % name, "")

    thrandor = stranger("Thrandor", targets=spencer.name)

    # --- the points rule, on its own ---------------------------------------------------
    pts = spencer.eval_json("(function() local a, b, c = Greenfields.Nemesis.PointsFor({ {v='Kev', l=60, vl=45}, "
                            "{v='Kev', l=60, vl=60}, {v='Trish'} }) return {a, b, c} end)()")
    check("points: 1 a body, +1 a different guildie, +1 a dog act", pts == [5, 2, 1], pts)
    skull = spencer.eval_json("(function() local a, b, c = Greenfields.Nemesis.PointsFor({ {v='Kev', l=-1, vl=20} }) return {a, c} end)()")
    check("points: a ?? level is a dog act", skull == [2, 1], skull)

    # --- Spencer gets done over by someone with him targeted ------------------------------
    put(spencer, "nameplate1", thrandor)
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(5)
    doc = spencer.eval_json("(function() for id, d in pairs(Greenfields.Store:All('wanted')) do if d.e == 'Thrandor' then "
                            "return {v = d.v, r = d.r, c = d.c, s = d.s, g = d.g, k = d.k} end end end)()")
    check("death: the killer goes on the board, described", doc == {"v": spencer.name, "r": "nightelf", "c": "ROGUE", "s": 2,
          "g": "Darnassus Neighbourhood Watch", "k": "d"}, doc)
    check("death: why it was them", spencer.eval_json("Greenfields.Nemesis.diag.why") == "had you targeted",
          spencer.eval_json("Greenfields.Nemesis.diag.why"))
    check("death: the poster drops", spencer.eval_json("(function() for _, f in ipairs({UIParent:GetChildren()}) do "
          "if f.poster and f:IsShown() then return true end end return false end)()") is True)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-death.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-death.png"), crop_frame="(screen)")
    spencer.Game.Release()
    sim.advance(1)
    spencer.Game.Resurrect()
    put(spencer, "nameplate1", None)
    sim.advance(10)
    check("death: synced to the street", board(bazza, "N:Get('Thrandor') and N:Get('Thrandor').bounty") == 1,
          board(bazza, "N:Get('Thrandor') and N:Get('Thrandor').bounty"))
    check("death: Spencer's nemesis", spencer.eval_json("(function() local p, n = Greenfields.Nemesis:NemesisOf('%s') "
          "return p and p.name .. ':' .. n end)()" % spencer.name) == "Thrandor:1")

    # --- Shazza: nobody targeted, but he's the only one about and still standing there --------
    shazza.Game.Die()
    sim.advance(0.2)
    put(shazza, "nameplate2", stranger("Thrandor"))
    sim.advance(5)
    check("death: the only enemy about counts", board(shazza, "N:Get('Thrandor') and N:Get('Thrandor').bounty") == 3,
          board(shazza, "N:Get('Thrandor') and N:Get('Thrandor').bounty"))
    shazza.Game.Release()
    shazza.Game.Resurrect()
    put(shazza, "nameplate2", None)

    # --- Bazza dies to a mob while an innocent walks past: nobody goes on a poster ----------
    put(bazza, "target", {"name": "Kobold Tunneler", "npc": True, "hostile": True, "guid": "Creature-0-1-0-1-475-0001"})
    put(bazza, "nameplate3", stranger("Innocent", race="Human", **{"class": "PRIEST"}))
    sim.advance(1)
    bazza.Game.Die()
    sim.advance(5)
    check("death: a mob kill puts nobody on a poster", board(bazza, "N:Get('Innocent') == nil") is True)
    bazza.Game.Release()
    bazza.Game.Resurrect()
    put(bazza, "target", None)
    put(bazza, "nameplate3", None)
    sim.advance(10)

    # --- a sighting: Bazza sees him, the street hears ------------------------------------
    put(bazza, "nameplate1", stranger("Thrandor"))
    sim.advance(5)
    seen = board(spencer, "N:Get('Thrandor') and N:Get('Thrandor').seen and N:Get('Thrandor').seen.by")
    check("sighting: the street knows where he was", seen == bazza.name, seen)

    # --- Bazza collects; Spencer had a hand in it ------------------------------------------
    bazza.fire("PARTY_KILL", guid(bazza), thrandor["guid"])
    honour(bazza, "Thrandor")
    honour(spencer, "Thrandor")
    sim.advance(10)
    put(bazza, "nameplate1", None)
    hunters = board(shazza, "(function() local out = {} for _, h in ipairs(b.hunters) do out[#out + 1] = h.key .. '=' .. h.points end return out end)()")
    check("collect: the killing blow takes the lot, a hand in it gets one", hunters == [bazza.name + "=3", spencer.name + "=1"], hunters)
    check("collect: the poster's stamped", board(shazza, "N:Get('Thrandor').status") == "dealt")
    check("collect: the street's told", spencer.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(20)) do "
          "if e.kind == 'bounty' then return true end end return false end)()") is True)

    # --- revenge: he does Spencer again, Spencer drops him -----------------------------------
    put(spencer, "nameplate1", thrandor)
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(5)
    spencer.Game.Release()
    spencer.Game.Resurrect()
    sim.advance(2)
    spencer.fire("PARTY_KILL", guid(spencer), thrandor["guid"])
    sim.advance(1)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-collect.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-collect.png"), crop_frame="(screen)")
    sim.advance(10)
    put(spencer, "nameplate1", None)
    rev = board(bazza, "(function() local h = b.hunterOf['%s'] return h and {h.points, h.revenge} end)()" % spencer.name)
    check("revenge: worth one more", rev == [3, 1], rev)

    # --- a killing blow the client won't name: the honour line does ---------------------------
    put(bazza, "nameplate1", stranger("Thrandor", targets=bazza.name))
    sim.advance(1)
    bazza.Game.Die()
    sim.advance(5)
    bazza.Game.Release()
    bazza.Game.Resurrect()
    put(bazza, "nameplate1", None)
    sim.advance(10)
    put(shazza, "target", stranger("Thrandor"))
    sim.advance(1)
    shazza.fire("PARTY_KILL", guid(shazza), None)
    honour(shazza, "Thrandor")
    put(shazza, "target", None)
    sim.advance(10)
    sh = board(spencer, "(function() local h = b.hunterOf['%s'] return h and h.claims end)()" % shazza.name)
    check("hidden target: the honour line names him", sh == 1, sh)

    # --- the death recap names a killer nobody saw -------------------------------------------
    ghost = stranger("Shadowstep", race="Orc" if enemy == "Horde" else "Human", **{"class": "ROGUE"})
    bazza.MOCK["deathRecap"] = bazza.rt.execute("return " + to_lua([
        {"timestamp": 2, "sourceGUID": ghost["guid"], "sourceName": "Shadowstep", "amount": 900, "overkill": 120},
        {"timestamp": 1, "sourceGUID": ghost["guid"], "sourceName": "Shadowstep", "amount": 400, "overkill": -1}]))
    # on a token nothing reads, so only GetPlayerInfoByGUID can find him
    bazza.Game.SetUnit("arena1", bazza.rt.execute("return " + to_lua(ghost)))
    bazza.Game.Die()
    sim.advance(5)
    bazza.Game.SetUnit("arena1", None)
    bazza.MOCK["deathRecap"] = None
    bazza.Game.Release()
    bazza.Game.Resurrect()
    rec = board(bazza, "N:Get('Shadowstep') and N:Get('Shadowstep').class")
    check("death recap: names the killer nobody saw", rec == "ROGUE" and bazza.eval_json("Greenfields.Nemesis.diag.recap") == "named the killer",
          [rec, bazza.eval_json("Greenfields.Nemesis.diag.recap")])
    sim.advance(5)

    # --- "Wasn't them" --------------------------------------------------------------------
    put(spencer, "nameplate1", stranger("Wrongun", race="Gnome", **{"class": "MAGE", "targets": spencer.name}))
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(5)
    spencer.Game.Release()
    spencer.Game.Resurrect()
    put(spencer, "nameplate1", None)
    rid = spencer.eval_json("(function() for id, d in pairs(Greenfields.Store:All('wanted')) do if d.e == 'Wrongun' then return id end end end)()")
    spencer.lua("Greenfields.Nemesis:Retract(...)", rid)
    sim.advance(10)
    check("wasn't them: the poster comes down everywhere", board(bazza, "N:Get('Wrongun') == nil") is True)

    # --- a few more faces, so the wall has posters on it ---------------------------------------
    crew = [("Brightblade", "Human", "PALADIN", 3), ("Grumblebeard", "Dwarf", "HUNTER", 2), ("Fizzlecrank", "Gnome", "WARLOCK", 3),
            ("Aeryndil", "Skyborne", "DRUID", 2), ("Moonshadow", "NightElf", "PRIEST", 1)]
    for i, (name, race, cls, times) in enumerate(crew):
        for k in range(times):
            victim = sim.clients[(i + k) % 3]
            put(victim, "nameplate4", stranger(name, race=race, sex=3 if i % 2 else 2, targets=victim.name, **{"class": cls}))
            sim.advance(1)
            victim.Game.Die()
            sim.advance(5)
            victim.Game.Release()
            victim.Game.Resurrect()
            put(victim, "nameplate4", None)
            sim.advance(1)
    sim.advance(10)
    wall = board(spencer, "#b.wanted")
    check("wall: every face is up", wall == len(crew) + 1, wall)     # and Shadowstep, from the recap

    # --- quick revenge: dropped a second after the death, before its report's even written ------
    put(spencer, "nameplate5", stranger("Quickdraw", targets=spencer.name))
    put(bazza, "nameplate5", stranger("Quickdraw"))
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(1)
    bazza.fire("PARTY_KILL", guid(bazza), stranger("Quickdraw")["guid"])
    sim.advance(15)
    spencer.Game.Release()
    spencer.Game.Resurrect()
    put(spencer, "nameplate5", None)
    put(bazza, "nameplate5", None)
    quick = board(shazza, "N:Get('Quickdraw') and N:Get('Quickdraw').status")
    check("quick revenge: the kill waits for the report, then collects", quick == "dealt", quick)

    # --- two wanted faces dropped in the same second: both get collected ----------------------
    for name in ("Twin", "Other"):
        put(shazza, "nameplate6", stranger(name, targets=shazza.name))
        sim.advance(1)
        shazza.Game.Die()
        sim.advance(5)
        shazza.Game.Release()
        shazza.Game.Resurrect()
        put(shazza, "nameplate6", None)
        sim.advance(1)
    sim.advance(10)
    for name in ("Twin", "Other"):
        put(spencer, "nameplate7" if name == "Twin" else "nameplate8", stranger(name))
    sim.advance(1)
    spencer.fire("PARTY_KILL", guid(spencer), stranger("Twin")["guid"])
    spencer.fire("PARTY_KILL", guid(spencer), stranger("Other")["guid"])
    sim.advance(10)
    put(spencer, "nameplate7", None)
    put(spencer, "nameplate8", None)
    both = board(bazza, "{N:Get('Twin') and N:Get('Twin').status, N:Get('Other') and N:Get('Other').status}")
    check("same second: two collections, two claims", both == ["dealt", "dealt"], both)

    # --- the recap says a mob did it: whoever had you targeted isn't on the hook --------------
    bazza.MOCK["deathRecap"] = bazza.rt.execute("return " + to_lua([
        {"timestamp": 2, "sourceGUID": "Creature-0-1-0-1-475-0002", "sourceName": "Kobold Miner", "amount": 300, "overkill": 40}]))
    put(bazza, "nameplate9", stranger("Bystander", targets=bazza.name))
    sim.advance(1)
    bazza.Game.Die()
    sim.advance(5)
    bazza.MOCK["deathRecap"] = None
    bazza.Game.Release()
    bazza.Game.Resurrect()
    put(bazza, "nameplate9", None)
    check("recap says a mob: no poster", board(bazza, "N:Get('Bystander') == nil") is True,
          bazza.eval_json("Greenfields.Nemesis.diag.why"))

    # --- released straight away: whoever's at the graveyard isn't the killer --------------------
    shazza.Game.Die()
    sim.advance(0.2)
    shazza.Game.Release()
    sim.advance(0.3)
    put(shazza, "nameplate10", stranger("Graveyard"))
    sim.advance(5)
    shazza.Game.Resurrect()
    put(shazza, "nameplate10", None)
    check("released quick: the graveyard's not a line-up", board(shazza, "N:Get('Graveyard') == nil") is True)

    # --- the honour line before the killing blow: one kill, not a kill and a hand in it ----------
    put(bazza, "nameplate11", stranger("Slowpoke", targets=bazza.name))
    sim.advance(1)
    bazza.Game.Die()
    sim.advance(5)
    bazza.Game.Release()
    bazza.Game.Resurrect()
    put(bazza, "nameplate11", None)
    sim.advance(10)
    put(shazza, "nameplate11", stranger("Slowpoke"))
    sim.advance(1)
    before = board(spencer, "(function() local h = b.hunterOf['%s'] return h and {h.points, h.assists} or {0, 0} end)()" % shazza.name)
    honour(shazza, "Slowpoke")
    sim.advance(2)
    shazza.fire("PARTY_KILL", guid(shazza), stranger("Slowpoke")["guid"])
    sim.advance(10)
    put(shazza, "nameplate11", None)
    after = board(spencer, "(function() local h = b.hunterOf['%s'] return h and {h.points, h.assists} or {0, 0} end)()" % shazza.name)
    check("honour first: the bounty, no extra point for a hand in it", after == [before[0] + 1, before[1]], [before, after])

    # --- jumped by a pack: the killer and every mate on you get a poster ------------------------
    sim.advance(15)
    put(spencer, "nameplate12", stranger("Gangboss", race="Human", targets=spencer.name, **{"class": "WARRIOR"}))
    put(spencer, "nameplate13", stranger("Gangmate", race="Dwarf", targets=spencer.name, **{"class": "HUNTER"}))
    put(spencer, "nameplate14", stranger("Walkpast", race="Gnome", **{"class": "MAGE"}))   # about, but not on you
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(5)
    gang = spencer.eval_json("(function() local out = {} for id, d in pairs(Greenfields.Store:All('wanted')) do "
                             "if d.v == '%s' and (d.e == 'Gangboss' or d.e == 'Gangmate' or d.e == 'Walkpast') then "
                             "out[#out + 1] = d.e .. (d.a and '+' or '') end end table.sort(out) return out end)()" % spencer.name)
    check("pack: the killer and the mate on you both go up, the passer-by doesn't",
          sorted(g.rstrip("+") for g in (gang or [])) == ["Gangboss", "Gangmate"] and sum(g.endswith("+") for g in gang) == 1, gang)
    shown = spencer.eval_json("(function() for _, f in ipairs({UIParent:GetChildren()}) do if f.mates and f:IsShown() then "
                              "local n = 0 for _, m in ipairs(f.mates) do if m:IsShown() then n = n + 1 end end return n end end end)()")
    check("pack: the popup shows the mate", shown == 1, shown)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-pack.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-pack.png"), crop_frame="(screen)")
    sim.advance(10)
    pack = board(bazza, "{N:Get('Gangmate') and N:Get('Gangmate').pack, N:Get('Gangboss') and N:Get('Gangboss').pack}")
    check("pack: synced, and the mate's poster knows it was a gang job", sorted(pack or []) == [0, 1], pack)
    # "Wasn't them" on the popup takes every poster from that death down
    spencer.lua("for _, f in ipairs({UIParent:GetChildren()}) do if f.mates and f.wasnt and f:IsShown() then f.wasnt:Click() end end")
    sim.advance(10)
    gone = board(bazza, "{N:Get('Gangboss') == nil, N:Get('Gangmate') == nil}")
    check("pack: wasn't them takes them all down", gone == [True, True], gone)
    spencer.Game.Release()
    spencer.Game.Resurrect()
    for np in ("nameplate12", "nameplate13", "nameplate14"):
        put(spencer, np, None)

    # --- the recap shows two of them hitting you: both go up, nobody seen needed --------------
    side = "Orc" if enemy == "Horde" else "Human"
    hitter1 = stranger("Bonecrush", race=side, **{"class": "WARRIOR"})
    hitter2 = stranger("Sneakstab", race=side, **{"class": "ROGUE"})
    bazza.Game.SetUnit("arena1", bazza.rt.execute("return " + to_lua(hitter1)))
    bazza.Game.SetUnit("arena2", bazza.rt.execute("return " + to_lua(hitter2)))
    bazza.MOCK["deathRecap"] = bazza.rt.execute("return " + to_lua([
        {"timestamp": 3, "sourceGUID": hitter1["guid"], "sourceName": "Bonecrush", "amount": 700, "overkill": 90},
        {"timestamp": 2, "sourceGUID": hitter2["guid"], "sourceName": "Sneakstab", "amount": 500, "overkill": -1}]))
    bazza.Game.Die()
    sim.advance(5)
    bazza.MOCK["deathRecap"] = None
    bazza.Game.SetUnit("arena1", None)
    bazza.Game.SetUnit("arena2", None)
    bazza.Game.Release()
    bazza.Game.Resurrect()
    recap2 = board(bazza, "{N:Get('Bonecrush') and N:Get('Bonecrush').pack, N:Get('Sneakstab') and N:Get('Sneakstab').pack}")
    check("pack from the recap: the killing blow and the other hitter", recap2 == [0, 1], recap2)

    # --- asking first ----------------------------------------------------------------------
    sim.advance(15)
    spencer.lua("Greenfields.db.settings.wantedAsk = true")
    popup = "(function() for _, f in ipairs({UIParent:GetChildren()}) do if f.yes and f.mates then return f end end end)()"

    def docs_for(c, names):
        return c.eval_json("(function() local want, out = {%s}, {} for _, d in pairs(Greenfields.Store:All('wanted')) do "
                           "if d.k == 'd' and want[d.e] then out[#out + 1] = d.e end end table.sort(out) return out end)()"
                           % ", ".join("['%s'] = true" % n for n in names)) or []

    def gank(c, names, slot=20):
        for i, n in enumerate(names):
            put(c, "nameplate%d" % (slot + i), stranger(n, targets=c.name))
        sim.advance(1)
        c.Game.Die()
        sim.advance(5)

    def upagain(c, names, slot=20):
        c.Game.Release()
        c.Game.Resurrect()
        for i in range(len(names)):
            put(c, "nameplate%d" % (slot + i), None)
        sim.advance(1)

    gank(spencer, ["Asker"])
    check("ask: nothing goes up until you say", docs_for(spencer, ["Asker"]) == [] and
          spencer.eval_json("#Greenfields.Nemesis:Reports()") == 1, spencer.eval_json("#Greenfields.Nemesis:Reports()"))
    asking = spencer.eval_json("(function() local f = %s return f and f:IsShown() and f.yes:IsShown() and f.no:IsShown() end)()" % popup)
    check("ask: the poster asks", asking is True, asking)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-ask.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-ask.png"), crop_frame="(screen)")
    spencer.lua("local f = %s f.yes:Click()" % popup)
    sim.advance(10)
    check("ask: Put them up puts them up, everywhere", docs_for(bazza, ["Asker"]) == ["Asker"] and
          spencer.eval_json("#Greenfields.Nemesis:Reports()") == 0, docs_for(bazza, ["Asker"]))
    upagain(spencer, ["Asker"])

    gank(spencer, ["Brawler"])
    spencer.lua("local f = %s f.no:Click()" % popup)
    sim.advance(5)
    check("ask: Fair fight puts nobody up", docs_for(spencer, ["Brawler"]) == [] and
          spencer.eval_json("#Greenfields.Nemesis:Reports()") == 0)
    upagain(spencer, ["Brawler"])

    pack3 = ["Packlead", "Packmate", "Packfriend"]
    gank(spencer, pack3)
    left = spencer.eval_json("(function() local f = %s local m = f.mates[1] m:GetScript('OnMouseUp')(m) return m.who end)()" % popup)
    spencer.lua("local f = %s f.yes:Click()" % popup)
    sim.advance(10)
    check("ask: a mate you click off stays off", docs_for(bazza, pack3) == sorted(n for n in pack3 if n != left),
          [left, docs_for(bazza, pack3)])
    upagain(spencer, pack3)

    gank(spencer, ["Ignored"])
    sim.advance(60)
    waiting = spencer.eval_json("(function() local f = %s return {#Greenfields.Nemesis:Reports(), f:IsShown()} end)()" % popup)
    check("ask: ignored, it goes away but waits on the page", waiting == [1, False], waiting)
    upagain(spencer, ["Ignored"])
    spencer.lua("Greenfields.UI:OpenMain('wanted')")
    sim.advance(1)
    row = spencer.eval_json("(function() local r = Greenfields.Nemesis.page.reports.rows[1] return r:IsShown() and r.rep.killer.name end)()")
    check("ask: the page shows what's waiting", row == "Ignored", row)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-waiting.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-waiting.png"))
    spencer.lua("Greenfields.Nemesis.page.reports.rows[1].yes:Click()")
    sim.advance(10)
    check("ask: answered from the page", docs_for(bazza, ["Ignored"]) == ["Ignored"])
    spencer.lua("Greenfields.UI:HideMain()")

    # --- snooze ---------------------------------------------------------------------------
    gank(spencer, ["Snoozer"])
    spencer.lua("local f = %s f.snooze:Click()" % popup)
    snoozed = spencer.eval_json("Greenfields.Nemesis:Snoozed()")
    check("snooze: an hour off", isinstance(snoozed, (int, float)) and 3500 < snoozed <= 3600, snoozed)
    upagain(spencer, ["Snoozer"])
    gank(spencer, ["Sleeper"])
    check("snooze: a death while snoozed asks nothing and posts nothing",
          spencer.eval_json("#Greenfields.Nemesis:Reports()") == 0 and docs_for(spencer, ["Snoozer", "Sleeper"]) == [])
    upagain(spencer, ["Sleeper"])
    spencer.lua("SlashCmdList.GREENFIELDS('wanted wake')")
    sim.advance(1)
    check("snooze: wake brings it back", spencer.eval_json("Greenfields.Nemesis:Snoozed()") is None)
    spencer.lua("Greenfields.db.settings.wantedAsk = false")

    # --- battlegrounds: it sits out --------------------------------------------------------
    bg = {"name": "Warsong Gulch", "type": "pvp", "maxPlayers": 10, "instanceID": 489}
    shazza.Game.EnterInstance(shazza.rt.execute("return " + to_lua(bg)))
    sim.advance(1)
    gank(shazza, ["Flagrunner"])
    upagain(shazza, ["Flagrunner"])
    check("battleground: no poster for a death", docs_for(shazza, ["Flagrunner"]) == [])
    hunted = board(shazza, "(function() local h = b.hunterOf['%s'] return h and h.claims or 0 end)()" % shazza.name)
    wanted_one = board(shazza, "b.wanted[1] and b.wanted[1].name")
    put(shazza, "nameplate30", stranger(wanted_one))
    sim.advance(1)
    shazza.fire("PARTY_KILL", guid(shazza), stranger(wanted_one)["guid"])
    sim.advance(10)
    put(shazza, "nameplate30", None)
    after = board(shazza, "(function() local h = b.hunterOf['%s'] return h and h.claims or 0 end)()" % shazza.name)
    check("battleground: no collecting either", after == hunted, [wanted_one, hunted, after])
    shazza.Game.LeaveInstance()
    sim.advance(1)

    # --- the page --------------------------------------------------------------------------
    sim.advance(15)     # the last poster's gone off the screen
    for c in (spencer, bazza):
        c.lua("Greenfields.UI:OpenMain('wanted')")
    sim.advance(1)
    check("page: shows the poster wall", spencer.eval_json("Greenfields.UI:CurrentPage()") == "wanted")
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-page.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-page.png"))
        spencer.lua("local p = Greenfields.Nemesis.page p.scroll:SetVerticalScroll(390) p.scroll:UpdateBar()")
        sim.advance(0.5)
        sp = os.path.join(scene_dir, "wanted-wall.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-wall.png"))
    spencer.lua("Greenfields.UI:OpenMain('profile', ...)", spencer.name)
    sim.advance(1)
    if scene_dir:
        sp = os.path.join(scene_dir, "wanted-profile.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "wanted-profile.png"))
    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])

    # --- put up by hand, on clients of their own -----------------------------------------------
    psim = wanted_putup(res, check, render_dir)
    sc["time"] = round(time.time() - t0, 1)
    return [sim, psim] if psim else [sim]


def old_addon_copy(tag):
    """The addon as it was released at `tag`, from git (read only: `git archive`), in a fresh temp
    folder -> (folder, None), or (None, why) when git or the tag isn't there."""
    try:
        out = subprocess.run(["git", "-C", ROOT, "archive", "--format=tar", tag, ADDON], capture_output=True, timeout=60)
    except Exception as e:
        return None, "git didn't run: %s" % e
    if out.returncode != 0:
        return None, "git archive %s: %s" % (tag, out.stderr.decode("utf-8", "replace").strip()[:200])
    import tarfile
    dest = tempfile.mkdtemp(prefix="gf-harness-%s-" % tag)
    with tarfile.open(fileobj=io.BytesIO(out.stdout)) as tf:
        for m in tf.getmembers():
            # git's own archive of this repo, but still: nothing outside the folder
            if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
                continue
            try:
                tf.extract(m, dest, filter="data")
            except TypeError:
                tf.extract(m, dest)
    return os.path.join(dest, ADDON), None


def swap_in_old_client(sim, idx, addon_dir):
    """Rebuilds sim.clients[idx] (before it logs in) running another copy of the addon, such as the
    last release: the same character, world and guild, just older code."""
    global ADDON_DIR, _MEDIA
    saved, saved_media = ADDON_DIR, _MEDIA
    try:
        ADDON_DIR, _MEDIA = addon_dir, None
        toc_files, toc_meta = read_toc()
        spells, items = scan_buff_data()
        defs, world, members = build_world(len(sim.clients))
        d = defs[idx]
        seed = (zlib.crc32(d["name"].encode()) & 0x7fffffff) or 1
        c = Client(sim, d, world, members, toc_files, toc_meta, load_font_metrics(), spells, items, seed)
    finally:
        ADDON_DIR, _MEDIA = saved, saved_media
    sim.clients[idx] = c
    sim.by_name[c.name] = c
    return c


def wanted_putup(res, check, render_dir):
    """Most Wanted's "Put someone up" (N:PutUp, the form, /gf wanted add), on four fresh clients:
    Spencer (GM), Bazza (officer), Shazza (member), and Kev running the released v1.4.1, to prove an old
    copy takes a hand-made poster and shows it. Check names start with "put-up"."""
    L = to_lua
    sim = Sim(4, "wanted-putup")
    spencer, bazza, shazza = sim.clients[:3]
    old_dir, why_not = old_addon_copy("v1.4.1")
    kev = None
    if old_dir:
        try:
            kev = swap_in_old_client(sim, 3, old_dir)
        finally:
            shutil.rmtree(os.path.dirname(old_dir), ignore_errors=True)
    else:
        res.scenario("wanted")["notes"].append("put-up: no v1.4.1 client (%s)" % why_not)
    new = [spencer, bazza, shazza]
    for c in sim.clients:
        c.set_scenario("wanted-putup")
        sim.login(c)
    sim.advance(60)
    for c in sim.clients:
        c.set_scenario("wanted-putup")
        c.lua("Greenfields.db.settings.wantedAsk = false")
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)
    mine = spencer.eval_json("UnitFactionGroup('player')")
    enemy = "Horde" if mine == "Alliance" else "Alliance"
    W = "Greenfields.Nemesis:PutUpWindow()"

    def stranger(name, **kw):
        rec = {"name": name, "race": "NightElf", "class": "ROGUE", "faction": enemy, "level": 60, "sex": 2,
               "guid": "Player-1-0C33%04X" % (sum(map(ord, name)) % 65536), "guildName": "Darnassus Neighbourhood Watch"}
        rec.update(kw)
        return rec

    def put(c, token, rec):
        c.Game.SetUnit(token, c.rt.execute("return " + L(rec)) if isinstance(rec, dict) else rec)

    def guid(c):
        return c.MOCK.world.byName[c.name].guid

    def putup(c, info):
        return c.eval_json("(function() local ok, why = Greenfields.Nemesis:PutUp(%s) return {ok and true or false, why or false} end)()" % L(info))

    def get(c, name, expr):
        return c.eval_json("(function() local N = Greenfields.Nemesis local p = N:Get(%s) if not p then return nil end return %s end)()"
                           % (L(name), expr))

    def status(c, name):
        return get(c, name, "p.status") or "none"

    def everywhere(name, expr, clients=None):
        return [get(c, name, expr) for c in (clients or new)]

    def hunter(c, key):
        return c.eval_json("(function() local h = Greenfields.Nemesis:HunterOf(%s) return h and {h.points, h.claims, h.revenge} or {0, 0, 0} end)()" % L(key))

    def obj(c, expr):
        return c.rt.eval("function() return %s end" % expr)()

    def strip(s):
        return re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", str(s or ""))

    def tip_lines(c):
        v = c.eval_json("(function() local o = {} if not GameTooltip:IsShown() then return o end for i = 1, GameTooltip:NumLines() do "
                        "local l = _G['GameTooltipTextLeft' .. i] o[#o + 1] = (l and l:GetText()) or '' end return o end)()")
        return [strip(x) for x in (v if isinstance(v, list) else [])]

    def hover(c, expr):
        o = obj(c, expr)
        c.Game.CursorTo(o)
        c.MOCK.UserEnter(o)
        return tip_lines(c)

    def unhover(c, expr):
        c.MOCK.UserLeave(obj(c, expr))
        c.lua("GameTooltip:Hide()")

    def click(c, expr, button="LeftButton"):
        return c.MOCK.UserClick(obj(c, expr), button)

    def menu_rows(c):
        v = c.eval_json("(function() local o = {} if not (GreenfieldsMenu and GreenfieldsMenu:IsShown()) then return o end "
                        "for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() then o[#o + 1] = r.text:GetText() or '' end end return o end)()")
        return [strip(x) for x in (v if isinstance(v, list) else [])]

    def wanted_feed(c, enemy_name):
        return c.eval_json("(function() local n = 0 for _, e in ipairs(Greenfields.Feed:Recent(200)) do "
                           "if e.kind == 'wanted' and e.text:find(%s, 1, true) then n = n + 1 end end return n end)()" % L(enemy_name))

    def is_hood(c, name):
        return c.eval_json("(function() local N, A = Greenfields.Nemesis, Greenfields.WantedArt local p = N:Get(%s) if not p then return nil end "
                           "local tex, l, r, t, b = N:Mug(p) for _, k in ipairs({'unknown_m', 'unknown_f', 'unknown_mask', 'unknown_sack'}) do "
                           "local m = A.mugs[k] if m and A.sheets[m[1]] == tex and m[2] == l and m[3] == r and m[4] == t and m[5] == b then return true end end "
                           "return false end)()" % L(name))

    def kill_guildie(victim, rec, slot="nameplate20"):
        put(victim, slot, dict(rec, targets=victim.name))
        sim.advance(1)
        victim.Game.Die()
        sim.advance(5)
        victim.Game.Release()
        victim.Game.Resurrect()
        put(victim, slot, None)
        sim.advance(10)

    def drop(hunter_c, rec, slot="nameplate21"):
        put(hunter_c, slot, rec)
        sim.advance(1)
        hunter_c.fire("PARTY_KILL", guid(hunter_c), rec["guid"])
        sim.advance(10)
        put(hunter_c, slot, None)
        sim.advance(1)

    def render(c, label, crop=MAIN_FRAME):
        if not scene_dir:
            return
        sp = os.path.join(scene_dir, label + ".json")
        queue_render(res, c, export_scene(c, sp), sp, os.path.join(render_dir, label + ".png"), crop_frame=crop)

    for c in new:
        c.lua("Greenfields._hPut = {} Greenfields:On('GF_WANTED_PUTUP', function(e, id) "
              "table.insert(Greenfields._hPut, { name = e and e.name, bounty = e and e.bounty, id = id }) end)")

    # --- the points rule and the doc check, on their own ----------------------------------------------
    pts = spencer.eval_json("{Greenfields.Nemesis.PointsFor({ {m = 1, v = 'Spencer'}, {m = 1, v = 'Bazza'} })}")
    check("put-up points: two put-ups are 2, no spread, no dog act", pts == [2, 0, 0], pts)
    pts = spencer.eval_json("{Greenfields.Nemesis.PointsFor({ {v = 'Kev', l = 60, vl = 45}, {m = 1, v = 'Trish'} })}")
    check("put-up points: a put-up beside a dog act adds its 1 and nothing else", pts == [3, 1, 1], pts)
    V = "Greenfields.Store.defs.wanted.validate"
    base = {"k": "d", "m": 1, "v": "Spencer", "e": "Randy", "t": 1796814000, "w": "Being Alliance"}
    cases = [("ok", base, True), ("m = 2", dict(base, m=2), False), ("with vl", dict(base, vl=60), False),
             ("with a", dict(base, a=1), False), ("| in w", dict(base, w="a|cffb"), False),
             ("w 81 bytes", dict(base, w="x" * 81), False), ("w 80 bytes", dict(base, w="x" * 80), True),
             ("w a number", dict(base, w=5), False), ("full look", dict(base, r="gnome", rn="Gnome", c="MAGE", s=3, l=60, g="Ironforge Pub"), True)]
    got = {n: spencer.eval_json("%s('Spencer:m:1796814000:Randy', %s)" % (V, L(d))) for n, d, _ in cases}
    check("put-up doc: the new check takes the shape and turns away bad ones", all(bool(got[n]) == want for n, _, want in cases), got)

    # --- CleanName --------------------------------------------------------------------------------------
    cn = {t: spencer.eval_json("Greenfields.Nemesis:CleanName(%s)" % L(t)) for t in
          ["  randy mcgee ", "RANDY", "Randy-Yojamba", "zOë", "Ñandú", "", "a", "x|y", "a:b", "   ", "-Randy"]}
    check("put-up CleanName: first word, a capital, the rest small",
          cn["  randy mcgee "] == "Randy" and cn["RANDY"] == "Randy" and cn["Randy-Yojamba"] == "Randy", cn)
    check("put-up CleanName: UTF-8 left as typed", cn["zOë"] == "Zoë" and cn["Ñandú"] == "Ñandú", cn)
    check("put-up CleanName: junk refused", all(cn[t] is None for t in ["", "a", "x|y", "a:b", "   ", "-Randy"]), cn)
    cw = [spencer.eval_json("Greenfields.Nemesis.CutWhy(%s)" % L(t)) for t in ["x" * 70, "é" * 50, "  a|b  ", "  |  ", "Oké" * 30]]
    check("put-up wanted-for: 60 letters, never past 80 bytes or mid-letter, no |, blank is nil",
          cw[0] == "x" * 60 and cw[1] == "é" * 40 and cw[2] == "ab" and cw[3] is None and cw[4] == ("Oké" * 30)[:60]
          and len(cw[4].encode("utf-8")) <= 80, cw)
    # review fixes: accented and Cyrillic names cased the way the game writes them, and no punctuation
    cn2 = {t: spencer.eval_json("Greenfields.Nemesis:CleanName(%s)" % L(t)) for t in
           ["émile", "ÉMILE", "ålvar", "иван", "ИВАН", "Randy,", "Randy.", "randy!", "Randy's", "12", "R2d2",
            "Thirteenchars", "Twelvecharsx", "Ra\U0001F600", "Bo@b", "àlvaro"]}
    check("put-up CleanName: accented and Cyrillic letters get a capital, then small",
          cn2["émile"] == "Émile" and cn2["ÉMILE"] == "Émile" and cn2["ålvar"] == "Ålvar" and cn2["иван"] == "Иван"
          and cn2["ИВАН"] == "Иван" and cn2["àlvaro"] == "Àlvaro", cn2)
    check("put-up CleanName: punctuation after the name drops off, anything else that isn't a letter is refused",
          cn2["Randy,"] == "Randy" and cn2["Randy."] == "Randy" and cn2["randy!"] == "Randy"
          and all(cn2[t] is None for t in ["Randy's", "12", "R2d2", "Thirteenchars", "Ra\U0001F600", "Bo@b"])
          and cn2["Twelvecharsx"] == "Twelvecharsx", cn2)
    cw2 = [spencer.eval_json("Greenfields.Nemesis.CutWhy(%s)" % L(t)) for t in ["Being Alliance.", "Ganked me!", "Why?", "Rude,,", "Ok..."]]
    st = [spencer.eval_json("Greenfields.Nemesis.Sentence(%s)" % L(t)) for t in ["Being Alliance", "Ganked me!", "Why?"]]
    check("put-up wanted-for: a trailing full stop or comma comes off, ! and ? stay; Sentence adds a stop only when it's needed",
          cw2 == ["Being Alliance", "Ganked me!", "Why?", "Rude", "Ok"] and st == ["Being Alliance.", "Ganked me!", "Why?"], [cw2, st])

    # --- Spencer puts Randy up by name: the poster's on every client ------------------------------------
    nem0 = [c.eval_json("(function() local p, n = Greenfields.Nemesis:NemesisOf(%s) return {p and p.name or false, n or 0} end)()" % L(c.name)) for c in new]
    r = putup(spencer, {"name": "  randy mcgee ", "why": "  Being Alliance|  "})
    check("put-up: PutUp says yes", isinstance(r, list) and r and r[0] is True, r)
    sim.advance(10)
    fired = spencer.eval_json("Greenfields._hPut")
    check("put-up: GF_WANTED_PUTUP fires once, with the entry and the id",
          isinstance(fired, list) and len(fired) == 1 and fired[0].get("name") == "Randy" and str(fired[0].get("id", "")).startswith("Spencer:m:")
          and str(fired[0].get("id", "")).endswith(":Randy"), fired)
    rid = fired[0]["id"] if fired else None
    doc = spencer.eval_json("Greenfields.Store:Get('wanted', %s)" % L(rid))
    check("put-up doc: death-shaped, m = 1, the reason cleaned, no vl/a/z",
          isinstance(doc, dict) and doc.get("k") == "d" and doc.get("m") == 1 and doc.get("v") == "Spencer" and doc.get("e") == "Randy"
          and doc.get("w") == "Being Alliance" and not any(k in doc for k in ("vl", "a", "z")), doc)
    shape = everywhere("Randy", "{p.status, p.bounty, p.priors, p.byHand, #p.putUps, p.putUps[1] and p.putUps[1].by, "
                                "p.putUps[1] and p.putUps[1].w, next(p.victims) == nil, p.lastVictim == nil, p.seen == nil}")
    check("put-up: on every client, wanted for 1, no priors, by hand, nobody a victim, not a sighting",
          shape == [["wanted", 1, 0, True, 1, "Spencer", "Being Alliance", True, True, True]] * 3, shape)
    nem1 = [c.eval_json("(function() local p, n = Greenfields.Nemesis:NemesisOf(%s) return {p and p.name or false, n or 0} end)()" % L(c.name)) for c in new]
    check("put-up: nobody's nemesis changes", nem0 == nem1, [nem0, nem1])
    fl = [wanted_feed(c, "Randy") for c in new]
    check("put-up: one line on the Watch, on every client", fl == [1, 1, 1], fl)
    txt = spencer.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(50)) do if e.kind == 'wanted' and e.text:find('Randy', 1, true) then return e.text end end end)()")
    check("put-up: the line gives the reason", "Being Alliance" in strip(txt), txt)
    check("put-up: CleanName now spells a known name the board's way", spencer.eval_json("Greenfields.Nemesis:CleanName('rAnDy')") == "Randy")

    # --- the released v1.4.1 copy takes it and shows the poster ----------------------------------------
    if kev:
        old = kev.eval_json("(function() local d = Greenfields.Store:Get('wanted', %s) if not d then return nil end "
                            "return {Greenfields.Store.defs.wanted.validate(%s, d) and true or false, Greenfields.Nemesis:Get('Randy') and Greenfields.Nemesis:Get('Randy').status, "
                            "Greenfields.Nemesis:Get('Randy') and Greenfields.Nemesis:Get('Randy').bounty} end)()" % (L(rid), L(rid)))
        check("put-up old client: v1.4.1 holds the doc, its check passes it, and the poster's up", old == [True, "wanted", 1], old)
        oldv = kev.eval_json("%s('Spencer:m:1796814000:Randy', %s)" % (V, L(dict(base, r="gnome", rn="Gnome", c="MAGE", s=3, l=60, g="Ironforge Pub"))))
        check("put-up old client: v1.4.1's check takes the full shape too", oldv is True, oldv)
        oldvic = kev.eval_json("Greenfields.Nemesis:Get('Randy').victims['Spencer']")
        check("put-up old client: counts it as the adder done over (the documented quirk)", oldvic == 1, oldvic)
        kev.lua("Greenfields.UI:OpenMain('wanted')")
        sim.advance(1)
        shown = kev.eval_json("(function() local pg = Greenfields.Nemesis.page return pg and pg.hero and pg.hero:IsShown() and pg.hero.entry and pg.hero.entry.name end)()")
        check("put-up old client: its page shows Randy's poster", shown == "Randy", shown)
        render(kev, "putup-old-client")
        kev.lua("Greenfields.UI:HideMain()")

    # --- refusals ---------------------------------------------------------------------------------------
    ref = {n: putup(spencer, info) for n, info in [
        ("noname", {"name": ""}), ("noname-missing", {}), ("guildie", {"name": "davo"}), ("guildie-online", {"name": "Bazza"}),
        ("self", {"name": "SPENCER"}), ("already", {"name": "randy"})]}
    check("put-up refused: noname", ref["noname"] == [False, "noname"] and ref["noname-missing"] == [False, "noname"], ref)
    check("put-up refused: a guildie", ref["guildie"] == [False, "guildie"] and ref["guildie-online"] == [False, "guildie"], ref)
    check("put-up refused: yourself", ref["self"] == [False, "self"], ref)
    check("put-up refused: already up", ref["already"] == [False, "already"], ref)
    r1 = putup(spencer, {"name": "Dailyman"})
    sim.epoch += 1000          # past the 15 minutes a wrong pick can be fixed in
    sim.advance(2)
    menu_late = spencer.eval_json("Greenfields.Nemesis:CanRedo('Dailyman')")
    down = spencer.eval_json("Greenfields.Nemesis:TakeDown('Dailyman')")
    sim.advance(2)
    r2 = putup(spencer, {"name": "Dailyman"})
    check("put-up refused: taken down after 15 minutes and straight back up is daily",
          r1 == [True, False] and menu_late is False and down == 1 and r2 == [False, "daily"], [r1, menu_late, down, r2])
    # a wrong pick, taken down inside 15 minutes, goes straight back up (Bazza: Spencer's day count is busy)
    o1 = putup(bazza, {"name": "Oopsie", "race": "Human", "class": "WARRIOR", "why": "Typo in the reasn"})
    sim.advance(2)
    redo = bazza.eval_json("Greenfields.Nemesis:CanRedo('Oopsie')")
    od = bazza.eval_json("Greenfields.Nemesis:TakeDown('Oopsie')")
    sim.advance(2)
    o2 = putup(bazza, {"name": "Oopsie", "race": "Dwarf", "class": "HUNTER", "why": "Typo in the reason"})
    sim.advance(5)
    oo = get(shazza, "Oopsie", "{p.status, p.race, p.class, p.putUps[1] and p.putUps[1].w}")
    check("put-up redo: taken down inside 15 minutes, a wrong pick goes straight back up, fixed",
          o1[:1] == [True] and redo is True and od == 1 and o2[:1] == [True] and oo == ["wanted", "dwarf", "HUNTER", "Typo in the reason"],
          [o1, redo, od, o2, oo])
    bazza.eval_json("Greenfields.Nemesis:TakeDown('Oopsie')")
    # not ready: no guild yet, or no roster yet (a guildie's name would get through)
    nr1 = spencer.eval_json("(function() local GF = Greenfields local g = GF.guildReady GF.guildReady = nil "
                            "local ok, why = GF.Nemesis:PutUp({ name = 'Notyet' }) GF.guildReady = g return {ok and true or false, why or false} end)()")
    nr2 = spencer.eval_json("(function() local R = Greenfields.Roster local c = R.Count R.Count = function() return 0 end "
                            "local ok, why = Greenfields.Nemesis:PutUp({ name = 'Notyet' }) R.Count = c return {ok and true or false, why or false} end)()")
    check("put-up refused: before the guild or the roster's in, it's not ready", nr1 == [False, "notready"] and nr2 == [False, "notready"], [nr1, nr2])
    # twenty a day on one account, taken down or not
    dc = spencer.eval_json("(function() local l = Greenfields.DB:Local('Nemesis') local old = l.putLog local t = GetServerTime() "
                           "l.putLog = {} for i = 1, 20 do l.putLog[i] = t - i end local ok, why = Greenfields.Nemesis:PutUp({ name = 'Spammer' }) "
                           "l.putLog = old return {ok and true or false, why or false} end)()")
    check("put-up refused: twenty put up in a day is the cap, taken down or not", dc == [False, "cap"], dc)
    caps = [putup(spencer, {"name": "Cap" + chr(ord("a") + i) + "per"})[0] for i in range(9)]
    eleventh = putup(spencer, {"name": "Overcap"})
    check("put-up refused: the 11th open poster is the cap", caps == [True] * 9 and eleventh == [False, "cap"], [caps, eleventh])
    downs = [spencer.eval_json("Greenfields.Nemesis:TakeDown(%s)" % L("Cap" + chr(ord("a") + i) + "per")) for i in range(9)]
    sim.advance(5)
    check("put-up: TakeDown clears them again", downs == [1] * 9, downs)
    spencer.lua("Greenfields.Nemesis:Snooze(3600)")
    snoozy = putup(spencer, {"name": "Snoozy"})
    spencer.lua("Greenfields.Nemesis:Snooze(0)")
    check("put-up: snooze doesn't stop it (it's on purpose)", snoozy[:1] == [True], snoozy)
    shazza.Game.EnterInstance(shazza.rt.execute("return " + L({"name": "Warsong Gulch", "type": "pvp", "maxPlayers": 10, "instanceID": 489})))
    sim.advance(1)
    bg = putup(shazza, {"name": "Flagger"})
    shazza.Game.LeaveInstance()
    sim.advance(1)
    check("put-up: nor does a battleground", bg[:1] == [True], bg)

    # --- two guildies put the same face up: 2, no spread bonus -----------------------------------------
    a = putup(bazza, {"name": "Twofold", "race": "Dwarf", "class": "HUNTER", "sex": 3})
    b = putup(shazza, {"name": "twofold", "why": "Looked at me funny"})
    sim.advance(10)
    two = everywhere("Twofold", "{p.bounty, p.spread, #p.putUps, p.byHand, p.priors}")
    check("put-up: two guildies on one face is 2 points, no spread bonus", a[:1] == [True] and b[:1] == [True] and two == [[2, 0, 2, True, 0]] * 3, [a, b, two])
    tf = strip(spencer.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(50)) do if e.kind == 'wanted' and e.text:find('Twofold', 1, true) "
                                 "and e.text:find('Shazza', 1, true) then return e.text end end end)()"))
    check("put-up: a second guildie putting up the same face isn't 'new' on the Watch",
          tf and "New face" not in tf and "just went up" not in tf and "on the poles. " not in tf, tf)
    look = get(spencer, "Twofold", "{p.race, p.class, p.sex}")
    check("put-up: a put-up's look counts as a look at them", look == ["dwarf", "HUNTER", 3], look)

    # --- a put-up plus a real death: the body's points + 1; the adder dropping them isn't revenge --------
    gore = stranger("Gorehowl", race="Human", **{"class": "WARRIOR"})
    putup(shazza, {"name": "Gorehowl"})
    sim.advance(2)
    kill_guildie(bazza, gore)
    mixed = everywhere("Gorehowl", "{p.bounty, p.priors, p.bodies, #p.putUps, p.byHand, p.victims['Bazza'] or 0, p.lastVictim}")
    check("put-up + a body: 1 for the body + 1 for the put-up, one prior, Bazza the victim",
          mixed == [[2, 1, 1, 1, False, 1, "Bazza"]] * 3, mixed)
    h0 = hunter(spencer, "Shazza")
    drop(shazza, gore)
    h1 = hunter(spencer, "Shazza")
    check("put-up + a body: the adder collects the lot, and it isn't revenge",
          [h1[0] - h0[0], h1[1] - h0[1], h1[2] - h0[2]] == [2, 1, 0] and status(bazza, "Gorehowl") == "dealt", [h0, h1, status(bazza, "Gorehowl")])
    skull = stranger("Skullsplit", race="Gnome", **{"class": "WARLOCK"})
    putup(bazza, {"name": "Skullsplit"})
    sim.advance(2)
    kill_guildie(bazza, skull)
    h0 = hunter(spencer, "Bazza")
    drop(bazza, skull)
    h1 = hunter(spencer, "Bazza")
    check("put-up + a body: the victim collecting is revenge (2 + 1)", [h1[0] - h0[0], h1[2] - h0[2]] == [3, 1], [h0, h1])
    # an alt is the same person: Bazza made Spencer's alt for a moment, on Spencer's copy
    alt = spencer.eval_json("(function() local GF = Greenfields local R = GF.Roster local mo = R.MainOf "
                            "R.MainOf = function(self, k) if k == 'Bazza' then return 'Spencer' end return mo(self, k) end GF.Nemesis:Invalidate() "
                            "local function try(n) local ok, why = GF.Nemesis:PutUp({ name = n }) return {ok and true or false, why or false} end "
                            "local out = { try('Twofold'), try('Skullsplit') } R.MainOf = mo GF.Nemesis:Invalidate() return out end)()")
    check("put-up: an alt can't stack another poster on top of their main's (already, daily)",
          alt == [[False, "already"], [False, "daily"]], alt)
    # a face put up by hand doing someone over for real makes the Watch (it's their first body)
    putup(bazza, {"name": "Quietone", "why": "Being Alliance"})
    sim.advance(5)
    quiet = stranger("Quietone", race="Gnome", **{"class": "MAGE"})
    kill_guildie(shazza, quiet)
    qf = [wanted_feed(c, "Quietone") for c in new]
    qt = strip(bazza.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(50)) do if e.kind == 'wanted' and e.text:find('Quietone', 1, true) "
                               "and e.text:find('Shazza', 1, true) then return e.text end end end)()"))
    check("put-up then a body: their first real kill makes the Watch, in its own words",
          qf == [2, 2, 2] and qt and "New face" not in qt and "Quietone" in qt, [qf, qt])
    # "Ganked me!" doesn't come out "Ganked me!." anywhere
    putup(shazza, {"name": "Shouty", "why": "Ganked me at the Crossroads!"})
    sim.advance(5)
    sh = strip(bazza.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(50)) do if e.kind == 'wanted' and e.text:find('Shouty', 1, true) "
                               "then return e.text end end end)()"))
    check("put-up wanted-for: no doubled punctuation on the Watch", sh and "Crossroads!" in sh and "!." not in sh and ".." not in sh, sh)

    # --- a guildie's killing blow collects a put-up --------------------------------------------------------
    randy = stranger("Randy", race="Human", **{"class": "ROGUE"})
    h0 = hunter(shazza, "Bazza")
    drop(bazza, randy)
    h1 = hunter(shazza, "Bazza")
    coll = everywhere("Randy", "{p.status, p.lastClaim and p.lastClaim.by, p.lastClaim and p.lastClaim.points, #p.putUps}")
    check("put-up collected: Bazza's killing blow takes the 1, the poster's stamped everywhere",
          [h1[0] - h0[0], h1[1] - h0[1]] == [1, 1] and coll == [["dealt", "Bazza", 1, 0]] * 3, [h0, h1, coll])
    again = putup(spencer, {"name": "Randy"})
    check("put-up collected: the adder can't put them straight back up (daily)", again == [False, "daily"], again)

    # --- take down, tear down, and who can't ---------------------------------------------------------------
    putup(spencer, {"name": "Downer"})
    sim.advance(10)
    did = shazza.eval_json("Greenfields.Nemesis:TakeDown('Downer')")
    did_id = spencer.eval_json("(function() local p = Greenfields.Nemesis:Get('Downer') return p and p.putUps[1] and p.putUps[1].id end)()")
    forced = shazza.eval_json("{Greenfields.Store:Delete('wanted', %s)}" % L(did_id))
    sim.advance(10)
    check("put-up take down: someone else's TakeDown does nothing", did == 0 and status(bazza, "Downer") == "wanted", [did, status(bazza, "Downer")])
    check("put-up take down: a member can't delete someone else's poster", forced[:1] == [False] and status(spencer, "Downer") == "wanted", forced)
    did = spencer.eval_json("Greenfields.Nemesis:TakeDown('Downer')")
    sim.advance(10)
    gone = [status(c, "Downer") for c in sim.clients]
    check("put-up take down: the adder's TakeDown takes it down everywhere (v1.4.1 too)", did == 1 and gone == ["none"] * len(sim.clients), [did, gone])
    putup(shazza, {"name": "Tearaway"})
    sim.advance(10)
    torn = bazza.eval_json("Greenfields.Nemesis:TearDown('Tearaway')")
    sim.advance(10)
    gone = [status(c, "Tearaway") for c in sim.clients]
    check("put-up tear down: an officer's TearDown takes put-ups too", torn == 1 and gone == ["none"] * len(sim.clients), [torn, gone])

    # --- the face: up by name only (a hood), then the adder gets a look at them ----------------------------
    putup(spencer, {"name": "Facelessone"})
    sim.advance(10)
    hood = [is_hood(c, "Facelessone") for c in new]
    fid = spencer.eval_json("(function() local p = Greenfields.Nemesis:Get('Facelessone') return p and p.putUps[1].id end)()")
    rev0 = spencer.eval_json("Greenfields.Store:Rec('wanted', %s).r" % L(fid))
    t0doc = spencer.eval_json("Greenfields.Store:Get('wanted', %s).t" % L(fid))
    put(bazza, "target", stranger("Facelessone", race="Gnome", sex=3, **{"class": "MAGE"}))   # not the adder: no rewrite
    sim.advance(3)
    put(bazza, "target", None)
    sim.advance(5)
    check("put-up face: no face is a hood, and someone else's look doesn't touch my doc",
          hood == [True] * 3 and spencer.eval_json("Greenfields.Store:Rec('wanted', %s).r" % L(fid)) == rev0, [hood, rev0])
    put(spencer, "target", stranger("Facelessone", race="Gnome", sex=3, level=58, **{"class": "MAGE"}))
    sim.advance(10)
    faced = [c.eval_json("(function() local d = Greenfields.Store:Get('wanted', %s) return d and {d.r, d.c, d.s, d.l, d.t, d.m} end)()" % L(fid)) for c in new]
    check("put-up face: the adder's look fills the doc in, same id, same time, everywhere",
          faced == [["gnome", "MAGE", 3, 58, t0doc, 1]] * 3, faced)
    check("put-up face: the mugshot isn't a hood any more", [is_hood(c, "Facelessone") for c in new] == [False] * 3)
    rev1 = spencer.eval_json("Greenfields.Store:Rec('wanted', %s).r" % L(fid))
    put(spencer, "target", None)
    sim.advance(2)
    put(spencer, "target", stranger("Facelessone", race="Gnome", sex=3, level=60, **{"class": "MAGE"}))
    sim.advance(15)
    rev2 = spencer.eval_json("Greenfields.Store:Rec('wanted', %s).r" % L(fid))
    check("put-up face: done once, not on every look", rev1 != rev0 and rev2 == rev1, [rev0, rev1, rev2])
    put(spencer, "target", None)
    sim.advance(1)
    # a wrong guess: the adder's real look beats it
    putup(bazza, {"name": "Wrongface", "race": "Human", "class": "WARRIOR", "sex": 2})
    sim.advance(5)
    put(bazza, "target", stranger("Wrongface", race="Dwarf", sex=3, **{"class": "HUNTER"}))
    sim.advance(10)
    wf = everywhere("Wrongface", "{p.race, p.class, p.sex}")
    check("put-up face: a wrong pick is put right by the adder's own look", wf == [["dwarf", "HUNTER", 3]] * 3, wf)
    put(bazza, "target", None)
    bazza.eval_json("Greenfields.Nemesis:TakeDown('Wrongface')")
    sim.advance(1)

    # --- TargetInfo ------------------------------------------------------------------------------------------
    TI = "(function() local i, why = Greenfields.Nemesis:TargetInfo() return {i or false, why or false} end)()"
    put(spencer, "target", stranger("Lookalike", race="Human", **{"class": "PALADIN"}))
    sim.advance(0.5)
    ti = spencer.eval_json(TI)
    check("put-up TargetInfo: an enemy player, described",
          isinstance(ti, list) and ti and isinstance(ti[0], dict) and ti[0].get("name") == "Lookalike" and ti[0].get("race") == "human"
          and ti[0].get("class") == "PALADIN" and ti[0].get("sex") == 2 and ti[0].get("level") == 60
          and ti[0].get("guild") == "Darnassus Neighbourhood Watch", ti)
    spencer.Game.SetSecret("names", True)
    hid = spencer.eval_json(TI)
    spencer.Game.SetSecret("names", False)
    put(spencer, "target", "Davo")
    sim.advance(0.5)
    fr = spencer.eval_json(TI)
    put(spencer, "target", None)
    sim.advance(0.5)
    none = spencer.eval_json(TI)
    check("put-up TargetInfo: hidden, friendly, none", [hid, fr, none] == [[False, "hidden"], [False, "notenemy"], [False, "none"]], [hid, fr, none])

    # --- sightings: a put-up face seen about makes the little list --------------------------------------------
    put(shazza, "nameplate5", stranger("Twofold", race="Dwarf", sex=3, **{"class": "HUNTER"}))
    sim.advance(2)
    near = shazza.eval_json("(function() local f, _, shown = Greenfields.Nemesis:NearbyFrames() if not (f and f:IsShown()) then return {} end "
                            "local o = {} for _, e in ipairs(shown) do o[#o + 1] = e.name end return o end)()")
    check("put-up sighting: someone wanted by hand shows on the nearby list", isinstance(near, list) and "Twofold" in near, near)
    put(shazza, "nameplate5", None)
    sim.advance(70)

    # --- the form -------------------------------------------------------------------------------------------
    spencer.lua("Greenfields.UI:OpenMain('wanted')")
    sim.advance(1)
    click(spencer, "Greenfields.Nemesis.page.putBtn")
    sim.advance(0.5)
    form = spencer.eval_json("(function() local f = %s return f and {f:IsShown(), f.nameBox:GetText(), f.targetBtn:IsEnabled(), f.go:IsEnabled()} end)()" % W)
    check("put-up form: the header button opens it empty, no target, nothing to put up yet", form == [True, "", False, False], form)
    tip = hover(spencer, W + ".targetBtn")
    unhover(spencer, W + ".targetBtn")
    check("put-up form: the greyed-out Use my target says why", any("Target them first" in x for x in tip), tip)
    if scene_dir:
        spencer.MOCK.CheckLayout()
    render(spencer, "putup-empty", "GreenfieldsWantedPutUp")
    # held by its top: picking a race changes the class rows, and the chips mustn't jump under the mouse
    top0 = spencer.eval_json("(function() local f = %s local p = f:GetPoint() return {p, f:GetTop(), f:GetHeight()} end)()" % W)
    click(spencer, "(function() for _, b in ipairs(%s.raceChips) do if b.key == 'gnome' then return b end end end)()" % W)
    sim.advance(0.2)
    top1 = spencer.eval_json("(function() local f = %s return {f:GetTop(), f:GetHeight()} end)()" % W)
    click(spencer, "(function() for _, b in ipairs(%s.raceChips) do if b.key == 'none' then return b end end end)()" % W)
    sim.advance(0.2)
    check("put-up form: anchored by its top, so it grows down and the chips stay put",
          isinstance(top0, list) and top0[0] == "TOP" and isinstance(top1, list) and abs((top0[1] or 0) - (top1[0] or -1)) < 0.5, [top0, top1])
    # a target whose name's hidden greys the button; the name coming back lights it up without a re-target
    spencer.Game.SetSecret("names", True)
    put(spencer, "target", stranger("Lookalike", race="Human", **{"class": "PALADIN"}))
    sim.advance(0.5)
    hid_on = spencer.eval_json(W + ".targetBtn:IsEnabled()")
    spencer.Game.SetSecret("names", False)
    spencer.fire("UNIT_NAME_UPDATE", "target")
    sim.advance(0.2)
    back_on = spencer.eval_json(W + ".targetBtn:IsEnabled()")
    check("put-up form: Use my target comes back when the hidden name does", hid_on is False and back_on is True, [hid_on, back_on])
    put(spencer, "target", stranger("Lookalike", race="Human", **{"class": "PALADIN"}))
    sim.advance(0.5)
    on = spencer.eval_json(W + ".targetBtn:IsEnabled()")
    click(spencer, W + ".targetBtn")
    sim.advance(0.5)
    filled = spencer.eval_json("(function() local f = %s local on = {} for _, list in ipairs({f.raceChips, f.classChips, f.sexChips}) do "
                               "for _, b in ipairs(list) do if b.on then on[#on + 1] = tostring(b.key) end end end "
                               "local shownClasses = {} for _, b in ipairs(f.classChips) do if b:IsShown() then shownClasses[#shownClasses + 1] = b.key end end "
                               "return {f.nameBox:GetText(), f.info.race, f.info.class, f.info.sex, on, shownClasses, f.go:IsEnabled()} end)()" % W)
    human = spencer.eval_json("Greenfields.Nemesis:PutUpClasses('human')")
    check("put-up form: Use my target fills the name, race, class and sex",
          on is True and isinstance(filled, list) and filled[:4] == ["Lookalike", "human", "PALADIN", 2] and filled[4] == ["human", "PALADIN", "2"]
          and filled[6] is True, filled)
    check("put-up form: only the classes there's a face for with that race", isinstance(filled, list) and filled[5] == list(human or []) + ["none"],
          [filled and filled[5], human])
    mugged = spencer.eval_json("(function() local f, A = %s, Greenfields.WantedArt local m = A.mugs.human_paladin_m "
                               "local ulx, uly, _, lly, urx = f.mug:GetTexCoord() "
                               "return {f.mug:GetTexture() ~= nil, math.abs(ulx - m[2]) < 1e-6 and math.abs(urx - m[3]) < 1e-6 "
                               "and math.abs(uly - m[4]) < 1e-6 and math.abs(lly - m[5]) < 1e-6} end)()" % W)
    mugged = mugged == [True, True]
    check("put-up form: the preview shows their face", mugged is True, mugged)
    type_text(sim, spencer, obj(spencer, W + ".whyBox"), "Being Alliance at the Crossroads")
    if scene_dir:
        spencer.MOCK.CheckLayout()
    render(spencer, "putup-target", "GreenfieldsWantedPutUp")
    # a refusal shows in the form, in words
    type_text(sim, spencer, obj(spencer, W + ".nameBox"), "davo")
    sim.advance(0.5)
    click(spencer, W + ".go")
    sim.advance(0.5)
    err = spencer.eval_json("(function() local f = %s return {f:IsShown(), f.err:GetText(), f.err:IsShown()} end)()" % W)
    check("put-up form: a refusal shows inline and the form stays", isinstance(err, list) and err[0] is True and "one of ours" in (err[1] or "") and err[2] is True, err)
    render(spencer, "putup-refused", "GreenfieldsWantedPutUp")
    # Escape closes it
    spencer.MOCK.PressEscape()
    sim.advance(0.2)
    shut = spencer.eval_json(W + ":IsShown()")
    if shut:
        spencer.MOCK.PressEscape()
        sim.advance(0.2)
        shut = spencer.eval_json(W + ":IsShown()")
    check("put-up form: Escape closes it", shut is False, shut)
    main_up = spencer.eval_json("GreenfieldsMainFrame and GreenfieldsMainFrame:IsShown() and true or false")
    check("put-up form: after a refusal the box keeps the keyboard, so Escape shuts only the form", main_up is True, main_up)
    # opened with an enemy targeted, it starts filled in; success shuts it and shows the poster
    click(spencer, "Greenfields.Nemesis.page.putBtn")
    sim.advance(0.5)
    pre = spencer.eval_json("(function() local f = %s return {f.nameBox:GetText(), f.info.race, f.info.class} end)()" % W)
    check("put-up form: opened with an enemy targeted, it's filled in from them", pre == ["Lookalike", "human", "PALADIN"], pre)
    type_text(sim, spencer, obj(spencer, W + ".whyBox"), "Being Alliance at the Crossroads")
    scr0 = spencer.eval_json("(function() local s = Greenfields.Nemesis.page.scroll s:SetVerticalScroll(400) return s:GetVerticalScroll() end)()")
    click(spencer, W + ".go")
    sim.advance(2)
    scr1 = spencer.eval_json("Greenfields.Nemesis.page.scroll:GetVerticalScroll()")
    check("put-up form: success scrolls the page back to the top, where the new poster is", (scr0 or 0) > 0 and scr1 == 0, [scr0, scr1])
    after = spencer.eval_json("(function() local pg = Greenfields.Nemesis.page return {%s:IsShown(), Greenfields.UI:CurrentPage(), pg.sel, "
                              "pg.hero:IsShown() and pg.hero.entry and pg.hero.entry.name, pg.case.text:GetText()} end)()" % W)
    check("put-up form: success closes it and selects the new poster",
          isinstance(after, list) and after[:4] == [False, "wanted", "Lookalike", "Lookalike"], after)
    case = strip(after[4] if isinstance(after, list) and len(after) > 4 else "")
    check("put-up case file: 'Put up by Spencer: why', no 'Priors: 0'",
          "Put up by Spencer: Being Alliance at the Crossroads" in case and "Priors: 0" not in case, case)
    put(spencer, "target", None)
    sim.advance(1)
    if scene_dir:
        spencer.MOCK.CheckLayout()
    render(spencer, "putup-page")
    tip = hover(spencer, "Greenfields.Nemesis.page.hero")
    check("put-up tooltip: says who put them up and why, no 'Done over'",
          any("Put up by Spencer: Being Alliance at the Crossroads" in x for x in tip) and not any(x.startswith("Done over") for x in tip), tip)
    render(spencer, "putup-tooltip")
    unhover(spencer, "Greenfields.Nemesis.page.hero")
    # the slash: /gf wanted add [name]
    spencer.lua("SlashCmdList.GREENFIELDS('wanted add cheeky bugger')")
    sim.advance(0.5)
    sl = spencer.eval_json("(function() local f = %s return {f:IsShown(), f.nameBox:GetText(), f.whyBox:HasFocus() and true or false} end)()" % W)
    check("put-up slash: /gf wanted add <name> opens the form with the name in", sl[:2] == [True, "Cheeky"], sl)
    check("put-up form: opened with the name in, the Wanted for box has the keyboard", sl[2:] == [True], sl)
    spencer.lua(W + ":Hide()")
    spencer.lua("SlashCmdList.GREENFIELDS('wanted add Randy, the dwarf that camps the Crossroads')")
    sim.advance(0.5)
    rc = spencer.eval_json(W + ".nameBox:GetText()")
    check("put-up slash: punctuation after the name doesn't come with it", rc == "Randy", rc)
    spencer.lua(W + ":Hide()")
    # Enter in the box puts them up (here: refused), the box keeps the keyboard, Esc shuts only the form
    spencer.lua("SlashCmdList.GREENFIELDS('wanted add davo')")
    sim.advance(0.5)
    spencer.MOCK.UserKey(obj(spencer, W + ".whyBox"), "ENTER")
    sim.advance(0.2)
    en = spencer.eval_json("(function() local f = %s return {f:IsShown(), f.err:GetText() or '', f.whyBox:HasFocus() and true or false} end)()" % W)
    spencer.MOCK.PressEscape()
    sim.advance(0.2)
    esc = spencer.eval_json("{%s:IsShown(), GreenfieldsMainFrame:IsShown()}" % W)
    check("put-up form: Enter submits from the box, a refusal keeps the keyboard there, and Esc shuts only the form",
          isinstance(en, list) and en[0] is True and "one of ours" in en[1] and en[2] is True and esc == [False, True], [en, esc])
    # my own poster's already up: the preview doesn't promise another point
    spencer.lua("SlashCmdList.GREENFIELDS('wanted add Facelessone')")
    sim.advance(0.5)
    wt = spencer.eval_json(W + ".worth:GetText()")
    check("put-up form: the preview says so when my poster's already up on them", "already up" in str(wt) and "makes it" not in str(wt), wt)
    spencer.lua(W + ":Hide()")
    put(spencer, "target", stranger("Targetman", race="Dwarf", **{"class": "PRIEST"}))
    sim.advance(0.5)
    spencer.lua("SlashCmdList.GREENFIELDS('wanted add')")
    sim.advance(0.5)
    sl = spencer.eval_json("(function() local f = %s return {f:IsShown(), f.nameBox:GetText(), f.info.race} end)()" % W)
    check("put-up slash: /gf wanted add with no name takes the enemy target", sl == [True, "Targetman", "dwarf"], sl)
    # retype the name and hit Put them up straight away (before the debounced refresh): the target's
    # level and guild aren't the new name's
    type_text(sim, spencer, obj(spencer, W + ".nameBox"), "Freshface")
    click(spencer, W + ".go")
    sim.advance(1)
    ff = spencer.eval_json("(function() local p = Greenfields.Nemesis:Get('Freshface') local u = p and p.putUps[1] "
                           "local d = u and Greenfields.Store:Get('wanted', u.id) return d and {d.l or false, d.g or false} end)()")
    check("put-up form: a retyped name doesn't take the old target's level and guild", ff == [False, False], ff)
    spencer.eval_json("Greenfields.Nemesis:TakeDown('Freshface')")
    spencer.lua(W + ":Hide()")
    put(spencer, "target", None)
    help_text = spencer.eval_json("Greenfields.slash.wanted and Greenfields.slash.wanted.help")
    check("put-up slash: the help mentions add [name]", "add [name]" in str(help_text), help_text)

    # --- the poster menu: Take my poster down for the adder only ------------------------------------------
    sim.advance(10)

    def poster_menu(c):
        c.lua("Greenfields.UI:OpenMain('wanted', 'Lookalike')")
        sim.advance(1)
        click(c, "Greenfields.Nemesis.page.hero", "RightButton")
        sim.advance(0.2)
        rows = menu_rows(c)
        c.lua("if GreenfieldsMenu then GreenfieldsMenu:Hide() end")
        return rows

    ms = {c.name: poster_menu(c) for c in new}
    foot = {c.name: strip(c.eval_json("Greenfields.Nemesis.page.case.foot:GetText()")) for c in (spencer, shazza)}
    check("put-up case file: only the adder is told to right-click to take their poster down",
          "Right-click" in foot["Spencer"] and "Right-click" not in foot["Shazza"], foot)
    check("put-up menu: the adder gets Take my poster down",
          "Take my poster down" in ms["Spencer"] and not any(x.startswith("Wasn't them") for x in ms["Spencer"]), ms["Spencer"])
    check("put-up menu: nobody else does (the officer still tears down)",
          "Take my poster down" not in ms["Bazza"] and "Tear the poster down (officer)" in ms["Bazza"] and "Take my poster down" not in ms["Shazza"],
          ms)
    spencer.lua("Greenfields.UI:OpenMain('wanted', 'Lookalike')")
    sim.advance(1)
    click(spencer, "Greenfields.Nemesis.page.hero", "RightButton")
    sim.advance(0.2)
    spencer.lua_hw("for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() and r.text:GetText() == 'Take my poster down' then r:Click() break end end")
    sim.advance(10)
    gone = [status(c, "Lookalike") for c in sim.clients]
    check("put-up menu: Take my poster down takes it down everywhere", gone == ["none"] * len(sim.clients), gone)
    for c in sim.clients:
        c.lua("Greenfields.UI:HideMain()")

    # --- a day on: daily's done ---------------------------------------------------------------------------
    sim.epoch += 86400 + 60
    sim.advance(5)
    later = [putup(spencer, {"name": "Randy"}), putup(spencer, {"name": "Dailyman"})]
    sim.advance(10)
    check("put-up daily: a day later the adder can put them up again (collected, and taken down)",
          [x[:1] for x in later] == [[True], [True]] and status(bazza, "Randy") == "wanted", later)

    # --- a copy that missed a tear-down doesn't put the poster back up with a face fill-in ------------------
    def run_wide(c, tag):
        rep = collect_client_report(c)
        check("put-up: no Lua errors on " + tag, not rep["errors"] and not rep["addonErrors"], (rep["errors"] + rep["addonErrors"])[:3])
        check("put-up: nothing blocked on " + tag, not rep["forbidden"], rep["forbidden"][:3])
        check("put-up: no secret misuse on " + tag, not rep.get("taint"), (rep.get("taint") or [])[:3])
        tm = (rep.get("timers") or {}).get("max") or 0
        check("put-up: timers within budget on %s (peak %d <= 50)" % (tag, tm), tm <= 50, rep.get("timers"))
        lay = [x for x in rep.get("layoutIssues", []) if "NemesisUI.lua" in json.dumps(x)]
        check("put-up: no layout problems in NemesisUI on " + tag, not lay, lay[:3])

    putup(shazza, {"name": "Mate"})
    sim.advance(10)
    run_wide(shazza, "Shazza (before logging off)")
    shazza.online = False
    torn = bazza.eval_json("Greenfields.Nemesis:TearDown('Mate')")
    sim.advance(10)
    held = shazza.eval_json("Greenfields.Nemesis:Get('Mate') and Greenfields.Nemesis:Get('Mate').status")
    _login = sim.login
    mate = stranger("Mate", race="Human", **{"class": "MAGE"})

    def login_and_look(nc, ui_reload=False):
        _login(nc, ui_reload=ui_reload)
        sim.schedule(5, lambda: put(nc, "target", mate))
    sim.login = login_and_look
    try:
        reload_client(sim, res, shazza, report=False)
    finally:
        del sim.login
    shazza = sim.by_name["Shazza"]
    shazza.set_scenario("wanted-putup")
    new[2] = shazza
    sim.advance(150)
    put(shazza, "target", None)
    sim.advance(2)
    back = [status(c, "Mate") for c in sim.clients]
    check("put-up face: a copy that missed an officer's tear-down doesn't put the poster back up (no fill-in just after login)",
          torn == 1 and held == "wanted" and back == ["none"] * len(sim.clients), [torn, held, back])

    # --- the whole run -------------------------------------------------------------------------------------
    for c in sim.clients:
        run_wide(c, c.name + (" (v1.4.1)" if c is kev else ""))
    return sim


def scenario_sixty(res, render_dir):
    """Level 60 (Modules/Sixty*.lua): the ceremony when you ding, the street's fireworks and Grats, the
    Sixty Club in the Hall of Fame, a ceremony waiting out a fight, and the one you missed."""
    sc = res.scenario("sixty")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("sixty: %s (got %r)" % (name, got))

    sim = Sim(3, "sixty")
    spencer, bazza, shazza = sim.clients[:3]
    spencer.Game.SetLevel(59)
    shazza.Game.SetLevel(59)
    for c in sim.clients:
        c.set_scenario("sixty")
        sim.login(c)
    sim.advance(30)

    def level(name, lvl):
        for c in sim.clients:
            c.Game.SetMemberField(name, "level", lvl)
            c.fire("GUILD_ROSTER_UPDATE", False)

    # everyone's under 60 but Bazza, who got there first (and has no date: before the books)
    members = spencer.eval_json("(function() local out = {} for k in pairs(Greenfields.Roster:All()) do out[#out + 1] = k end return out end)()")
    for n in members:
        for c in sim.clients:
            c.Game.SetMemberField(n, "level", 60 if n == bazza.name else (59 if n in (spencer.name, shazza.name) else 52))
    for c in sim.clients:
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(30)
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

    def now(c):
        return c.eval_json("GetServerTime()")

    # nine days of dings in Spencer's books, quick early and slow late
    start = now(spencer) - 9 * 86400
    spencer.lua("local b = Greenfields.cdb.books b.floor = { l = 1, t = %d } b.dings = {} "
                "local t = %d for l = 2, 59 do t = t + math.floor(300 + l * l * 10) b.dings[l] = t end" % (start, start))
    spencer.lua("local s = Greenfields.cdb.stats s.quests = 412 s.deaths_total = 37 s.jumps = 18204")
    spencer.MOCK["played"] = 4 * 86400 + 7 * 3600

    cer = "_G.GreenfieldsSixty"
    banner = ("(function() for _, f in ipairs({UIParent:GetChildren()}) do if f.grats and f.medal and f:IsShown() "
              "then return f end end end)()")

    # --- the ding --------------------------------------------------------------------------
    sim.chat_routed.clear()
    spencer.Game.SetLevel(60)
    level(spencer.name, 60)
    sim.advance(1)
    m = spencer.eval_json("Greenfields.cdb.sixty")
    check("ding: written down", isinstance(m, dict) and isinstance(m.get("t"), (int, float)), m)
    check("ding: 2nd in Greenfields, after Bazza", m and m.get("n") == 2, m and m.get("n"))
    check("ding: no ceremony over the game's own ding", spencer.eval_json(cer + " == nil or not " + cer + ":IsShown()") is True)
    sim.advance(3)
    check("ding: the ceremony comes up", spencer.eval_json(cer + " and " + cer + ":IsShown()") is True)
    played = spencer.MOCK["sounds"]["Interface\\AddOns\\Greenfields\\Media\\sound\\sixty_fanfare.ogg"]
    check("ding: the fanfare plays", played == 1, played)
    sim.advance(7)
    m = spencer.eval_json("Greenfields.cdb.sixty")
    check("ding: /played lands", m.get("p") == 4 * 86400 + 7 * 3600, m.get("p"))
    tiles = spencer.eval_json("(function() local f = GreenfieldsSixty local out = {} for i = 1, f.tileCount do "
                              "out[i] = {f.tiles[i].value:GetText(), f.tiles[i].label:GetText()} end return out end)()")
    check("ding: the numbers count up to the real ones",
          tiles and tiles[0][0] == "4d 7h" and ["9", "Days on the road"] in tiles and ["412", "Quests handed in"] in tiles
          and ["18,204", "Jumps, for some reason"] in tiles, tiles)
    words = spencer.eval_json("(function() local f = GreenfieldsSixty return {f.made:GetText(), f.place:GetText(), "
                              "f.climbNote:GetText(), f.chart:IsShown(), f.chart.shown} end)()")
    check("ding: made it, 2nd, and the climb", words and words[0] == "Made it." and words[1].startswith("2nd in Greenfields")
          and words[2] == "Level 1 to 60 in 9 days" and words[3] is True and words[4] == 120, words)
    if scene_dir:
        sp = os.path.join(scene_dir, "sixty-ceremony.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "sixty-ceremony.png"), crop_frame="(screen)")

    # --- the street --------------------------------------------------------------------------
    b = bazza.eval_json("(function() local f = %s return f and {f.title:GetText(), f.sub:GetText(), f.line:GetText()} end)()" % banner)
    check("street: fireworks on Bazza's screen", b is not None and spencer.name in b[0] and "60" in b[0], b)
    check("street: it knows the order and the /played", b and "2nd in Greenfields to 60" in b[1] and "4d 7h played" in b[1], b)
    check("street: the Watch's line rides along, without saying the name twice", b and b[2] and spencer.name not in b[2], b)
    short = bazza.MOCK["sounds"]["Interface\\AddOns\\Greenfields\\Media\\sound\\sixty_short.ogg"]
    check("street: the first bars of the fanfare", short == 1, short)
    row = bazza.eval_json("(function() for _, e in ipairs(Greenfields.Feed:Recent(10)) do if e.kind == 'level' then return e.text end end end)()")
    check("street: the ding's still in the Watch", row is not None and spencer.name in row, row)
    if scene_dir:
        sp = os.path.join(scene_dir, "sixty-street.json")
        queue_render(res, bazza, export_scene(bazza, sp), sp, os.path.join(render_dir, "sixty-street.png"), crop_frame="(screen)")
    bazza.lua("local f = %s f.grats:Click()" % banner)
    sim.advance(1)
    grats = [x for x in sim.chat_routed if x["from"] == bazza.name and x["chatType"] == "GUILD"]
    check("street: Grats says it in guild chat", len(grats) == 1 and spencer.name in grats[0]["text"], grats)
    check("street: one Grats a banner", bazza.eval_json("(function() local f = %s return f.grats:IsEnabled() end)()" % banner) is False)

    # --- the buttons -------------------------------------------------------------------------
    spencer.lua("GreenfieldsSixty.tell:Click()")
    sim.advance(1)
    told = [x for x in sim.chat_routed if x["from"] == spencer.name and x["chatType"] == "GUILD"]
    check("tell the guild: one line in guild chat", len(told) == 1, told)
    spencer.lua("GreenfieldsSixty.frameIt:Click()")
    sim.advance(0.2)
    check("frame it: no buttons in the shot", spencer.eval_json("GreenfieldsSixty.done:GetAlpha()") == 0)
    sim.advance(1)
    check("frame it: a screenshot, then the buttons are back",
          spencer.MOCK["screenshots"] == 1 and spencer.eval_json("GreenfieldsSixty.done:GetAlpha()") == 1, spencer.MOCK["screenshots"])
    spencer.lua("GreenfieldsSixty.done:Click()")
    sim.advance(1)
    check("done: it goes", spencer.eval_json(cer + ":IsShown()") is False)
    check("done: and the music fades", (spencer.MOCK["soundsStopped"] or 0) >= 1)

    # --- a fight ------------------------------------------------------------------------------
    spencer.lua("SlashCmdList.GREENFIELDS('sixty')")
    sim.advance(1)
    check("/gf sixty plays it again", spencer.eval_json(cer + ":IsShown()") is True)
    spencer.Game.SetCombat(True)
    sim.advance(1)
    check("a fight takes it down", spencer.eval_json(cer + ":IsShown()") is False)
    spencer.Game.SetCombat(False)

    shazza.MOCK["played"] = 5 * 86400
    shazza.Game.SetCombat(True)
    bazza.Game.SetCombat(True)
    shazza.Game.SetLevel(60)
    level(shazza.name, 60)
    sim.advance(6)
    check("in a fight: the ceremony waits", shazza.eval_json(cer + " == nil or not " + cer + ":IsShown()") is True)
    check("in a fight: so does the street's banner",
          bazza.eval_json("(function() local f = %s return f and f.key end)()" % banner) != shazza.name)
    shazza.Game.SetCombat(False)
    bazza.Game.SetCombat(False)
    sim.advance(4)
    check("fight over: the ceremony", shazza.eval_json(cer + " and " + cer + ":IsShown()") is True)
    check("fight over: the banner", bazza.eval_json("(function() local f = %s return f and f.key end)()" % banner) == shazza.name)
    check("Shazza's 3rd", shazza.eval_json("Greenfields.cdb.sixty.n") == 3, shazza.eval_json("Greenfields.cdb.sixty.n"))
    shazza.lua("GreenfieldsSixty:Hide()")

    # --- the Sixty Club ---------------------------------------------------------------------
    sim.advance(45)    # profiles go round
    s6 = bazza.eval_json("(function() local p = Greenfields.Profile:Get('%s') return p and p.sixty end)()" % spencer.name)
    check("club: Spencer's 60 is in his profile, everywhere", s6 and s6.get("t") == m.get("t") and s6.get("n") == 2
          and s6.get("f") == 1 and s6.get("p") == 4 * 86400 + 7 * 3600, s6)
    club = bazza.eval_json("(function() local out = {} for _, e in ipairs(Greenfields.Sixty:Club()) do "
                           "out[#out + 1] = {e.key, e.place or 0} end return out end)()")
    check("club: in order, the undated last", club == [[spencer.name, 2], [shazza.name, 3], [bazza.name, 0]], club)
    bazza.lua("Greenfields.UI:OpenMain('fame', 'sixty')")
    sim.advance(1)
    rows = bazza.eval_json("(function() local v = Greenfields.UI.pages.fame.frame v = v and v.views and v.views.sixty "
                           "if not v then return nil end local out = {} for i = 1, v.rowCount do local r = v.rows[i] "
                           "out[i] = {r.place:GetText(), r.when:GetText(), r.how:GetText()} end return out end)()")
    check("club: the tab shows them", rows and len(rows) == 3 and rows[0][0] == "2" and "9 days" in rows[0][2]
          and rows[2][0] == "", rows)
    if scene_dir:
        sp = os.path.join(scene_dir, "sixty-club.json")
        queue_render(res, bazza, export_scene(bazza, sp), sp, os.path.join(render_dir, "sixty-club.png"))
    bazza.lua("Greenfields.UI:HideMain()")

    # --- the one you missed ------------------------------------------------------------------
    bazza.lua("Greenfields.cdb.sixty = {} Greenfields.Fire(Greenfields, 'GF_LOGIN')")
    sim.advance(16)
    check("missed: no ding in the books, no ceremony", bazza.eval_json(cer + " == nil or not " + cer + ":IsShown()") is True)
    when = now(bazza) - 5 * 3600
    bazza.lua("Greenfields.cdb.books.dings[60] = %d Greenfields.cdb.sixty = {} Greenfields.Fire(Greenfields, 'GF_LOGIN')" % when)
    sim.advance(16)
    late = bazza.eval_json("(function() local f = GreenfieldsSixty return f and f:IsShown() and {f.made:GetText(), "
                           "Greenfields.cdb.sixty.t, Greenfields.cdb.sixty.late} end)()")
    check("missed: the ceremony you should have had", late and late[0] == "Made it. A while back." and late[1] == when and late[2] is True, late)
    sim.advance(7)
    if scene_dir:
        sp = os.path.join(scene_dir, "sixty-missed.json")
        queue_render(res, bazza, export_scene(bazza, sp), sp, os.path.join(render_dir, "sixty-missed.png"), crop_frame="(screen)")
    bazza.lua("GreenfieldsSixty:Hide() Greenfields.Fire(Greenfields, 'GF_LOGIN')")
    sim.advance(16)
    check("missed: once only", bazza.eval_json(cer + ":IsShown()") is False)

    # --- the rules ------------------------------------------------------------------------------
    old = bazza.eval_json("Greenfields.Sixty:Heard('%s', { t = GetServerTime() - 7200 })" % shazza.name)
    check("old news gets no fireworks", old is False, old)
    bazza.lua("Greenfields.db.settings.sixtyBanners = false")
    off = bazza.eval_json("Greenfields.Sixty:Heard('%s', { t = GetServerTime() })" % shazza.name)
    check("fireworks off: the Watch keeps its sign", off is False, off)
    bazza.lua("Greenfields.db.settings.sixtyBanners = true")
    stranger = bazza.eval_json("Greenfields.Sixty:Heard('Randomguy', { t = GetServerTime() })")
    check("not a guildie: nothing", stranger is False, stranger)
    v = bazza.eval_json("(function() local V = Greenfields.Store.defs.profile.validate "
                        "return {V(nil, {sixty = {t = 5, p = 6, f = 1, s = 2, n = 3}}), V(nil, {sixty = {t = 'x'}}), "
                        "V(nil, {sixty = {zz = 1}}), V(nil, {sixty = 7})} end)()")
    check("profile: a junk 60 is turned away", v == [True, False, False, False], v)
    spencer.lua("SlashCmdList.GREENFIELDS('sixty test')")
    sim.advance(8)
    prev = spencer.eval_json("(function() local f = GreenfieldsSixty return {f:IsShown(), f.tell:IsShown(), f.notes:GetText()} end)()")
    check("/gf sixty test: a preview, and it can't tell the guild", prev[0] is True and prev[1] is False and "preview" in prev[2], prev)
    if scene_dir:
        sp = os.path.join(scene_dir, "sixty-preview.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "sixty-preview.png"), crop_frame="(screen)")
    spencer.lua("GreenfieldsSixty:Hide()")

    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
    sc["time"] = round(time.time() - t0, 1)
    return sim

def scenario_nearby(res, render_dir):
    """Most Wanted's lookout (Modules/NemesisNearby.lua): a pack of wanted enemies makes one small list,
    not a pile of signs. A click targets them and marks them (skull first) through a secure button,
    never from addon code; a fight never touches a secure button; a guildie's word shows too."""
    sc = res.scenario("nearby")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("nearby: %s (got %r)" % (name, got))

    sim = Sim(3, "nearby")
    spencer, bazza, shazza = sim.clients[:3]
    for c in sim.clients:
        c.set_scenario("nearby")
        sim.login(c)
    sim.advance(60)
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

    mine = spencer.eval_json("UnitFactionGroup('player')")
    enemy = "Horde" if mine == "Alliance" else "Alliance"
    for c in sim.clients:
        c.lua("Greenfields.db.settings.wantedAsk = false")

    def stranger(name, **kw):
        rec = {"name": name, "race": "NightElf", "class": "ROGUE", "faction": enemy, "level": 60, "sex": 2,
               "guid": "Player-1-0B22%04X" % (sum(map(ord, name)) % 65536), "guildName": "Darnassus Neighbourhood Watch"}
        rec.update(kw)
        return rec

    def put(c, token, rec):
        c.Game.SetUnit(token, c.rt.execute("return " + to_lua(rec)) if rec is not None else None)

    pack = [stranger("Thrandor", targets=spencer.name),
            stranger("Brightblade", race="Human", targets=spencer.name, **{"class": "PALADIN"}),
            stranger("Fizzlecrank", race="Gnome", sex=3, targets=spencer.name, **{"class": "WARLOCK"}),
            stranger("Moonwhisper", targets=spencer.name, **{"class": "DRUID"})]
    names = [p["name"] for p in pack]

    # --- a pack of four does Spencer over: all four go on the poles ------------------------------
    for i, p in enumerate(pack):
        put(spencer, "nameplate%d" % (i + 1), p)
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(5)
    spencer.Game.Release()
    spencer.Game.Resurrect()
    for i in range(len(pack)):
        put(spencer, "nameplate%d" % (i + 1), None)
    sim.advance(15)
    wanted = bazza.eval_json("(function() local out = {} for _, n in ipairs(%s) do local p = Greenfields.Nemesis:Get(n) "
                             "out[#out + 1] = p and p.status or 'none' end return out end)()" % to_lua(names))
    check("setup: the pack's all wanted on Bazza's board", wanted == ["wanted"] * 4, wanted)

    def frames(c):
        return "local f, slots, shown = Greenfields.Nemesis:NearbyFrames() "

    def listed(c):
        return c.eval_json("(function() " + frames(c) + "if not (f and f:IsShown()) then return nil end local out = {} "
                           "for i, e in ipairs(shown) do local r = f.rows[i] out[#out + 1] = { n = e.name, m = e.here and e.mark or 0, "
                           "here = e.here and true or false, gone = e.gone and true or false, a = math.floor(r:GetAlpha() * 100 + 0.5), "
                           "right = r.right:GetText() } end return out end)()")

    def slot(c, i):
        return c.eval_json("(function() " + frames(c) + "local b = slots[%d] if not b then return nil end "
                           "return { shown = b:IsShown(), macro = b:GetAttribute('macrotext1'), type = b:GetAttribute('type1'), "
                           "prot = (b:IsProtected()) } end)()" % i)

    def signs(c):
        return c.eval_json("(function() local n = 0 for _, f in ipairs({UIParent:GetChildren()}) do "
                           "if f.signs and f.title and f:IsShown() and (f.title:GetText() or ''):find('^WANTED') then n = n + 1 end end return n end)()")

    def forbidden(c):
        return [f.get("what") for f in collect_client_report(c)["forbidden"]]

    def target(c):
        return c.eval_json("UnitName('target')")

    # --- three of them walk up on Bazza: one small list, no pile of signs, nothing marked yet ------
    for i, p in enumerate(pack[:3]):
        put(bazza, "nameplate%d" % (i + 1), dict(p, targets=None))
    sim.advance(1)
    rows = listed(bazza)
    check("list: one row each, skull first", rows and [(r["n"], r["m"]) for r in rows] == [("Thrandor", 8), ("Brightblade", 7), ("Fizzlecrank", 6)], rows)
    check("list: no road signs for a sighting", signs(bazza) == 0, signs(bazza))
    h = bazza.eval_json("(function() " + frames(bazza) + "return math.floor(f:GetHeight() + 0.5) end)()")
    check("list: small (three rows under 100 high)", h is not None and h < 100, h)
    b1 = bazza.eval_json("Greenfields.Nemesis:Get('Thrandor').bounty")
    check("list: the bounty on each row", rows and rows[0]["right"] == ("%d pt%s" % (b1, "" if b1 == 1 else "s")), [rows and rows[0]["right"], b1])
    check("marks: nobody's marked till you click", [bazza.Game.MarkOf(n) for n in names[:3]] == [None] * 3, [bazza.Game.MarkOf(n) for n in names[:3]])
    s1 = slot(bazza, 1)
    check("click: row 1 has a secure button, set to target and skull Thrandor",
          s1 and s1["shown"] and s1["prot"] and s1["type"] == "macro" and s1["macro"] == "/targetexact Thrandor\n/tm [@target,harm,nodead] !8", s1)
    over = bazza.eval_json("(function() " + frames(bazza) + "local r, b = f.rows[2], slots[2] local s = r:GetEffectiveScale() / UIParent:GetEffectiveScale() "
                           "return { math.abs(r:GetLeft() * s - b:GetLeft()) < 1 and math.abs(r:GetTop() * s - b:GetTop()) < 1, "
                           "math.abs(r:GetWidth() * s - b:GetWidth()) < 1 } end)()")
    check("click: the secure buttons sit right over their rows", over == [True, True], over)
    if scene_dir:
        sp = os.path.join(scene_dir, "nearby-list.json")
        queue_render(res, bazza, export_scene(bazza, sp), sp, os.path.join(render_dir, "nearby-list.png"), crop_frame="(screen)")

    # --- clicks: target and mark, and a second click never takes the mark off -----------------------
    bazza.lua("select(2, Greenfields.Nemesis:NearbyFrames())[1]:Click('LeftButton')")
    sim.advance(0.5)
    check("click: Thrandor's targeted", target(bazza) == "Thrandor", target(bazza))
    check("click: and wearing the skull", bazza.Game.MarkOf("Thrandor") == 8, bazza.Game.MarkOf("Thrandor"))
    bazza.lua("select(2, Greenfields.Nemesis:NearbyFrames())[1]:Click('LeftButton')")
    sim.advance(0.5)
    check("click: again, and the skull stays on", bazza.Game.MarkOf("Thrandor") == 8, bazza.Game.MarkOf("Thrandor"))
    bazza.lua("select(2, Greenfields.Nemesis:NearbyFrames())[2]:Click('LeftButton')")
    sim.advance(0.5)
    check("click: row 2 targets Brightblade and crosses him", target(bazza) == "Brightblade" and bazza.Game.MarkOf("Brightblade") == 7,
          [target(bazza), bazza.Game.MarkOf("Brightblade")])
    check("click: Greenfields never called SetRaidTarget itself", not any("SetRaidTarget" in (w or "") for w in forbidden(bazza)), forbidden(bazza))
    check("click: counted for the doctor", bazza.eval_json("Greenfields.Nemesis.diag.clicks") == 3, bazza.eval_json("Greenfields.Nemesis.diag.clicks"))
    bazza.lua("select(2, Greenfields.Nemesis:NearbyFrames())[3]:Click('RightButton')")
    sim.advance(0.5)
    check("right-click: their poster", bazza.eval_json("Greenfields.UI:CurrentPage()") == "wanted" and target(bazza) == "Brightblade",
          [bazza.eval_json("Greenfields.UI:CurrentPage()"), target(bazza)])
    bazza.lua("Greenfields.UI:HideMain()")

    # --- a fight: the rows stay put, nothing secure is touched, the new one waits for the end -----
    bazza.Game.SetCombat(True)
    sim.advance(1)
    put(bazza, "nameplate4", dict(pack[3], targets=bazza.name))
    sim.advance(1)
    put(bazza, "nameplate2", None)
    put(bazza, "target", None)          # the click left him targeted: now he's really out of sight
    sim.advance(25)
    rows = listed(bazza)
    check("fight: someone gone stays, greyed out, and nobody moves",
          rows and [(r["n"], r["gone"]) for r in rows] == [("Thrandor", False), ("Brightblade", True), ("Fizzlecrank", False), ("Moonwhisper", False)], rows)
    check("fight: gone says so", rows and rows[1]["right"] == "gone" and rows[1]["a"] < 50, rows and rows[1])
    s4 = slot(bazza, 4)
    check("fight: the one who turned up mid-fight has no secure button yet", s4 is None or not s4["shown"], s4)
    check("fight: row 2's button is still Brightblade's (it can't change in a fight)",
          (slot(bazza, 2) or {}).get("macro", "").startswith("/targetexact Brightblade"), slot(bazza, 2))
    check("fight: no secure frame touched", not forbidden(bazza), forbidden(bazza))
    bazza.Game.SetCombat(False)
    sim.advance(1.5)
    rows = listed(bazza)
    check("after: the list closes up", rows and [r["n"] for r in rows] == ["Thrandor", "Fizzlecrank", "Moonwhisper"], rows)
    s3 = slot(bazza, 3)
    check("after: the new one can be clicked now, with the next mark (moon)",
          s3 and s3["shown"] and s3["macro"] == "/targetexact Moonwhisper\n/tm [@target,harm,nodead] !5", s3)
    s4 = slot(bazza, 4)
    check("after: the spare button's put away", s4 is None or not s4["shown"], s4)

    # --- a guildie's word: Shazza spots Brightblade in the zone ----------------------------------
    put(shazza, "nameplate1", dict(pack[3], targets=None))
    sim.advance(3)
    check("heard: another zone's sighting stays off the list", "Moonwhisper" in [r["n"] for r in (listed(bazza) or [])]
          and all(r["here"] for r in (listed(bazza) or [])), listed(bazza))
    put(shazza, "nameplate1", None)
    bazza.Game.SetZone(shazza.eval_json("GetZoneText()"))
    put(shazza, "nameplate1", dict(pack[1], targets=None))
    sim.advance(3)
    rows = listed(bazza)
    heard = [r for r in (rows or []) if r["n"] == "Brightblade"]
    check("heard: Shazza's sighting joins Bazza's list, at the end, unmarked",
          heard and not heard[0]["here"] and heard[0]["m"] == 0 and rows[-1]["n"] == "Brightblade", rows)
    i = [r["n"] for r in rows].index("Brightblade") + 1 if heard else 1
    sh = slot(bazza, i)
    check("heard: a click just targets (they mightn't be in reach)", sh and sh["macro"] == "/targetexact Brightblade", sh)
    put(shazza, "nameplate1", None)

    # --- everyone gone: the list goes, and so do the secure buttons ---------------------------------
    for n in range(1, 5):
        put(bazza, "nameplate%d" % n, None)
    put(bazza, "target", None)
    sim.advance(70)
    check("gone: the list goes", listed(bazza) is None, listed(bazza))
    left = [k for k in range(1, 6) if (slot(bazza, k) or {}).get("shown")]
    check("gone: no secure buttons left over", left == [], left)

    # --- settings: no marks, no list ----------------------------------------------------------------
    bazza.lua("Greenfields.db.settings.wantedMarks = false")
    put(bazza, "nameplate1", dict(pack[0], targets=None))
    sim.advance(1)
    check("settings: marks off, a click just targets", (slot(bazza, 1) or {}).get("macro") == "/targetexact Thrandor", slot(bazza, 1))
    bazza.lua("Greenfields.db.settings.wantedMarks = true")
    put(bazza, "nameplate1", None)
    sim.advance(70)
    bazza.lua("Greenfields.db.settings.wantedSightings = false")
    put(bazza, "nameplate1", dict(pack[0], targets=None))
    sim.advance(2)
    check("settings: sighting alerts off, no list", listed(bazza) is None, listed(bazza))
    bazza.lua("Greenfields.db.settings.wantedSightings = true")
    put(bazza, "nameplate1", None)
    sim.advance(70)

    # --- in a raid without lead or assist the marks aren't yours: a click just targets ---------------
    members = [{"name": spencer.name, "rank": 2}, {"name": bazza.name, "rank": 0}, {"name": shazza.name, "rank": 0}]
    bazza.Game.SetGroup(bazza.rt.execute("return " + to_lua({"kind": "raid", "category": 1, "members": members})))
    put(bazza, "nameplate1", dict(pack[0], targets=None))
    sim.advance(2)
    check("raid: no assist, no /tm", (slot(bazza, 1) or {}).get("macro") == "/targetexact Thrandor", slot(bazza, 1))
    put(bazza, "nameplate1", None)
    bazza.Game.SetGroup(None)
    sim.advance(70)

    # --- the preview ------------------------------------------------------------------------------
    spencer.lua("SlashCmdList.GREENFIELDS('wanted nearby')")
    sim.advance(0.5)
    rows = listed(spencer)
    check("preview: three made-up rows", rows and len(rows) == 3, rows)
    check("preview: no secure buttons for made-up names", not any((slot(spencer, k) or {}).get("shown") for k in range(1, 4)))
    if scene_dir:
        sp = os.path.join(scene_dir, "nearby-preview.json")
        queue_render(res, spencer, export_scene(spencer, sp), sp, os.path.join(render_dir, "nearby-preview.png"), crop_frame="(screen)")
    sim.advance(16)
    check("preview: goes by itself", listed(spencer) is None, listed(spencer))

    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], rep["errors"] + rep["addonErrors"])
        check("nothing blocked on " + c.name, not rep["forbidden"], rep["forbidden"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def pugs_fixes(res, check):
    """The review's pug fixes, on three fresh clients of their own (Spencer GM, Bazza officer, Shazza
    member) so every part starts clean: replies (yes wins, a soft no's a week off, a hard no is Don't whisper,
    Allow whispers), whispers the game blocks or swallows taken back, the send-time re-check, the Book rebuilt
    for names and GUIDs, the INFORM's GUID, invites still out, the raid that's on now, the login settle,
    what the Book trusts, coming back to the same group, and the card, menu and panel fixes. Check names
    start with the finding they lock in."""
    L = to_lua
    fx = Sim(3, "pugs-fixes")
    fx.boot(stagger=3, settle=60)       # a minute in: still inside the 2-minute settle (D8)
    for c in fx.clients:
        c.set_scenario("pugs-fixes")
    spencer, bazza, shazza = fx.clients[:3]
    PR, RP = "GreenfieldsPugPrompt", "GreenfieldsRingPanel"
    PAGE = "Greenfields.UI.pages.roster.frame"
    V = PAGE + ".views.pugs"
    DM = {"name": "Deadmines", "type": "party", "difficultyID": 1, "difficultyName": "Normal", "maxPlayers": 5,
          "instanceID": 36, "groupSize": 5}

    def ev(c, expr):
        return c.eval_json(expr)

    def lst(v):
        return v if isinstance(v, list) else []

    def tbl(v):
        return v if isinstance(v, dict) else {}

    def hw(c, code):
        r = c.lua_hw(code)
        return r[-1] if isinstance(r, tuple) else r

    def rate(c, x, v=1):
        return c.eval_json("{Greenfields.Pugs:Rate(%s, %s)}" % (L(x), L(v)))

    def click(c, expr, button="LeftButton"):
        obj = c.rt.eval("function() return %s end" % expr)()
        return c.MOCK.UserClick(obj, button)

    def strip(s):
        return re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", str(s or ""))

    def whispers(c):
        return [m for m in c.jsonv(c.MOCK.chatLog) if m.get("chatType") == "WHISPER"]

    def sent_to(c, n0):
        # whispers that really went (not blocked, not swallowed)
        return [m.get("target") for m in whispers(c)[n0:] if not m.get("blocked")]

    def ring(c, ids):
        return hw(c, "Greenfields.Pugs:Book() local s, why, left, sk = Greenfields.Pugs:Ring(%s) "
                     "return tostring(s) .. ':' .. tostring(why) .. ':' .. #left .. ':' .. table.concat(sk or {}, ',')" % L(ids))

    def cands(c, opts=None):
        return lst(c.eval_json("(function() local o = {} for _, e in ipairs(Greenfields.Pugs:RingCandidates(%s)) do o[#o + 1] = e.id end "
                               "return o end)()" % L(opts or {})))

    def counts(c, i):
        return c.eval_json("(function() local e = Greenfields.Pugs:Get(%s) return e and e.n or 0 end)()" % L(i))

    def all_counts(i):
        return [counts(c, i) for c in fx.clients]

    def status(c, i):
        return c.eval_json("Greenfields.Pugs:RingStatus(%s)" % L(i))

    def has(c, table, i):
        return c.eval_json("GreenfieldsDB.pugs.%s[%s] ~= nil" % (table, L(i)))

    def ticked(c):
        return lst(c.eval_json("GreenfieldsRingPanel:Ticked()"))

    def note(c):
        return strip(c.eval_json(RP + ".note:GetText()"))

    def panel_row(c, i):
        return c.eval_json("(function() for n, r in ipairs(GreenfieldsRingPanel.rows) do if r:IsShown() and r.item and r.item.id == %s "
                           "then return n end end end)()" % L(i))

    def panel_status(c, i):
        return strip(c.eval_json("(function() for _, r in ipairs(GreenfieldsRingPanel.rows) do if r:IsShown() and r.item and r.item.id == %s "
                                 "then return r.status:GetText() end end end)()" % L(i)))

    def menu_rows(c):
        return [str(x) for x in lst(c.eval_json("(function() local o = {} if not (GreenfieldsMenu and GreenfieldsMenu:IsShown()) then return o end "
                                                "for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() then o[#o + 1] = r.text:GetText() or '' end end "
                                                "return o end)()"))]

    def menu_click(c, text):
        return c.lua_hw("for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() and r.text:GetText() == %s then r:Click() return true end end "
                        "return false" % L(text))

    def tip_lines(c):
        return [strip(x) for x in lst(c.eval_json(
            "(function() local o = {} for i = 1, GameTooltip:NumLines() do local l = _G['GameTooltipTextLeft' .. i] "
            "local r = _G['GameTooltipTextRight' .. i] o[#o + 1] = ((l and l:GetText()) or '') .. ' | ' .. ((r and r:IsShown() "
            "and r:GetText()) or '') end return o end)()"))]

    def hover(c, expr):
        obj = c.rt.eval("function() return %s end" % expr)()
        c.Game.CursorTo(obj)
        c.MOCK.UserEnter(obj)
        t = " / ".join(tip_lines(c))
        c.MOCK.UserLeave(obj)
        c.lua("GameTooltip:Hide()")
        return t

    def card(c):
        return [c.eval_json(PR + " ~= nil and " + PR + ":IsShown() and true or false"),
                c.eval_json(PR + " ~= nil and " + PR + ".ask and " + PR + ".ask.id or nil")]

    def set_asks(c, spec):
        c.lua("local a = ... local ca = Greenfields.cdb.pugs local t = GetServerTime() ca.asks = {} "
              "for i, x in ipairs(a) do ca.asks[i] = { id = x[1], t = t, z = x[2], secs = 900, pugs = x[3], people = {} } end "
              "Greenfields.Pugs:Invalidate()", c.rt.execute("return " + L(spec)))

    def seed_met(c, fulls):
        recs = {}
        for full in fulls:
            w = fx.world[full]
            recs[full.lower().replace(" ", "_")] = {"n": full, "c": w["class"], "r": w["race"], "l": w["level"], "g": w["guid"],
                                                    "z": "Deadmines", "secs": 900, "runs": 1}
        c.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() for id, r in pairs(...) do r.first, r.last, r.seen = t - 3600, t, t m[id] = r end",
              c.rt.execute("return " + L(recs)))

    def listen(c):
        c.lua("local ev, n = {}, {} rawset(_G, 'FxRing', ev) rawset(_G, 'FxToasts', n) "
              "Greenfields:On('GF_PUG_RING', function(id, s, d) ev[#ev + 1] = tostring(id) .. ':' .. tostring(s) "
              ".. (type(d) == 'table' and (':' .. table.concat(d, ',')) or '') end) "
              "local UI = Greenfields.UI local o = UI.Toast UI.Toast = function(s, t) n[#n + 1] = { title = t.title, text = t.text } return o(s, t) end")

    def ring_events(c, since=0):
        return [str(x) for x in lst(c.eval_json("rawget(_G, 'FxRing')"))[since:]]

    def wipe():
        # this session's ring word and everyone's stamps, back to nothing (what came before was its own test)
        fx.advance(4)
        for c in fx.clients:
            c.lua("local p, P = GreenfieldsDB.pugs, Greenfields.Pugs p.rang, p.replied, p.noRing, p.saidNo, p.bounced, p.log = {}, {}, {}, {}, {}, {} "
                  "P.ring.live, P.ring.undone, P.ring.batches, P.ring.blocked = {}, {}, {}, false P.T.RING_BATCH = 5 P:Invalidate()")
        fx.advance(1)

    def no_inform(drop=None):
        # the server's echo of my whisper (CHAT_MSG_WHISPER_INFORM) doesn't come: for everyone, or for `drop`
        real = fx.chat_to

        def fake(clients, event, *a):
            tgt = a[1].decode() if isinstance(a[1], bytes) else str(a[1])
            if event == "CHAT_MSG_WHISPER_INFORM" and (drop is None or tgt in drop):
                return None
            return real(clients, event, *a)
        fx.chat_to = fake
        return real

    for c in fx.clients:
        listen(c)

    BOOK = [("Randy", "McGee", "ROGUE", "Human"), ("Kylie", "Pike", "PRIEST", "Dwarf"), ("Mick", "Dundee", "WARRIOR", "Dwarf"),
            ("Kev", "Bloggs", "SHAMAN", "Dwarf"), ("Narelle", "Fox", "HUNTER", "Dwarf"), ("Narelle", "Kerr", "ROGUE", "Human"),
            ("Trev", "Swift", "MAGE", "Gnome"), ("Shaz", "Dunn", "DRUID", "NightElf"), ("Wayne", "Kerr", "HUNTER", "NightElf")]
    for f, s, cl, r in BOOK:
        fx.add_pug(f, s, cl, r, 60)
    fulls = [f + " " + s for f, s, *_ in BOOK]
    ids = [x.lower().replace(" ", "_") for x in fulls]
    # Spencer's never met Kev (D4: only the Book knows his name and GUID); Shazza's met three
    seed_met(spencer, [f for f in fulls if f != "Kev Bloggs"])
    seed_met(bazza, fulls)
    seed_met(shazza, ["Randy McGee", "Kylie Pike", "Mick Dundee"])

    # --- sync-2 (D8): two minutes after login, no rating, and the card waits ------------------------------
    check("sync-2: a minute after login, still settling", [ev(c, "Greenfields.Pugs:Settling()") for c in fx.clients] == [True, True, True],
          [ev(c, "Greenfields.Pugs:Settling()") for c in fx.clients])
    check("sync-2: Rate says settling", rate(spencer, "Randy McGee") == [False, "settling"], rate(spencer, "Randy McGee"))
    check("sync-2: and says it plain", ev(spencer, "Greenfields.Pugs:Why('settling')")
          == "Still syncing with the guild. Try again in a minute.")
    set_asks(spencer, [["fxS", "Deadmines", ["randy_mcgee", "kylie_pike"]]])
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1])")
    fx.advance(6)
    check("sync-2: the card waits while settling", card(spencer)[0] is False, card(spencer))
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('randy_mcgee'))")
    mr = menu_rows(spencer)
    check("sync-2: the menu's Kudos says it's still syncing", any("Still syncing" in x for x in mr), mr)
    spencer.lua("Greenfields.UI:CloseMenu()")
    fx.advance(70)
    check("sync-2: settled two minutes in", [ev(c, "Greenfields.Pugs:Settling()") for c in fx.clients] == [False, False, False])
    check("sync-2: and the held card comes up by itself", card(spencer) == [True, "fxS"], card(spencer))
    spencer.lua("Greenfields.Pugs:Drop('fxS') GreenfieldsPugPrompt:Hide()")
    fx.advance(1)
    refused = []
    for c, who in ((spencer, [f for f in fulls if f != "Kev Bloggs"]), (bazza, fulls), (shazza, ["Randy McGee", "Kylie Pike", "Mick Dundee"])):
        for full in who:
            r = rate(c, full)
            if r != [True]:
                refused.append((c.name, full, r))
    fx.advance(10)
    check("sync-2: once it's settled, Rate works", not refused, refused)

    # --- logic-1 / sync-1 (D1): yes wins; a soft no's a week off; a hard no is Don't whisper ---------------------
    want = {}
    for t in ("no dramas", "no drama", "no probs", "no prob", "no problem", "no problems", "no rush", "no stress", "no wuckas",
              "no worries", "no wukkas", "on my way", "nah yeah", "np", "yea", "yup", "ya", "sweet", "defs", "inbound",
              "yep no dramas", "sure, no problem", "no probs, inv me", "keen! no gear yet but", "omw, no rush", "ok np"):
        want[t] = "yes"
    for t in ("yeah nah", "nah busy tonight", "nah", "no", "nope", "Nah cheers"):
        want[t] = "no"
    for t in ("stop whispering", "not interested", "stop", "leave me alone", "don't whisper me", "dont whisper", "go away",
              "piss off", "fuck off", "f off", "get stuffed", "rack off", "yeah nah, piss off"):
        want[t] = "stop"
    want["who is this"] = None
    got = {t: ev(spencer, "Greenfields.Pugs.ReplyKind(%s)" % L(t)) for t in want}
    check("logic-1: every Aussie yes is a yes (yes beats a bare no), yeah nah is a no, the rude ones are a hard no",
          got == want, {t: (g, want[t]) for t, g in got.items() if g != want[t]})
    two = {t: ev(spencer, "{Greenfields.Pugs.Classify(%s)}" % L(t)) for t in ("yep no dramas", "nah busy tonight", "stop whispering")}
    check("logic-1: Classify still gives yes, no", two == {"yep no dramas": [True, False], "nah busy tonight": [False, True],
                                                           "stop whispering": [False, True]}, two)
    r = ring(spencer, ["randy_mcgee", "kylie_pike", "mick_dundee"])
    fx.advance(4)
    check("sync-1: three whispered", r == "3:nil:0:", r)
    fx.pug_whisper(spencer, "Randy McGee", "yep no dramas")
    fx.advance(2)
    check("sync-1: 'yep no dramas' is a yes, nobody's crossed him off", status(spencer, "randy_mcgee") == "keen"
          and not any(has(c, t, "randy_mcgee") for c in (spencer, bazza) for t in ("noRing", "saidNo")), status(spencer, "randy_mcgee"))
    fx.pug_whisper(spencer, "Kylie Pike", "nah busy tonight")
    fx.advance(2)
    check("sync-1: 'nah busy tonight' is a soft no: said-no here, not Don't whisper",
          has(spencer, "saidNo", "kylie_pike") and not has(spencer, "noRing", "kylie_pike") and status(spencer, "kylie_pike") == "replied")
    e = tbl(ev(bazza, "Greenfields.Pugs:Get('kylie_pike')"))
    check("sync-1: the soft no reaches Bazza (PR s): saidNo on the entry, no noRing, off the Pug finder",
          has(bazza, "saidNo", "kylie_pike") and e.get("saidNo") and not e.get("noRing")
          and "kylie_pike" not in cands(bazza, {"includeRung": True}), (e.get("saidNo"), e.get("noRing")))
    fx.pug_whisper(spencer, "Mick Dundee", "stop whispering")
    fx.advance(2)
    check("sync-1: 'stop whispering' is a hard no: Don't whisper on every client (PR n), no said-no",
          [has(c, "noRing", "mick_dundee") for c in fx.clients] == [True, True, True] and not has(spencer, "saidNo", "mick_dundee"),
          [has(c, "noRing", "mick_dundee") for c in fx.clients])
    check("sync-1: the entry says noRing", tbl(ev(bazza, "Greenfields.Pugs:Get('mick_dundee')")).get("noRing") is not None)
    bazza.lua("GreenfieldsDB.pugs.saidNo.kylie_pike = GetServerTime() - 7 * 86400 - 5 Greenfields.Pugs:Invalidate()")
    check("sync-1: a week on, the soft no's over", tbl(ev(bazza, "Greenfields.Pugs:Get('kylie_pike')")).get("saidNo") is None
          and "kylie_pike" in cands(bazza, {"includeRung": True}), cands(bazza, {"includeRung": True}))
    bazza.lua("Greenfields.Pugs:Prune()")
    check("sync-1: and Prune drops it", not has(bazza, "saidNo", "kylie_pike"))
    bazza.lua("GreenfieldsDB.pugs.saidNo.kylie_pike = GetServerTime() Greenfields.Pugs:Invalidate()")
    check("sync-1: Allow whispers is officers' only", shazza.eval_json("{Greenfields.Pugs:RingAgain('mick_dundee')}") == [False, "notofficer"])
    check("sync-1: Allow whispers wants a name", bazza.eval_json("{Greenfields.Pugs:RingAgain('')}") == [False, "invalid"])
    r1 = bazza.eval_json("{Greenfields.Pugs:RingAgain('Mick Dundee')}")
    r2 = bazza.eval_json("{Greenfields.Pugs:RingAgain('kylie_pike')}")
    fx.advance(2)
    clear = [not has(c, t, i) for c in fx.clients for t in ("noRing", "saidNo") for i in ("mick_dundee", "kylie_pike")]
    check("sync-1: an officer's Allow whispers clears Don't whisper and said-no on every client (PR c)", r1 == [True] and r2 == [True] and all(clear),
          (r1, r2, clear))
    spencer.lua("GreenfieldsDB.pugs.noRing.wayne_kerr = GetServerTime() Greenfields.Pugs:Invalidate()")
    shazza.lua("Greenfields.Comm:Guild('PR', { i = { 'wayne_kerr' }, k = 'c' }, 'NORMAL')")
    fx.advance(2)
    check("sync-1: a member's PR c changes nothing", has(spencer, "noRing", "wayne_kerr"))
    shazza.lua("Greenfields.Comm:Guild('PR', { i = { 'trev_swift' }, k = 's' }, 'NORMAL')")
    fx.advance(2)
    check("sync-1: anyone's PR s is heard (a member can be the one who was told no)", has(spencer, "saidNo", "trev_swift"))

    # --- logic-2 / client-1 (D2): the game blocks the whispers: taken back, guild-wide ---------------------------
    wipe()
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    spencer.lua("GreenfieldsRingPanel.ticked = { narelle_fox = true, shaz_dunn = true } GreenfieldsRingPanel:Refresh()")
    log0 = ev(spencer, "#GreenfieldsDB.pugs.log")
    e0 = len(ring_events(spencer))
    spencer.Game.BlockChat("WHISPER", True)
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(1)
    spencer.Game.BlockChat("WHISPER", False)
    fx.advance(4)
    evs = ring_events(spencer, e0)
    check("logic-2: blocked: nothing went", sent_to(spencer, n0) == [], sent_to(spencer, n0))
    check("logic-2: blocked: no sent stamp here or on Bazza", not any(has(c, "rang", i) for c in (spencer, bazza) for i in ("narelle_fox", "shaz_dunn")))
    check("logic-2: blocked: the cap's given back", ev(spencer, "#GreenfieldsDB.pugs.log") == log0, (log0, ev(spencer, "#GreenfieldsDB.pugs.log")))
    check("logic-2: blocked: GF_PUG_RING undone for each, then (nil, undone, ids)", "narelle_fox:undone" in evs and "shaz_dunn:undone" in evs
          and any(x.startswith("nil:undone:") and "narelle_fox" in x and "shaz_dunn" in x for x in evs), evs)
    check("logic-2: blocked: both still on Bazza's Pug finder", {"narelle_fox", "shaz_dunn"} <= set(cands(bazza)), cands(bazza))
    check("client-1: blocked: the panel ticks them again and says so", {"narelle_fox", "shaz_dunn"} <= set(ticked(spencer))
          and "2 didn't go through. One at a time from here." in note(spencer), (ticked(spencer), note(spencer)))
    check("client-1: blocked: one at a time from here", ev(spencer, "Greenfields.Pugs.T.RING_BATCH") == 1)
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # one answered, one's echo lags: the batch got out, so both are shared
    wipe()
    real = no_inform({"Shaz Dunn"})
    try:
        r = ring(spencer, ["narelle_fox", "shaz_dunn"])
        fx.advance(1.5)
        early = has(bazza, "rang", "narelle_fox")
        fx.advance(3)
    finally:
        fx.chat_to = real
    check("logic-2: partly answered: the answered one's shared straight away", r == "2:nil:0:" and early is True, (r, early))
    check("R1: partly answered: the other's still sent at 4.5 s, stamped here only", status(spencer, "shaz_dunn") == "sent"
          and has(spencer, "rang", "shaz_dunn") and not has(bazza, "rang", "shaz_dunn"), status(spencer, "shaz_dunn"))
    fx.advance(4)
    check("R1: partly answered: no echo by 8 s: unsure, taken back, never shared", status(spencer, "shaz_dunn") == "unsure"
          and not has(spencer, "rang", "shaz_dunn") and not has(bazza, "rang", "shaz_dunn"), status(spencer, "shaz_dunn"))

    # client-4: swallowed with no event at all (Game.BlockChat silent)
    wipe()
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    spencer.lua("GreenfieldsRingPanel.ticked = { randy_mcgee = true, kylie_pike = true } GreenfieldsRingPanel:Refresh()")
    log0 = ev(spencer, "#GreenfieldsDB.pugs.log")
    e0 = len(ring_events(spencer))
    blk0 = ev(spencer, "Greenfields.Pugs.diag.block")
    spencer.Game.BlockChat("WHISPER", spencer.rt.execute("return { silent = true, perClick = 0 }"))
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(1.5)
    mid = [has(bazza, "rang", "randy_mcgee"), has(spencer, "rang", "randy_mcgee")]
    fx.advance(7)
    spencer.Game.BlockChat("WHISPER", False)
    swallowed = [w for w in whispers(spencer)[n0:] if w.get("blocked") == "silent"]
    check("client-4: the mock's silent mode: both lines swallowed, no event", len(swallowed) == 2 and sent_to(spencer, n0) == []
          and ev(spencer, "Greenfields.Pugs.diag.block") == blk0, (len(swallowed), blk0, ev(spencer, "Greenfields.Pugs.diag.block")))
    check("client-4: swallowed: stamped here at the click, shared with nobody before the 3 s look", mid == [False, True], mid)
    check("client-4: swallowed: after the look, unstamped everywhere, the cap given back",
          not any(has(c, "rang", i) for c in fx.clients for i in ("randy_mcgee", "kylie_pike")) and ev(spencer, "#GreenfieldsDB.pugs.log") == log0)
    check("U1: swallowed: quiet leaves them unticked (both unsure)", not ({"randy_mcgee", "kylie_pike"} & set(ticked(spencer)))
          and status(spencer, "randy_mcgee") == "unsure" and "randy_mcgee:unsure" in ring_events(spencer, e0)
          and any(x.startswith("nil:undone:") for x in ring_events(spencer, e0)), (ticked(spencer), note(spencer)))
    spencer.lua("GreenfieldsRingPanel:Hide()")
    fx.pug_whisper(spencer, "Randy McGee", "yeah keen")
    fx.advance(2)
    check("client-1: a late answer to a taken-back whisper re-stamps it and the guild hears",
          status(spencer, "randy_mcgee") == "keen" and has(bazza, "rang", "randy_mcgee") and ev(spencer, "#GreenfieldsDB.pugs.log") == log0 + 1)

    # client-4: one whisper a click gets out, the other four vanish
    wipe()
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    five = ["randy_mcgee", "kylie_pike", "mick_dundee", "narelle_fox", "shaz_dunn"]
    spencer.lua("local t = {} for _, id in ipairs(...) do t[id] = true end GreenfieldsRingPanel.ticked = t GreenfieldsRingPanel:Refresh()",
                spencer.rt.execute("return " + L(five)))
    spencer.Game.BlockChat("WHISPER", spencer.rt.execute("return { silent = true, perClick = 1 }"))
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(4)
    went = sent_to(spencer, n0)
    wid = went[0].lower().replace(" ", "_") if len(went) == 1 else None
    others = [i for i in five if i != wid]
    check("client-4: one a click: the first one went and got there", wid in five and status(spencer, wid) == "got"
          and has(bazza, "rang", wid) and len(whispers(spencer)) - n0 == 5, (went, wid and status(spencer, wid)))
    check("client-4: one a click: the batch drops to one", ev(spencer, "Greenfields.Pugs.T.RING_BATCH") == 1)
    fx.advance(5)
    check("R1: one a click: the other four never echoed: unsure, never shared",
          len(others) == 4 and not any(has(bazza, "rang", i) for i in others) and all(status(spencer, i) == "unsure" for i in others),
          [(has(bazza, "rang", i), status(spencer, i)) for i in others])
    spencer.Game.BlockChat("WHISPER", False)
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- ui-1 / integration-1 (D3): the send-time re-check ------------------------------------------------
    wipe()
    bazza.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    three = ["mick_dundee", "narelle_fox", "shaz_dunn"]
    bazza.lua("local t = {} for _, id in ipairs(...) do t[id] = true end GreenfieldsRingPanel.ticked = t GreenfieldsRingPanel:Refresh()",
              bazza.rt.execute("return " + L(three)))
    tk0 = sorted(ticked(bazza))
    r = ring(spencer, three)
    fx.advance(4)
    st = panel_status(bazza, "mick_dundee")
    check("integration-1: Bazza's open panel unticks the three Spencer just whispered", tk0 == sorted(three) and ticked(bazza) == []
          and "Sent by Spencer" in st, (tk0, ticked(bazza), st))
    nb = len(whispers(bazza))
    click(bazza, RP + ".send")
    fx.advance(1)
    check("integration-1: Bazza's Send whispers nobody twice", r == "3:nil:0:" and len(whispers(bazza)) == nb, (r, sent_to(bazza, nb)))
    r = ring(bazza, three)
    check("ui-1: Ring itself skips them (sent 0, the 4th return names all three)", r == "0:none:0:" + ",".join(three) and len(whispers(bazza)) == nb, r)
    bazza.lua("GreenfieldsRingPanel:Hide()")
    spencer.lua("GreenfieldsDB.pugs.saidNo.randy_mcgee = GetServerTime() Greenfields.Pugs:Invalidate()")
    fx.set_group("party", ["Spencer", "Kylie Pike"], "Spencer")
    fx.advance(3)
    r = ring(spencer, ["randy_mcgee", "kylie_pike", "mick_dundee", "trev_swift"])
    check("ui-1: a said-no, one in my group and one whispered: skipped; the rest goes", r == "1:nil:0:randy_mcgee,kylie_pike,mick_dundee", r)
    fx.clear_group()
    fx.advance(4)
    wipe()
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    n = panel_row(spencer, "narelle_fox")
    was = "narelle_fox" in ticked(spencer)
    click(spencer, RP + ".rows[%d]" % (n or 1), "RightButton")
    fx.advance(0.1)
    menu_click(spencer, "Don't whisper")
    fx.advance(0.5)
    check("ui-1: Don't whisper in the panel unticks the row for good", was and "narelle_fox" not in ticked(spencer)
          and not ev(spencer, RP + ".canTick.narelle_fox") and "Don't whisper" in panel_status(spencer, "narelle_fox"),
          (was, ticked(spencer), panel_status(spencer, "narelle_fox")))
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(1)
    check("ui-1: and Send leaves them out", "Narelle Fox" not in sent_to(spencer, n0) and sent_to(spencer, n0), sent_to(spencer, n0))
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- logic-3 / client-2 (D4), client-3 (D5): the Book's names and GUIDs, the INFORM's GUID -------------------
    wipe()
    check("logic-3: Spencer's never met Kev", ev(spencer, "Greenfields.cdb.pugs.met.kev_bloggs == nil") is True)
    r = ev(spencer, "(function() Greenfields.Pugs:Invalidate() return {Greenfields.Pugs:Invite('kev_bloggs')} end)()")
    check("logic-3: Invite straight after an Invalidate works", r == [True], r)
    r = ring(spencer, ["kev_bloggs"])
    fx.advance(4)
    spencer.lua("Greenfields.Pugs:Invalidate()")
    fx.pug_whisper(spencer, "Kev Bloggs", "yeah keen", sender="Kev")
    fx.advance(1)
    check("client-2: a bare 'Kev' with his GUID matches with the Book let go", r == "1:nil:0:" and status(spencer, "kev_bloggs") == "keen",
          (r, status(spencer, "kev_bloggs")))
    real = no_inform()
    try:
        spencer.lua("Greenfields.Pugs:Invalidate()")
        r = ring(spencer, ["narelle_kerr", "narelle_fox"])
        for full in ("Narelle Kerr", "Narelle Fox"):
            spencer.Game.DeliverChat("CHAT_MSG_WHISPER_INFORM", "hi", "Narelle",
                                     spencer.rt.execute("return { rawSender = true, guid = %s }" % L(fx.world[full]["guid"])))
        fx.advance(4)
    finally:
        fx.chat_to = real
    st = [status(spencer, "narelle_kerr"), status(spencer, "narelle_fox")]
    check("client-3: two Narelles whispered, a bare 'Narelle' INFORM with each GUID: both delivered", r == "2:nil:0:" and st == ["got", "got"]
          and ev(spencer, "Greenfields.Pugs.T.RING_BATCH") == 5, (r, st))

    # --- logic-5, logic-6, integration-3, client-5 (D6), logic-8 (D7): invites and the raid that's on --------------
    wipe()
    fx.advance(121)
    keen6 = ["randy_mcgee", "kylie_pike", "mick_dundee", "narelle_fox", "narelle_kerr", "shaz_dunn"]
    for i in keen6:
        spencer.lua("Greenfields.Pugs:MarkKeen(%s)" % L(i))
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.5)
    i0 = len(fx.invites)
    click(spencer, RP + ".inviteKeen")
    fx.advance(0.5)
    check("client-5: solo with six yeses: four go, and it says so (no raid button: nothing to turn yet)",
          len(fx.invites) == i0 + 4 and note(spencer) == "Invites sent to 4. Four at a time till you've got a group. Make it a raid once they're in."
          and ev(spencer, RP + ".raid:IsShown()") is False, (len(fx.invites) - i0, note(spencer)))
    first4 = [x["target"] for x in fx.invites[i0:]]
    fx.set_group("party", ["Spencer"] + first4[:2], "Spencer")
    fx.advance(3)
    r = hw(spencer, "local s, why, raid = Greenfields.Pugs:InviteKeen(%s) return tostring(s) .. ':' .. tostring(why) .. ':' .. tostring(raid)" % L(keen6))
    check("logic-5: a party of three with two invites still out has no room", r == "0:full:true", r)
    click(spencer, RP + ".inviteKeen")
    fx.advance(0.5)
    check("logic-6: a party that's full says make it a raid, with the button", note(spencer) == "Not enough room. Make it a raid first."
          and ev(spencer, RP + ".raid:IsShown()") is True, note(spencer))
    fx.advance(121)
    r = hw(spencer, "local s, why, raid = Greenfields.Pugs:InviteKeen(%s) return tostring(s) .. ':' .. tostring(why) .. ':' .. tostring(raid)" % L(keen6))
    check("logic-5: two minutes on, the ones that never came lapse: two seats", r == "2:full:true", r)
    fx.clear_group()
    fx.advance(3)
    ok = hw(spencer, "local ok = Greenfields.Raids:CreateEvent({ title = 'Hyjal Wednesday', instance = 'Hyjal Summit', time = GetServerTime() + 86400, "
                     "duration = 10800 }, 1) return ok")
    fx.advance(2)
    size = ev(spencer, "Greenfields.Raids:Upcoming(1)[1].size")
    roster = (["Spencer", "Bazza", "Shazza"] + [m[0] for m in FAKE_MEMBERS])[:size if isinstance(size, int) else 20]
    fx.set_group("raid", roster, "Spencer")
    fx.advance(125)
    r = hw(spencer, "local s, why, raid = Greenfields.Pugs:InviteKeen({ 'wayne_kerr', 'trev_swift' }) "
                    "return tostring(s) .. ':' .. tostring(why) .. ':' .. tostring(raid)")
    check("integration-3: a full raid is 'raidfull', no raid to make", ok is True and r == "0:raidfull:false", (ok, r, size))
    spencer.lua("Greenfields.Pugs:MarkKeen('wayne_kerr')")
    click(spencer, RP + ".inviteKeen")
    fx.advance(0.5)
    check("logic-6: and the panel says the raid's full, no button", note(spencer) == "The raid's full." and ev(spencer, RP + ".raid:IsShown()") is False,
          note(spencer))
    spencer.lua("GreenfieldsRingPanel:Hide()")
    fx.clear_group()
    fx.advance(3)
    spencer.lua("local e = Greenfields.Raids:Upcoming(1)[1] local d = Greenfields.Store:Get('events', e.id) local nd = {} "
                "for k, v in pairs(d) do nd[k] = v end nd.time = GetServerTime() - 4500 Greenfields.Store:Put('events', e.id, nd)")
    fx.advance(2)
    m1 = ev(spencer, "Greenfields.Pugs:RingMessage({ role = 'healer' })")
    m2 = ev(spencer, "Greenfields.Pugs:RingMessage({})")
    check("logic-8: a raid that's already started is 'on now', not a start time gone by",
          m1 == "Hi {first}, Greenfields need a healer for Hyjal Summit, on now. Interested? Reply yes and I'll send an invite."
          and m2 == "Hi {first}, Greenfields need a hand for Hyjal Summit, on now. Interested? Reply yes and I'll send an invite.", (m1, m2))

    # --- sync-4, sync-6, sync-8, sync-9 (D9), integration-5: what the Book trusts --------------------------------
    check("sync-9: pg goes three docs to an update", ev(spencer, "Greenfields.Store.defs.pugs.batch") == 3)
    check("sync-4: three votes on Randy everywhere", all_counts("randy_mcgee") == [3, 3, 3], all_counts("randy_mcgee"))
    r = shazza.eval_json("{Greenfields.Store:Put('pugs', '!clear:randy_mcgee:Shazza', { t = GetServerTime() })}")
    fx.advance(10)
    held = [c.eval_json("Greenfields.Store:Get('pugs', '!clear:randy_mcgee:Shazza') ~= nil") for c in fx.clients]
    check("sync-4: a member's marker is stored alike everywhere, and counts for nothing", r == [True] and held == [True] * 3
          and all_counts("randy_mcgee") == [3, 3, 3], (r, held, all_counts("randy_mcgee")))
    r = bazza.eval_json("{Greenfields.Pugs:Clear('kylie_pike')}")
    fx.advance(10)
    check("sync-4: an officer's clears Kylie everywhere", r == [True] and all_counts("kylie_pike") == [0, 0, 0], all_counts("kylie_pike"))
    for c in fx.clients:
        c.Game.SetMemberField("Bazza", "rankIndex", 3)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    check("sync-4: Bazza's demoted: his marker stops counting on every client alike", ev(spencer, "Greenfields.Roster:IsOfficer('Bazza')") is False
          and all_counts("kylie_pike") == [3, 3, 3], all_counts("kylie_pike"))

    # a client that only gets the marker now (a reinstall) takes it the same as everyone did
    shazza.lua("Greenfields.Store._data('pugs')['!clear:kylie_pike:Bazza'] = nil Greenfields.Pugs:Invalidate()")
    for c in fx.clients:
        c.lua("Greenfields.Store:SyncNow()")
    fx.advance(120)
    check("sync-4: a client that's only now hearing of the demoted officer's marker takes it too",
          shazza.eval_json("Greenfields.Store:Get('pugs', '!clear:kylie_pike:Bazza') ~= nil") is True and all_counts("kylie_pike") == [3, 3, 3],
          all_counts("kylie_pike"))

    def digests():
        return [str(c.eval_json("(function() local d = Greenfields.Store:Digest('pugs') return d[1] .. '/' .. d[2] .. '/' .. d[3] end)()"))
                for c in fx.clients]
    d1 = digests()
    mism, _ = compare_datasets(fx, ["pugs"])
    fx.advance(200)
    d2 = digests()
    check("sync-4: and every client's pugs digest agrees, and stays put (no endless resync)", len(set(d1)) == 1 and d1 == d2 and not mism,
          (d1, d2, mism[:2]))
    for c in fx.clients:
        c.Game.SetMemberField("Bazza", "rankIndex", 1)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    base_r, base_k = all_counts("randy_mcgee"), all_counts("kev_bloggs")
    inject = ("local t = GetServerTime() local d = Greenfields.Store._data('pugs') "
              "d['Robbo:robbo_greenfield:7'] = { r = t, a = 'Robbo', t = t, d = { v = { "
              "kev_bloggs = { p = 'Kev Bloggs', v = -1, t = t - 181 * 86400 }, "
              "randy_mcgee = { p = 'Randy McGee', v = -1, t = t - 179 * 86400 } } } } Greenfields.Pugs:Invalidate()")
    for c in fx.clients:
        c.lua(inject)
    check("sync-6: a 179-day-old pleb counts, a 181-day-old one never does",
          all_counts("randy_mcgee") == [x + 1 for x in base_r] and all_counts("kev_bloggs") == base_k,
          (base_r, all_counts("randy_mcgee"), base_k, all_counts("kev_bloggs")))
    for c in fx.clients:
        c.Game.RemoveMember("Robbo", None)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    check("sync-8: Robbo's left: his pleb's out", all_counts("randy_mcgee") == base_r, all_counts("randy_mcgee"))
    for c in fx.clients:
        c.Game.AddMember("Robbo", "Smith", 3, True)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    check("sync-8: a different Robbo joins: the old Robbo's pleb stays out", ev(spencer, "Greenfields.Roster:IsMember('Robbo')") is True
          and all_counts("randy_mcgee") == base_r, all_counts("randy_mcgee"))
    for c in fx.clients:
        c.Game.RemoveMember("Robbo", "Smith")
        c.Game.AddMember("Robbo", "Greenfield", 3, False)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    check("sync-8: the real Robbo's back: it counts again", all_counts("randy_mcgee") == [x + 1 for x in base_r], all_counts("randy_mcgee"))
    m0 = [counts(c, "mick_dundee") for c in (spencer, bazza)]
    for c in (spencer, bazza):
        c.Game.RemoveMember("Shazza", None)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(30)
    m1 = [counts(c, "mick_dundee") for c in (spencer, bazza)]
    gone = [c.eval_json("Greenfields.Roster:IsMember('Shazza')") for c in (spencer, bazza)]
    for c in (spencer, bazza):
        c.Game.AddMember("Shazza", None, 3, True)
        c.fire("GUILD_ROSTER_UPDATE", False)
    fx.advance(8)
    m2 = [counts(c, "mick_dundee") for c in (spencer, bazza)]
    check("integration-5: Shazza leaves the guild: her vote on Mick stops counting; she's back, it counts again",
          m1 == [x - 1 for x in m0] and m2 == m0, (m0, m1, m2, gone))

    # --- the card, the menu and the panel (ui-3, ui-4, ui-5, ui-6, ui-7, ui-8, ui-11, ui-12, integration-2) ----------
    wipe()
    spencer.lua("Greenfields.UI:OpenMain('roster', 'pugs')")
    fx.advance(1)
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('mick_dundee'))")
    fx.advance(0.1)
    spencer.lua("Greenfields:Fire('GF_PEER_SEEN', 'Bazza', {})")
    fx.advance(1)
    up1 = ev(spencer, "GreenfieldsMenu:IsShown()")
    spencer.lua("Greenfields:Fire('GF_ROSTER_UPDATED')")
    fx.advance(1)
    check("ui-3 / integration-2: a menu on the Pugs tab stays up through GF_PEER_SEEN and GF_ROSTER_UPDATED",
          up1 is True and ev(spencer, "GreenfieldsMenu:IsShown()") is True, up1)
    spencer.lua("Greenfields.UI:ShowPage('roster', 'residents')")
    fx.advance(0.5)
    spencer.lua("Greenfields.UI:OpenMenu(nil, { { text = 'x', func = function() end } }, {})")
    spencer.lua("Greenfields.UI:ShowPage('roster', 'pugs')")
    fx.advance(0.5)
    check("integration-2: switching tabs still shuts it", ev(spencer, "GreenfieldsMenu:IsShown()") is False)
    tl = hover(spencer, V + ".stars.buttons[3]")
    check("ui-8: the 4+ tooltip says who's in it", "4 stars and up." in tl, tl)
    # no raw Name-Realm keys: the row, the tooltip, the toast
    spencer.lua("GreenfieldsDB.pugs.rang.kev_bloggs = { t = GetServerTime(), by = 'Bazza-Arugal' } Greenfields.Pugs:Invalidate()")
    fx.advance(1)
    rk = strip(ev(spencer, "(function() for _, r in ipairs(%s.list.rows) do if r:IsShown() and r.entry and r.entry.id == 'kev_bloggs' then "
                           "return r.status:IsShown() and r.status.label:GetText() or '' end end end)()" % V))
    check("ui-11: the row says 'Sent by Bazza', never the raw key", rk.startswith("Sent by Bazza") and "Arugal" not in rk, rk)
    n = ev(spencer, "(function() for n, r in ipairs(%s.list.rows) do if r:IsShown() and r.entry and r.entry.id == 'mick_dundee' then return n end end end)()" % V)
    spencer.lua("local e = Greenfields.Pugs:Get('mick_dundee') e.mine = e.mine or { v = 1 } e.mine.by = 'Spencealt-Arugal'")
    tl = hover(spencer, V + ".list.rows[%d]" % (n or 1))
    check("ui-11: the tooltip's '(on X)' is the short name", "(on Spencealt" in tl and "Arugal" not in tl, tl)
    spencer.lua("rawset(_G, 'FxRet', Greenfields.Pugs.Retract) Greenfields.Pugs.Retract = function() return false, 'other', 'Spencealt-Arugal' end")
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('mick_dundee'))")
    menu_click(spencer, "Take my vote back")
    spencer.lua("Greenfields.Pugs.Retract = rawget(_G, 'FxRet') Greenfields.Pugs:Invalidate()")
    fx.advance(0.5)
    tt = [t for t in lst(ev(spencer, "rawget(_G, 'FxToasts')")) if t.get("title") == "Not this one"]
    check("ui-11: the take-it-back toast uses the short name", tt and "Spencealt" in tt[-1].get("text", "") and "Arugal" not in tt[-1].get("text", ""), tt[-1:])
    spencer.lua("GreenfieldsDB.pugs.rang.kev_bloggs = nil Greenfields.Pugs:Invalidate()")
    # ui-5: opening it again keeps the message and the ticks
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.3)
    spencer.MOCK.UserType(spencer.G[RP].msg, "Oi {first}, raid tonight?", True)
    click(spencer, RP + ".rows[%d]" % (panel_row(spencer, "kylie_pike") or 1))
    before = [ev(spencer, RP + ".msg:GetText()"), sorted(ticked(spencer))]
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.3)
    after = [ev(spencer, RP + ".msg:GetText()"), sorted(ticked(spencer))]
    check("ui-5: opening the Pug finder again while it's up keeps the message and the ticks", before == after and before[0] == "Oi {first}, raid tonight?"
          and "kylie_pike" not in after[1] and len(after[1]) > 0, (before, after))
    spencer.lua("GreenfieldsRingPanel:Hide()")
    # ui-6: the empty panel names the real cause
    spencer.lua("local p = GreenfieldsDB.pugs for _, id in ipairs(...) do p.noRing[id] = GetServerTime() end Greenfields.Pugs:Invalidate()",
                spencer.rt.execute("return " + L(ids)))
    fx.advance(0.5)
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    fx.advance(0.3)
    et = strip(ev(spencer, RP + ".empty:IsShown() and " + RP + ".empty.text:GetText() or nil"))
    check("ui-6: everyone crossed off: the empty panel says so, not the ratings", et.startswith("Everyone at this bar has said no"), et)
    spencer.lua("GreenfieldsRingPanel:Hide() GreenfieldsDB.pugs.noRing = {} Greenfields.Pugs:Invalidate()")
    spencer.lua("Greenfields.UI:HideMain()")
    fx.advance(0.5)
    # ui-4: Not today stops the card waiting behind
    spencer.lua("Greenfields.Pugs:Quiet(0)")
    set_asks(spencer, [["fxA", "Deadmines", ["randy_mcgee"]], ["fxB", "Stockade", ["kylie_pike"]]])
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.cdb.pugs.asks[1])")
    fx.advance(0.5)
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.cdb.pugs.asks[2])")
    fx.advance(0.5)
    first = card(spencer)
    click(spencer, PR + ".quiet")
    fx.advance(7)
    check("ui-4: Not today: the card waiting behind doesn't pop up", first == [True, "fxA"] and card(spencer)[0] is False, (first, card(spencer)))
    spencer.lua("Greenfields.Pugs:Quiet(0)")
    # ui-4: nor one whose ask was skipped meanwhile
    set_asks(spencer, [["fxC", "Deadmines", ["randy_mcgee"]], ["fxD", "Stockade", ["kylie_pike"]]])
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.cdb.pugs.asks[1])")
    fx.advance(0.5)
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.cdb.pugs.asks[2])")
    fx.advance(0.5)
    spencer.lua("Greenfields.Pugs:Drop('fxD')")
    click(spencer, PR + ".later")
    fx.advance(7)
    check("ui-4: a held card whose ask was skipped stays down", card(spencer)[0] is False, card(spencer))
    # ui-7: a fight takes the card down with its picks, and it's back after
    set_asks(spencer, [["fxK", "Deadmines", ["randy_mcgee", "kylie_pike"]]])
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.cdb.pugs.asks[1])")
    fx.advance(0.5)
    click(spencer, PR + ".rows[1].kudos")
    spencer.Game.SetCombat(True)
    fx.advance(0.5)
    down = card(spencer)
    waits = [a.get("id") for a in lst(ev(spencer, "Greenfields.Pugs:Asks()"))]
    fx.advance(6)
    mid = card(spencer)[0]
    spencer.Game.SetCombat(False)
    fx.advance(6)
    check("ui-7: a fight takes the card down (not a Later), the ask waits", down[0] is False and waits == ["fxK"]
          and not (tbl((lst(ev(spencer, "Greenfields.Pugs:Asks()")) or [{}])[0]).get("later")), (down, waits))
    check("ui-7: it's back after the fight, with its pick", mid is False and card(spencer) == [True, "fxK"]
          and ev(spencer, PR + ".rows[1].vote") == 1, (mid, card(spencer), ev(spencer, PR + ".rows[1].vote")))
    tl = hover(spencer, PR + ".good")
    check("ui-12: Kudos all says it's everyone on this card", "Kudos to everyone on this card you haven't picked, then done." in tl, tl)
    spencer.lua("Greenfields.Pugs:Drop('fxK') GreenfieldsPugPrompt:Hide()")
    fx.advance(1)

    # --- logic-4 (D10): back in the same group after a crash longer than OUT_GRACE: the run goes on -----------------
    fx.set_group("party", ["Spencer", "Bazza", "Randy McGee"], "Spencer")
    fx.advance(3)
    for c in (spencer, bazza):
        c.Game.EnterInstance(c.rt.execute("return " + L(DM)))
    fx.advance(700)
    started = ev(spencer, "Greenfields.Pugs.session.started")
    secs0 = tbl(ev(spencer, "Greenfields.Pugs.session.members.randy_mcgee")).get("secs") or 0
    mute0 = spencer.eval_json("Greenfields.cdb.pugs.met.randy_mcgee.mute")
    # the last save was ten minutes before the crash (past OUT_GRACE's five)
    spencer.lua("Greenfields.cdb.pugs.live.at = GetServerTime() - 600")
    _login = fx.login

    def login_again(nc):
        for full, rec in fx.pugs.items():
            nc.Game.AddPlayer(nc.rt.execute("return " + L({k: v for k, v in rec.items() if k not in ("online", "full")})))
        _login(nc)
        nc.Game.SetGroup(nc.rt.execute("return " + L(fx.group)))
        nc.Game.EnterInstance(nc.rt.execute("return " + L(DM)))
    fx.login = login_again
    try:
        reload_client(fx, res, spencer, report=False)
    finally:
        fx.login = _login
    spencer = fx.by_name["Spencer"]
    spencer.set_scenario("pugs-fixes")
    fx.advance(70)
    s = spencer.eval_json("{ Greenfields.Pugs.session.started, (Greenfields.Pugs.session.members.randy_mcgee or {}).secs }")
    mute = spencer.eval_json("Greenfields.cdb.pugs.met.randy_mcgee and Greenfields.cdb.pugs.met.randy_mcgee.mute")
    check("logic-4: back in the same group after 10 minutes away: no ask mid-run, nobody muted afresh", lst(ev(spencer, "Greenfields.Pugs:Asks()")) == []
          and mute == mute0, (ev(spencer, "Greenfields.Pugs:Asks()"), mute0, mute))
    check("logic-4: the same run picked up, Randy's time kept", started and secs0 > 600 and s and s[0] == started and (s[1] or 0) >= secs0,
          (started, secs0, s))
    fx.clear_group()
    for c in (spencer, bazza):
        c.Game.LeaveInstance("Westfall")
    fx.advance(4)

    # --- the whole of it -----------------------------------------------------------------------------------
    for c in fx.clients:
        rep = collect_client_report(c)
        check("fixes: no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], (rep["errors"] + rep["addonErrors"])[:3])
        check("fixes: nothing blocked or forbidden on " + c.name, not rep["forbidden"], rep["forbidden"][:3])
        auto = [w for w in rep.get("warnings", []) if "automatic" in json.dumps(w)]
        check("fixes: no whisper without a click on " + c.name, not auto, auto[:2])
        ws = [x for x in whispers(c) if x.get("scenario") == "pugs-fixes"]
        check("fixes: every whisper on %s to a full name, from a click" % c.name, all(" " in (x.get("target") or "") and x.get("hw") for x in ws),
              [x for x in ws if not (" " in (x.get("target") or "") and x.get("hw"))][:3])
    return fx


def pugs_round2(res, check):
    """The second round of pug fixes, on three fresh clients (Spencer GM, Bazza officer, Shazza
    member), past the login settle: whispers with no echo come back "unsure" and are never shared (R1, U1),
    markers carry their author (R2), the reply wording (R3), settling only after a real login (R4), Ring
    again means now (R5), the panel's passing causes (U3) and the card's leftovers (R6, U4). Check names
    start with the item they lock in."""
    L = to_lua
    fx = Sim(3, "pugs-round2")
    fx.boot(stagger=3, settle=130)
    for c in fx.clients:
        c.set_scenario("pugs-round2")
    spencer, bazza, shazza = fx.clients[:3]
    PR, RP = "GreenfieldsPugPrompt", "GreenfieldsRingPanel"

    def ev(c, expr):
        return c.eval_json(expr)

    def lst(v):
        return v if isinstance(v, list) else []

    def hw(c, code):
        r = c.lua_hw(code)
        return r[-1] if isinstance(r, tuple) else r

    def click(c, expr, button="LeftButton"):
        obj = c.rt.eval("function() return %s end" % expr)()
        return c.MOCK.UserClick(obj, button)

    def strip(s):
        return re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", str(s or ""))

    def whispers(c):
        return [m for m in c.jsonv(c.MOCK.chatLog) if m.get("chatType") == "WHISPER"]

    def sent_to(c, n0):
        return [m.get("target") for m in whispers(c)[n0:] if not m.get("blocked")]

    def ring(c, ids):
        return hw(c, "Greenfields.Pugs:Book() local s, why, left, sk = Greenfields.Pugs:Ring(%s) "
                     "return tostring(s) .. ':' .. tostring(why) .. ':' .. #left .. ':' .. table.concat(sk or {}, ',')" % L(ids))

    def rate(c, x, v=1):
        return c.eval_json("{Greenfields.Pugs:Rate(%s, %s)}" % (L(x), L(v)))

    def cands(c):
        return lst(c.eval_json("(function() local o = {} for _, e in ipairs(Greenfields.Pugs:RingCandidates({})) do o[#o + 1] = e.id end "
                               "return o end)()"))

    def counts(c, i):
        return c.eval_json("(function() local e = Greenfields.Pugs:Get(%s) return e and e.n or 0 end)()" % L(i))

    def all_counts(i):
        return [counts(c, i) for c in fx.clients]

    def status(c, i):
        return c.eval_json("Greenfields.Pugs:RingStatus(%s)" % L(i))

    def has(c, table, i):
        return c.eval_json("GreenfieldsDB.pugs.%s[%s] ~= nil" % (table, L(i)))

    def ticked(c):
        return lst(c.eval_json("GreenfieldsRingPanel:Ticked()"))

    def note(c):
        return strip(c.eval_json(RP + ".note:GetText()"))

    def panel_row(c, i):
        return c.eval_json("(function() for n, r in ipairs(GreenfieldsRingPanel.rows) do if r:IsShown() and r.item and r.item.id == %s "
                           "then return n end end end)()" % L(i))

    def panel_status(c, i):
        return strip(c.eval_json("(function() for _, r in ipairs(GreenfieldsRingPanel.rows) do if r:IsShown() and r.item and r.item.id == %s "
                                 "then return r.status:GetText() end end end)()" % L(i)))

    def tick_row(c, i):
        # the officer clicks the row's tick box (it does nothing when the row can't be ticked)
        n = panel_row(c, i)
        if n:
            click(c, RP + ".rows[%d].tick" % n)
            fx.advance(0.1)
        return i in ticked(c)

    def tips(c, expr):
        obj = c.rt.eval("function() return %s end" % expr)()
        c.Game.CursorTo(obj)
        c.MOCK.UserEnter(obj)
        t = " / ".join(strip(x) for x in lst(c.eval_json(
            "(function() local o = {} for i = 1, GameTooltip:NumLines() do local l = _G['GameTooltipTextLeft' .. i] "
            "o[#o + 1] = (l and l:GetText()) or '' end return o end)()")))
        c.MOCK.UserLeave(obj)
        c.lua("GameTooltip:Hide()")
        return t

    def pugs_timers(c):
        # live C_Timer handles that Pugs.lua or PugsUI.lua asked for
        return c.rt.eval("function(M) local n = 0 for _, t in ipairs(M.timers) do if not (t.handle and t.handle._cancelled) "
                         "and t.where and t.where:find('Pugs') then n = n + 1 end end return n end")(c.MOCK)

    def listen(c):
        c.lua("local ev = {} rawset(_G, 'FxR2', ev) Greenfields:On('GF_PUG_RING', function(id, s, d, cause) "
              "ev[#ev + 1] = tostring(id) .. ':' .. tostring(s) .. (type(d) == 'table' and (':' .. table.concat(d, ',')) or '') "
              ".. (cause ~= nil and (':' .. tostring(cause)) or '') end)")

    def ring_events(c, since=0):
        return [str(x) for x in lst(c.eval_json("rawget(_G, 'FxR2')"))[since:]]

    def wipe():
        # this session's ring word and everyone's stamps back to nothing, past any echo look still to come
        fx.advance(9)
        for c in fx.clients:
            c.lua("local p, P = GreenfieldsDB.pugs, Greenfields.Pugs p.rang, p.replied, p.noRing, p.saidNo, p.bounced, p.log = {}, {}, {}, {}, {}, {} "
                  "P.ring.live, P.ring.undone, P.ring.batches, P.ring.blocked = {}, {}, {}, false P.T.RING_BATCH = 5 P:Invalidate()")
        fx.advance(1)

    def no_inform(drop):
        # the server's echo of my whisper (CHAT_MSG_WHISPER_INFORM) never comes for the names in `drop`
        real = fx.chat_to

        def fake(clients, event, *a):
            tgt = a[1].decode() if isinstance(a[1], bytes) else str(a[1])
            if event == "CHAT_MSG_WHISPER_INFORM" and tgt in drop:
                return None
            return real(clients, event, *a)
        fx.chat_to = fake
        return real

    def open_panel(c, tick):
        c.lua("Greenfields.PugsUI:OpenRing()")
        fx.advance(0.5)
        c.lua("local t = {} for _, id in ipairs(...) do t[id] = true end GreenfieldsRingPanel.ticked = t GreenfieldsRingPanel:Refresh()",
              c.rt.execute("return " + L(tick)))

    def seed_met(c, fulls):
        recs = {}
        for full in fulls:
            w = fx.world[full]
            recs[full.lower().replace(" ", "_")] = {"n": full, "c": w["class"], "r": w["race"], "l": w["level"], "g": w["guid"],
                                                    "z": "Deadmines", "secs": 900, "runs": 1}
        c.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() for id, r in pairs(...) do r.first, r.last, r.seen = t - 3600, t, t m[id] = r end",
              c.rt.execute("return " + L(recs)))

    for c in fx.clients:
        listen(c)
    BOOK = [("Randy", "McGee", "ROGUE", "Human"), ("Kylie", "Pike", "PRIEST", "Dwarf"), ("Mick", "Dundee", "WARRIOR", "Dwarf"),
            ("Kev", "Bloggs", "SHAMAN", "Dwarf"), ("Narelle", "Fox", "HUNTER", "Dwarf"), ("Narelle", "Kerr", "ROGUE", "Human"),
            ("Trev", "Swift", "MAGE", "Gnome"), ("Shaz", "Dunn", "DRUID", "NightElf"), ("Wayne", "Kerr", "HUNTER", "NightElf")]
    for f, s, cl, r in BOOK:
        fx.add_pug(f, s, cl, r, 60)
    fulls = [f + " " + s for f, s, *_ in BOOK]
    ids = [x.lower().replace(" ", "_") for x in fulls]
    full_of = dict(zip(ids, fulls))
    for c in fx.clients:
        seed_met(c, fulls)
    refused = [(c.name, full, rate(c, full)) for c in fx.clients for full in fulls]
    refused = [x for x in refused if x[2] != [True]]
    fx.advance(15)
    check("round2: settled, everyone's rated everyone, three votes each everywhere",
          not refused and all(all_counts(i) == [3, 3, 3] for i in ids), (refused[:3], all_counts("randy_mcgee")))

    # --- R1 / U1: one whisper a click gets out, the other four never echo back -----------------------------
    wipe()
    five = ["randy_mcgee", "kylie_pike", "mick_dundee", "narelle_fox", "shaz_dunn"]
    open_panel(spencer, five)
    log0 = ev(spencer, "#GreenfieldsDB.pugs.log")
    e0 = len(ring_events(spencer))
    spencer.Game.BlockChat("WHISPER", spencer.rt.execute("return { silent = true, perClick = 1 }"))
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(0.2)
    # the busiest Pugs gets: two looks, a share, the panel's refresh and the scan loop all waiting
    held = pugs_timers(spencer)
    fx.advance(3.8)
    went = sent_to(spencer, n0)
    wid = went[0].lower().replace(" ", "_") if len(went) == 1 else None
    others = [i for i in five if i != wid]
    at4 = [status(spencer, i) for i in others]
    check("timers: everything Pugs is waiting on shares one live C_Timer", held == 1, held)
    fx.advance(5)
    spencer.Game.BlockChat("WHISPER", False)
    evs = ring_events(spencer, e0)
    check("R1: perClick 1, five ticked: one went, got there, and every client hears it", wid in five and len(whispers(spencer)) - n0 == 5
          and status(spencer, wid) == "got" and all(has(c, "rang", wid) for c in fx.clients), (went, wid and status(spencer, wid)))
    check("R1: the other four are still 'sent' at 4 s (the 3 s look only drops the batch to one)", at4 == ["sent"] * 4
          and ev(spencer, "Greenfields.Pugs.T.RING_BATCH") == 1, at4)
    check("R1: by 8 s the four are 'unsure'", [status(spencer, i) for i in others] == ["unsure"] * 4, [status(spencer, i) for i in others])
    check("R1: unsure: unstamped on every client", not any(has(c, "rang", i) for c in fx.clients for i in others),
          [(c.name, i) for c in fx.clients for i in others if has(c, "rang", i)])
    check("R1: unsure: the cap's given back (only the one that went counts)", ev(spencer, "#GreenfieldsDB.pugs.log") == log0 + 1,
          (log0, ev(spencer, "#GreenfieldsDB.pugs.log")))
    check("R1: GF_PUG_RING (id, unsure) for each, then (nil, undone, ids, quiet)", all(i + ":unsure" in evs for i in others)
          and any(x.startswith("nil:undone:") and x.endswith(":quiet") and all(i in x for i in others) for x in evs), evs)
    check("R1: unsure ones are still Pug finder candidates", set(others) <= set(cands(spencer)) and set(others) <= set(cands(bazza)),
          (cands(spencer), cands(bazza)))
    check("U1: quiet: the four are left unticked", not (set(others) & set(ticked(spencer))), ticked(spencer))
    st = panel_status(spencer, others[0])
    check("U1: quiet: the row says unconfirmed", "Unconfirmed. It may not have sent." in st, st)
    check("U1: quiet: the result line says how many and what to do", "4 unconfirmed. Tick them again to retry." in note(spencer),
          note(spencer))
    n1 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(1)
    check("U1: a second Send whispers none of them (nobody ticked them)", len(whispers(spencer)) == n1, sent_to(spencer, n1))
    check("U1: unsure rows are tickable by hand", tick_row(spencer, others[0]) and ticked(spencer) == [others[0]], ticked(spencer))
    click(spencer, RP + ".send")
    fx.advance(9)
    check("U1: and Send then whispers just that one, once", sent_to(spencer, n1) == [full_of[others[0]]], sent_to(spencer, n1))
    check("R1: the echo this time: got, shared, and in the cap", status(spencer, others[0]) == "got" and has(bazza, "rang", others[0])
          and ev(spencer, "#GreenfieldsDB.pugs.log") == log0 + 2, (status(spencer, others[0]), ev(spencer, "#GreenfieldsDB.pugs.log")))
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- R1 / U1: a lone whisper whose echo never comes; then it comes late -----------------------------------
    wipe()
    open_panel(spencer, ["kylie_pike"])
    log0 = ev(spencer, "#GreenfieldsDB.pugs.log")
    real = no_inform({"Kylie Pike"})
    try:
        n0 = len(whispers(spencer))
        click(spencer, RP + ".send")
        fx.advance(9)
        s9 = status(spencer, "kylie_pike")
        t9 = ticked(spencer)
        fx.advance(30)
        spencer.lua("GreenfieldsRingPanel:Refresh()")
        fx.advance(0.5)
        t40 = ticked(spencer)
    finally:
        fx.chat_to = real
    check("R1: no echo for a lone whisper: unsure, not shared, cap given back", s9 == "unsure"
          and not any(has(c, "rang", "kylie_pike") for c in fx.clients) and ev(spencer, "#GreenfieldsDB.pugs.log") == log0,
          (s9, ev(spencer, "#GreenfieldsDB.pugs.log")))
    check("U1: never ticked again by itself", t9 == [] and t40 == [], (t9, t40))
    check("U1: and never whispered twice", sent_to(spencer, n0) == ["Kylie Pike"], sent_to(spencer, n0))
    fx.chat_to([spencer], "CHAT_MSG_WHISPER_INFORM", "Hi Kylie".encode(), "Kylie Pike")
    fx.advance(2)
    check("R1: the late echo re-stamps it, puts it in the cap and shares it", status(spencer, "kylie_pike") == "got"
          and has(spencer, "rang", "kylie_pike") and has(bazza, "rang", "kylie_pike") and has(shazza, "rang", "kylie_pike")
          and ev(spencer, "#GreenfieldsDB.pugs.log") == log0 + 1, (status(spencer, "kylie_pike"), ev(spencer, "#GreenfieldsDB.pugs.log")))
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- R1 / U1: a real block takes back at once and ticks them again -------------------------------------------
    wipe()
    open_panel(spencer, ["trev_swift", "wayne_kerr"])
    e0 = len(ring_events(spencer))
    spencer.Game.BlockChat("WHISPER", True)
    n0 = len(whispers(spencer))
    click(spencer, RP + ".send")
    fx.advance(1)
    spencer.Game.BlockChat("WHISPER", False)
    evs1 = ring_events(spencer, e0)
    check("R1: a real block: taken back at once, cause blocked", any(x.startswith("nil:undone:") and x.endswith(":blocked") for x in evs1)
          and status(spencer, "trev_swift") is None and not has(spencer, "rang", "trev_swift"), evs1)
    check("U1: blocked: both ticked again, and it says so", {"trev_swift", "wayne_kerr"} <= set(ticked(spencer))
          and "2 didn't go through. One at a time from here." in note(spencer), (ticked(spencer), note(spencer)))
    fx.advance(9)
    check("R1: blocked: nothing more happens at the echo look", not any(":unsure" in x for x in ring_events(spencer, e0))
          and sent_to(spencer, n0) == [], ring_events(spencer, e0))
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- R3: the reply wording, every example, and what a reply does ---------------------------------------------
    table = [("yes", ["yes", "y", "yep no dramas", "sure, no problem", "no probs, inv me", "keen! no gear yet but", "omw, no rush",
                      "no dramas", "no worries", "nah yeah", "ok", "busy till 8 but keen", "yeah inv", "1", "+", "sweet", "np",
                      "yeah mate inv", "dont stop me now im keen", "stop it lol keen"]),
             ("no", ["nah", "no thanks", "nah busy tonight", "yeah nah", "nah see ya", "nah sweet, next time",
                     "nah no worries maybe next week", "no worries maybe next week", "yeah next week", "ok but next week",
                     "not tonight sorry", "nope", "nah ok", "maybe later", "ye nah", "yea nah", "can't tonight, keen next week",
                     "im keen but cant tonight", "naw", "never"]),
             ("stop", ["stop whispering me", "not interested", "piss off", "ok stop", "yeah nah, piss off", "don't whisper me"]),
             ("nil", ["who is this", "what raid?", "lol", "not sure", "maybe", "no idea what raid", "dunno", "stopped by 10",
                      "invited?", "10 mins"])]
    phrases = [p for _, ps in table for p in ps]
    got = lst(spencer.eval_json("(function(l) local o = {} for i, s in ipairs(l) do o[i] = Greenfields.Pugs.ReplyKind(s) or 'nil' end "
                                "return o end)(%s)" % L(phrases)))
    got = dict(zip(phrases, got))
    wrong = {p: got.get(p) for want, ps in table for p in ps if got.get(p) != want}
    check("R3: ReplyKind: every example in the table", not wrong and len(got) == len(phrases), wrong)
    cl = lst(spencer.eval_json("(function(l) local o = {} for i, s in ipairs(l) do o[i] = { Greenfields.Pugs.Classify(s) } end "
                               "return o end)(%s)" % L(["ok stop", "nah see ya", "yeah inv", "lol"])))
    check("R3: Classify: a yes is a yes; a no and a stop are a no; nothing's neither",
          cl == [[False, True], [False, True], [True, False], [False, False]], cl)
    wipe()
    four = ["randy_mcgee", "kylie_pike", "mick_dundee", "kev_bloggs"]
    r = ring(spencer, four)
    fx.advance(1.5)
    for i, text in zip(four, ["ok stop", "nah see ya", "busy till 8 but keen", "who is this"]):
        fx.pug_whisper(spencer, full_of[i], text)
    fx.advance(3)
    check("R3: onWhisper: 'ok stop' is Don't whisper, and the guild's told", r == "4:nil:0:" and has(spencer, "noRing", "randy_mcgee")
          and has(bazza, "noRing", "randy_mcgee") and has(shazza, "noRing", "randy_mcgee"), r)
    check("R3: onWhisper: 'nah see ya' is a said-no, and the guild's told", has(spencer, "saidNo", "kylie_pike") and has(bazza, "saidNo", "kylie_pike")
          and not has(bazza, "noRing", "kylie_pike"))
    check("R3: onWhisper: 'busy till 8 but keen' is a yes", status(spencer, "mick_dundee") == "keen" and not has(bazza, "saidNo", "mick_dundee"),
          status(spencer, "mick_dundee"))
    check("R3: onWhisper: 'who is this' is just a reply", status(spencer, "kev_bloggs") == "replied" and not has(bazza, "saidNo", "kev_bloggs")
          and not has(bazza, "noRing", "kev_bloggs"), status(spencer, "kev_bloggs"))

    # --- R5: Allow whispers means now, on every client -------------------------------------------------------------
    bazza.lua("local p, t = GreenfieldsDB.pugs, GetServerTime() p.noRing.kylie_pike = t p.replied.kylie_pike = { t = t, text = 'nah' } "
              "Greenfields.Pugs:Invalidate()")
    four_on = [has(bazza, k, "kylie_pike") for k in ("noRing", "saidNo", "replied", "rang")]
    r = spencer.eval_json("{Greenfields.Pugs:RingAgain('kylie_pike')}")
    fx.advance(2)
    four_off = [has(bazza, k, "kylie_pike") for k in ("noRing", "saidNo", "replied", "rang")]
    check("R5: Spencer's Allow whispers clears Don't whisper, said no, the reply and the sent stamp on Bazza", r == [True]
          and four_on == [True] * 4 and four_off == [False] * 4, (four_on, four_off))
    check("R5: and on Spencer, straight away", status(spencer, "kylie_pike") is None
          and not any(has(spencer, k, "kylie_pike") for k in ("noRing", "saidNo", "replied", "rang")), status(spencer, "kylie_pike"))
    n0 = len(whispers(bazza))
    r = ring(bazza, ["kylie_pike"])
    fx.advance(1)
    check("R5: then Bazza's Ring sends to her", r == "1:nil:0:" and sent_to(bazza, n0) == ["Kylie Pike"], (r, sent_to(bazza, n0)))

    # --- U3: a pug who joins my group, then leaves, can be ticked again ---------------------------------------
    wipe()
    open_panel(spencer, ["trev_swift"])
    fx.set_group("party", ["Spencer", "Trev Swift"], "Spencer")
    fx.advance(4)
    in_grp = [ticked(spencer), tick_row(spencer, "trev_swift"), spencer.eval_json(RP + ".canTick.trev_swift")]
    fx.clear_group()
    fx.advance(4)
    after = ticked(spencer)
    check("U3: in my group: unticked, can't be ticked, but kept", in_grp[0] == [] and in_grp[1] is False and in_grp[2] is True, in_grp)
    check("U3: left the group: not ticked behind my back, but tickable again", after == [] and tick_row(spencer, "trev_swift"),
          (after, ticked(spencer)))
    spencer.lua("GreenfieldsRingPanel:Hide()")

    # --- R2: markers carry their author ------------------------------------------------------------------------------
    r1 = shazza.eval_json("{Greenfields.Store:Put('pugs', '!clear:randy_mcgee:Bazza', { t = GetServerTime() })}")
    r2 = shazza.eval_json("{Greenfields.Store:Put('pugs', '!clear:randy_mcgee:Shazza', { t = GetServerTime() })}")
    fx.advance(10)
    held = [c.eval_json("Greenfields.Store:Get('pugs', '!clear:randy_mcgee:Shazza') ~= nil") for c in fx.clients]
    check("R2: a member can't write a marker in an officer's name", lst(r1)[:1] == [False]
          and not any(c.eval_json("Greenfields.Store:Get('pugs', '!clear:randy_mcgee:Bazza') ~= nil") for c in fx.clients), r1)
    check("R2: a member's own marker is stored everywhere and counts for nothing", r2 == [True] and held == [True] * 3
          and all_counts("randy_mcgee") == [3, 3, 3], (r2, held, all_counts("randy_mcgee")))
    r3 = bazza.eval_json("{Greenfields.Pugs:Clear('randy_mcgee')}")
    fx.advance(10)
    check("R2: an officer's marker clears Randy on every client", r3 == [True] and all_counts("randy_mcgee") == [0, 0, 0]
          and all(c.eval_json("Greenfields.Store:Get('pugs', '!clear:randy_mcgee:Bazza') ~= nil") for c in fx.clients),
          (r3, all_counts("randy_mcgee")))
    vd = [spencer.eval_json("Greenfields.Pugs.ValidDoc(%s, { t = GetServerTime() })" % L(x))
          for x in ("!clear:randy_mcgee", "!voter:bazza_greenfield", "!clear:randy_mcgee:Bazza", "!voter:bazza_greenfield:Bazza")]
    check("R2: the old two-part marker ids are invalid", vd == [False, False, True, True], vd)
    fx.advance(30)
    dg = [str(c.eval_json("(function() local d = Greenfields.Store:Digest('pugs') return d[1] .. '/' .. d[2] .. '/' .. d[3] end)()"))
          for c in fx.clients]
    check("R2: every client's pugs digest agrees", len(set(dg)) == 1, dg)

    # --- R6 / U4: Kudos all on a six pug card rates the four shown; two wait on the tab ------------------------------
    six = ["narelle_kerr", "trev_swift", "shaz_dunn", "wayne_kerr", "narelle_fox", "mick_dundee"]
    for i in six:
        spencer.lua("Greenfields.Pugs:Retract(%s)" % L(i))
    fx.advance(1)
    c0 = {i: counts(spencer, i) for i in six}
    spencer.lua("Greenfields.cdb.pugs.asks = {} table.insert(Greenfields.cdb.pugs.asks, { id = 'r2six', t = GetServerTime(), "
                "z = 'Hyjal Summit', secs = 9000, pugs = %s, people = {} }) Greenfields.Pugs:Invalidate()" % L(six))
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1])")
    fx.advance(1)
    rows = lst(spencer.eval_json("(function() local o = {} for _, r in ipairs(GreenfieldsPugPrompt.rows) do "
                                 "if r:IsShown() then o[#o + 1] = r.id end end return o end)()"))
    more = strip(spencer.eval_json(PR + ".more:IsShown() and " + PR + ".more.label:GetText()"))
    gt = tips(spencer, PR + ".good")
    click(spencer, PR + ".good")
    fx.advance(3)
    shown, rest = rows, [i for i in six if i not in rows]
    c1 = {i: counts(spencer, i) for i in six}
    asks = lst(spencer.eval_json("Greenfields.Pugs:Asks()"))
    check("U4: the card shows four and says the other two wait", len(shown) == 4 and more == "+2 more wait on the Pugs tab"
          and "The other 2 wait on the Pugs tab." in gt, (shown, more, gt))
    check("R6: Kudos all rates the four on the card", all(c1[i] == c0[i] + 1 for i in shown), (c0, c1))
    check("R6: and leaves the two off the card unrated", len(rest) == 2 and all(c1[i] == c0[i] for i in rest), (c0, c1))
    check("R6: the ask stays with just those two", len(asks) == 1 and sorted(lst((asks[0] or {}).get("pugs"))) == sorted(rest), asks)
    fx.advance(10)
    check("U4: and the card doesn't pop back up", not spencer.eval_json(PR + ":IsShown()"))

    # --- N1: someone on the card gets rated from the tab while it's up: the two off the card still wait ---------------
    for i in six:
        spencer.lua("Greenfields.Pugs:Retract(%s)" % L(i))
    fx.advance(1)
    spencer.lua("Greenfields.cdb.pugs.asks = {} table.insert(Greenfields.cdb.pugs.asks, { id = 'r2six2', t = GetServerTime(), "
                "z = 'Hyjal Summit', secs = 9000, pugs = %s, people = {} }) Greenfields.Pugs:Invalidate()" % L(six))
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1])")
    fx.advance(1)
    rows2 = lst(spencer.eval_json("(function() local o = {} for _, r in ipairs(GreenfieldsPugPrompt.rows) do "
                                  "if r:IsShown() then o[#o + 1] = r.id end end return o end)()"))
    off2 = [i for i in six if i not in rows2]
    rr = rate(spencer, rows2[0] if rows2 else "nobody")
    fx.advance(1)
    more2 = strip(spencer.eval_json(PR + ".more:IsShown() and " + PR + ".more.label:GetText()"))
    click(spencer, PR + ".good")
    fx.advance(3)
    asks2 = lst(spencer.eval_json("Greenfields.Pugs:Asks()"))
    check("N1: one on the card rated from the tab meanwhile: Kudos all still leaves the two off the card waiting",
          lst(rr)[:1] == [True] and len(off2) == 2 and more2 == "+2 more wait on the Pugs tab" and len(asks2) == 1
          and sorted(lst((asks2[0] or {}).get("pugs"))) == sorted(off2), (rr, rows2, more2, asks2))
    spencer.lua("Greenfields.cdb.pugs.asks = {} Greenfields.Pugs:Invalidate()")

    # --- N2: an officer's Allow whispers lands while my whisper to them still waits on its echo: the echo still counts ---
    wipe()
    log0 = ev(spencer, "#GreenfieldsDB.pugs.log")
    real = no_inform({"Kev Bloggs"})
    try:
        r = ring(spencer, ["kev_bloggs"])
        fx.advance(1)
        ra = bazza.eval_json("{Greenfields.Pugs:RingAgain('kev_bloggs')}")
        fx.advance(2)
        mid = status(spencer, "kev_bloggs")
    finally:
        fx.chat_to = real
    fx.chat_to([spencer], "CHAT_MSG_WHISPER_INFORM", "Hi Kev".encode(), "Kev Bloggs")
    fx.advance(2)
    check("N2: an Allow whispers mid-echo leaves my waiting whisper be, and the echo still lands", str(r).startswith("1:")
          and ra == [True] and mid == "sent" and status(spencer, "kev_bloggs") == "got"
          and ev(spencer, "#GreenfieldsDB.pugs.log") == log0 + 1, (r, ra, mid, status(spencer, "kev_bloggs"),
                                                                     ev(spencer, "#GreenfieldsDB.pugs.log"), log0))
    fx.advance(10)

    # --- R4: a /reload doesn't settle; a real login does ----------------------------------------------------------------
    def relogin(c, ui_reload):
        _login = fx.login

        def login_again(nc, **kw):
            for full, rec in fx.pugs.items():
                nc.Game.AddPlayer(nc.rt.execute("return " + L({k: v for k, v in rec.items() if k not in ("online", "full")})))
            _login(nc, **kw)
        fx.login = login_again
        try:
            reload_client(fx, res, c, report=False, ui_reload=ui_reload)
        finally:
            fx.login = _login
        nc = fx.by_name[c.name]
        nc.set_scenario("pugs-round2")
        return nc

    shazza = relogin(shazza, True)
    s1 = ev(shazza, "Greenfields.Pugs:Settling()")
    r = rate(shazza, "Wayne Kerr", -1)
    check("R4: after a /reload: not settling, and Rate works", s1 is False and r == [True], (s1, r))
    shazza = relogin(shazza, False)
    s2 = ev(shazza, "Greenfields.Pugs:Settling()")
    r = rate(shazza, "Wayne Kerr", 1)
    fx.advance(100)
    s3 = ev(shazza, "Greenfields.Pugs:Settling()")
    check("R4: after a real login: settling for two minutes, and Rate waits", s2 is True and r == [False, "settling"] and s3 is False,
          (s2, r, s3))

    # --- the whole of it ------------------------------------------------------------------------------------------------
    for c in fx.clients:
        rep = collect_client_report(c)
        check("round2: no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], (rep["errors"] + rep["addonErrors"])[:3])
        check("round2: nothing blocked or forbidden on " + c.name, not rep["forbidden"], rep["forbidden"][:3])
        ws = [x for x in whispers(c) if x.get("scenario") == "pugs-round2"]
        check("round2: every whisper on %s to a full name, from a click" % c.name,
              all(" " in (x.get("target") or "") and x.get("hw") for x in ws),
              [x for x in ws if not (" " in (x.get("target") or "") and x.get("hw"))][:3])
    return fx


def scenario_pugs(res, render_dir):
    """Pugs (Modules/Pugs.lua, Modules/PugsUI.lua and the Residents page's tab for them): who counts
    as a pug, the ask after ten minutes together, Kudos and Pleb landing in the shared book, the stars
    everyone works out the same, officers' markers, the Pug finder (whispers only from a click, to full
    names, a few at a time), replies, invites, the tooltip and the right-click menu, and the Residents
    tab still working beside it. Renders the tab, the rating card and the Pug finder (run with
    GF_RENDER_SCALE=1.33 to see them at Spencer's size). A failed check fails the run."""
    sc = res.scenario("pugs")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("pugs: %s (got %r)" % (name, got))

    L = to_lua
    sim = Sim(3, "pugs")
    sim.boot(stagger=3, settle=60)
    for c in sim.clients:
        c.set_scenario("pugs")
    spencer, bazza, shazza = sim.clients[:3]      # Spencer's GM, Bazza's an officer, Shazza's a member
    scene_dir = None
    if render_dir:
        scene_dir = os.path.join(render_dir, "scenes")
        os.makedirs(scene_dir, exist_ok=True)

    PAGE = "Greenfields.UI.pages.roster.frame"
    V = PAGE + ".views.pugs"
    PR, RP = "GreenfieldsPugPrompt", "GreenfieldsRingPanel"
    DM = {"name": "Deadmines", "type": "party", "difficultyID": 1, "difficultyName": "Normal", "maxPlayers": 5,
          "instanceID": 36, "groupSize": 5}
    WSG = {"name": "Warsong Gulch", "type": "pvp", "difficultyID": 0, "difficultyName": "", "maxPlayers": 10,
           "instanceID": 489, "groupSize": 10}

    def ev(c, expr):
        return c.eval_json(expr)

    def tbl(v):
        return v if isinstance(v, dict) else {}

    def lst(v):
        return v if isinstance(v, list) else []

    def members(c):
        return tbl(c.eval_json("Greenfields.Pugs.session.members"))

    def asks(c):
        return lst(c.eval_json("Greenfields.Pugs:Asks()"))

    def entry(c, x):
        e = c.eval_json("Greenfields.Pugs:Get(%s)" % L(x))
        return e if isinstance(e, dict) else None

    def rate(c, x, v, *tags):
        mask = ("Greenfields.Pugs:TagMask(%s)" % ", ".join(L(t) for t in tags)) if tags else "nil"
        return c.eval_json("{Greenfields.Pugs:Rate(%s, %s, %s)}" % (L(x), L(v), mask))

    def shown(c, expr):
        return c.eval_json("(function() local f = %s return f ~= nil and f:IsVisible() and true or false end)()" % expr)

    def page_tab(c):
        return c.eval_json(PAGE + " and " + PAGE + ".tab")

    def render(c, name, crop=MAIN_FRAME):
        if not scene_dir:
            return
        sp = os.path.join(scene_dir, name + ".json")
        queue_render(res, c, export_scene(c, sp), sp, os.path.join(render_dir, name + ".png"), crop_frame=crop)

    def layout_issues(c):
        c.MOCK.CheckLayout()
        return collect_client_report(c).get("layoutIssues") or []

    def whispers(c):
        return [m for m in c.jsonv(c.MOCK.chatLog) if m.get("chatType") == "WHISPER"]

    def shrink(c, **kw):
        c.lua("local T = Greenfields.Pugs.T " + " ".join("T.%s = %s" % (k, L(v)) for k, v in kw.items()))

    def group(names, leader="Spencer", kind="party", inst=None, clients=None):
        sim.set_group(kind, names, leader)
        sim.advance(3)
        if inst:
            for c in (clients or []):
                c.Game.EnterInstance(c.rt.execute("return " + L(inst)))

    def leave(clients=()):
        sim.clear_group()
        for c in clients:
            c.Game.LeaveInstance("Westfall")
        sim.advance(4)

    def prompt_rows(c):
        return lst(c.eval_json("(function() local o = {} for _, r in ipairs(GreenfieldsPugPrompt.rows) do "
                               "if r:IsShown() then o[#o + 1] = r.id end end return o end)()"))

    def prompt_row(c, pid):
        rows = prompt_rows(c)
        return rows.index(pid) + 1 if pid in rows else None

    def click(c, expr, button="LeftButton"):
        obj = c.rt.eval("function() return %s end" % expr)()
        return c.MOCK.UserClick(obj, button)

    def toasts(c):
        return lst(c.eval_json("rawget(_G, 'Greenfields_PugToasts')"))

    def listen(c):
        # every toast and every Pugs event, written down for the checks
        c.lua("local n, f = {}, {} rawset(_G, 'Greenfields_PugToasts', n) rawset(_G, 'Greenfields_PugToastFns', f) "
              "local UI = Greenfields.UI local o = UI.Toast "
              "UI.Toast = function(s, t) n[#n + 1] = { title = t.title, text = t.text } f[#n] = t.onClick return o(s, t) end "
              "local ev = {} rawset(_G, 'Greenfields_PugEvents', ev) "
              "for _, e in ipairs({ 'GF_PUGS_CHANGED', 'GF_PUG_ASK', 'GF_PUG_REPLIED', 'GF_PUG_RING' }) do "
              "Greenfields:On(e, function() ev[e] = (ev[e] or 0) + 1 end) end")

    def tip_lines(c):
        return [re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", str(x)) for x in lst(c.eval_json(
            "(function() local o = {} for i = 1, GameTooltip:NumLines() do local l = _G['GameTooltipTextLeft' .. i] "
            "local r = _G['GameTooltipTextRight' .. i] o[#o + 1] = ((l and l:GetText()) or '') .. ' | ' .. ((r and r:IsShown() "
            "and r:GetText()) or '') end return o end)()"))]

    def hw(c, code):
        # as a click: what the snippet returned (lua_hw hands back the call's ok first)
        r = c.lua_hw(code)
        return r[-1] if isinstance(r, tuple) else r

    def slash(c, msg):
        # typed in the chat box: a keypress, and the command itself runs a tick later
        c.MOCK.HardwareCall("/gf " + msg, c.G.SlashCmdList.GREENFIELDS, msg)
        sim.advance(0.2)

    def token_of(c, full):
        return c.eval_json("(function() for _, u in ipairs({'party1', 'party2', 'party3', 'party4'}) do local n, s = UnitFullName(u) "
                           "if n and (n .. ' ' .. tostring(s)) == %s then return u end end end)()" % L(full))

    def texts_under(c, expr):
        return [str(x) for x in lst(c.eval_json(
            "(function() local out = {} local function walk(f) for _, r in ipairs({ f:GetRegions() }) do "
            "if r.GetObjectType and r:GetObjectType() == 'FontString' and r:GetText() then out[#out + 1] = r:GetText() end end "
            "for _, k in ipairs({ f:GetChildren() }) do walk(k) end end walk(%s) return out end)()" % expr))]

    for c in sim.clients:
        listen(c)

    # --- the contract and the words ------------------------------------------------------------------
    fns = ["Book", "Get", "IdOf", "Tags", "TagMask", "TierOf", "CanRate", "Rate", "Retract", "Clear", "ClearVoter", "Met",
           "InMyGroup", "Asks", "Answer", "Later", "Drop", "Quiet", "TestAsk", "RingCandidates", "RingMessage", "Ring",
           "RingStatus", "MarkKeen", "NoRing", "InviteKeen", "Invite", "Scan", "EndSession", "Prune", "ValidDoc", "DoctorLines"]
    missing = lst(spencer.eval_json("(function() local out = {} for _, n in ipairs(%s) do if type(Greenfields.Pugs[n]) ~= 'function' "
                                    "then out[#out + 1] = n end end return out end)()" % L(fns)))
    check("api: every GF.Pugs function in the contract is there", missing == [], missing)
    missing = lst(spencer.eval_json("(function() local out = {} for _, n in ipairs(%s) do if type(Greenfields.PugsUI[n]) ~= 'function' "
                                    "then out[#out + 1] = n end end return out end)()" % L(["BuildView", "Present", "ShowTest", "OpenRing"])))
    check("api: GF.PugsUI has BuildView, Present, ShowTest and OpenRing", missing == [], missing)
    tun = spencer.eval_json("Greenfields.Pugs.T")
    want_t = {"MIN_SECS": 600, "OUT_GRACE": 300, "INST_GRACE": 600, "VOTE_GAP": 43200, "ASK_TTL": 86400, "MET_DAYS": 30, "SCAN": 60,
              "RING_GAP": 21600, "BOUNCE_GAP": 1800, "RING_BATCH": 5, "RING_CAP": 25, "PLEB_DAY": 15, "BUCKETS": 10, "BUCKET_MAX": 15,
              "SAID_NO_DAYS": 7, "SETTLE": 120, "RING_ECHO": 8}
    check("api: the tunables start where the spec has them", tun == want_t, tun)
    check("api: session, diag and ValidDoc", spencer.eval_json(
        "type(Greenfields.Pugs.session.members) == 'table' and type(Greenfields.Pugs.diag) == 'table' "
        "and type(Greenfields.Pugs.ValidDoc) == 'function'") is True)
    sets = spencer.eval_json("{Greenfields.db.settings.pugAsk, Greenfields.db.settings.tooltipPugs, Greenfields.db.settings.pugMenu}")
    check("settings: asks on, stars on tooltips, the menu off till it's been tried", sets == [True, True, False], sets)

    tags = lst(spencer.eval_json("Greenfields.Pugs:Tags()"))
    check("tags: 15 of them, bits 1 to 15", [t.get("bit") for t in tags] == list(range(1, 16)), tags)
    check("tags: the keys never move", [t.get("key") for t in tags] == [
        "tank", "healer", "melee", "ranged", "tactics", "pumps", "value", "snacks", "rez", "ninja", "puller", "runner", "afk", "fire", "mouthy"],
        [t.get("key") for t in tags])
    check("tags: four roles, five good, six bad", [t.get("kind") for t in tags] == ["role"] * 4 + ["good"] * 5 + ["bad"] * 6)
    check("tags: the labels", [t.get("text") for t in tags][4:] == [
        "Knows the fights", "Pumps", "Friendly", "Brings consumes", "Rezzed me", "Ninja looter",
        "Overpulls", "Left mid-run", "AFK mid-pull", "Stood in the fire", "Toxic"])
    masks = spencer.eval_json("{Greenfields.Pugs:TagMask('tank', 'tactics'), Greenfields.Pugs:TagMask(1, 5), Greenfields.Pugs:TagMask(), "
                              "Greenfields.Pugs:TagMask('mouthy'), Greenfields.Pugs:TagMask('tank', 'tank')}")
    check("tags: TagMask by key or bit", masks == [17, 17, 0, 16384, 1], masks)
    tiers = spencer.eval_json("(function() local o = {} for _, h in ipairs({1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5}) do "
                              "o[#o + 1] = Greenfields.Pugs:TierOf(h, 3).key end o[#o + 1] = Greenfields.Pugs:TierOf(nil, 0).key return o end)()")
    check("tiers: SuperPleb, Pleb, OK, Good, Great from the half-star shown",
          tiers == ["superpleb", "superpleb", "pleb", "pleb", "ok", "good", "good", "great", "great", "none"], tiers)
    texts = spencer.eval_json("(function() local o = {} for _, h in ipairs({1, 2, 3, 4, 5}) do o[#o + 1] = Greenfields.Pugs:TierOf(h, 1).text end "
                              "o[#o + 1] = Greenfields.Pugs:TierOf(nil, 0).text return o end)()")
    check("tiers: the names", texts == ["SuperPleb", "Pleb", "OK", "Good", "Great", "Unrated"], texts)
    for k, p, stars, half, tier in [(1, 0, 4.0, 4.0, "good"), (2, 0, 4.33, 4.5, "great"), (0, 1, 2.0, 2.0, "pleb"),
                                    (0, 2, 1.67, 1.5, "superpleb"), (1, 1, 3.0, 3.0, "ok"), (2, 1, 3.5, 3.5, "good"),
                                    (0, 3, 1.5, 1.5, "superpleb"), (3, 4, 2.75, 3.0, "ok"), (5, 0, 4.67, 4.5, "great"),
                                    (10, 0, 4.82, 5.0, "great")]:
        got = spencer.eval_json("(function() local e = { kudos = %d, pleb = %d } Greenfields.Pugs.Score(e) "
                                "return { e.stars, e.half, e.tier.key, e.n } end)()" % (k, p))
        check("stars: %d kudos, %d pleb -> %.2f, shows %.1f, %s" % (k, p, stars, half, tier),
              got and abs(got[0] - stars) < 0.01 and got[1] == half and got[2] == tier and got[3] == k + p, got)
    got = spencer.eval_json("(function() local e = { kudos = 0, pleb = 0 } Greenfields.Pugs.Score(e) "
                            "return { e.stars == nil, e.half == nil, e.tier.key, e.oneWord } end)()")
    check("stars: no votes, no stars", got == [True, True, "none", False], got)

    # --- names: a pug is their full name ----------------------------------------------------------
    check("names: IdOf", spencer.eval_json("Greenfields.Pugs:IdOf('Randy McGee')") == "randy_mcgee")
    vf = {"Randy McGee": True, "Randy": False, "A B": True, "AB": False, "Ren\u00e9e Smith": True, "Randy Mc Gee": False,
          " Randy": False, "Randy ": False, "Ran|dy McGee": False, "Ran:dy McGee": False, "Randy\tMcGee": False,
          "a" * 23 + " " + "b" * 24: True, "a" * 24 + " " + "b" * 24: False}
    got = {k: spencer.eval_json("Greenfields.Pugs.ValidFull(%s)" % L(k)) for k in vf}
    check("names: a full name is 3-48 bytes, one space between two parts, no | or : or control bytes, accents fine",
          got == vf, {k: v for k, v in got.items() if v != vf[k]})

    # --- the empty tab, before there are any pugs ------------------------------------------------------
    spencer.lua("Greenfields.UI:OpenMain('roster')")
    sim.advance(1)
    check("tab: the page opens on Residents", page_tab(spencer) == "residents", page_tab(spencer))
    check("tab: Residents has its refresh, filter and search", [shown(spencer, PAGE + "." + k) for k in ("refresh", "filterDD", "searchBox")]
          == [True, True, True])
    check("tab: Pugs isn't built till it's picked", spencer.eval_json(V + " == nil") is True)
    spencer.lua("Greenfields.UI:ShowPage('roster', 'pugs')")
    sim.advance(1)
    check("tab: 'pugs' opens Pugs", page_tab(spencer) == "pugs", page_tab(spencer))
    check("tab: Pugs hides the street's refresh, filter and search",
          [shown(spencer, PAGE + "." + k) for k in ("refresh", "filterDD", "searchBox")] == [False, False, False])
    check("tab: the Residents body sits out", shown(spencer, PAGE + ".views.residents") is False)
    check("tab: the Pugs view is up", shown(spencer, V) is True)
    check("empty: No pugs yet", shown(spencer, V + ".emptyNone") is True
          and spencer.eval_json(V + ".emptyNone.heading:GetText()") == "No pugs yet")
    lines = spencer.eval_json(V + ".emptyNone.text:GetText()") or ""
    check("empty: says how it works", "Group with a pug for 10 minutes and we'll ask how they went." in lines
          and "Kudos or Pleb them from this list any time after." in lines
          and "Once there are top-rated pugs, the Pug finder whispers them for raid night." in lines, lines)
    check("empty: the Pug finder's greyed, nobody's rated 3 stars", spencer.eval_json("{%s.ringBtn:IsEnabled() and true or false, %s.ringBtn.none}" % (V, V))
          == [False, True])
    spencer.Game.CursorTo(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.ringBtn)
    spencer.MOCK.UserEnter(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.ringBtn)
    tl = tip_lines(spencer)
    check("empty: the Pug finder's tooltip says why", any("Nobody to whisper yet. It takes 3 stars or better, and more kudos than plebs." in x for x in tl), tl)
    spencer.MOCK.UserLeave(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.ringBtn)
    spencer.lua("GameTooltip:Hide()")
    check("layout ok: the empty tab", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-empty")
    click(spencer, V + ".emptyNone.action")
    sim.advance(0.5)
    rows = prompt_rows(spencer)
    check("empty: 'Show me the rating card' shows it with three made-up pugs", shown(spencer, PR) is True and len(rows) == 3, rows)
    check("test card: says it's a preview", "preview" in (spencer.eval_json(PR + ".sub:GetText()") or ""), spencer.eval_json(PR + ".sub:GetText()"))
    click(spencer, PR + ".close")
    sim.advance(0.6)
    check("test card: Close shuts it, nothing kept", shown(spencer, PR) is False and asks(spencer) == [])
    spencer.lua("Greenfields.UI:RefreshPage('roster')")
    sim.advance(0.5)
    check("tab: a refresh stays on Pugs", page_tab(spencer) == "pugs", page_tab(spencer))
    spencer.lua("Greenfields.UI:HideMain()")
    sim.advance(0.3)
    spencer.lua("Greenfields.UI:OpenMain('roster')")
    sim.advance(0.5)
    check("tab: open it again and it's back on Residents", page_tab(spencer) == "residents", page_tab(spencer))
    check("tab: the street's search is back", shown(spencer, PAGE + ".searchBox") is True)
    spencer.lua("Greenfields.UI:ShowPage('roster', 'pugs')")
    sim.advance(0.3)
    spencer.lua("Greenfields.UI:ShowPage('home')")
    sim.advance(0.3)
    spencer.lua("Greenfields.UI:ShowPage('roster')")
    sim.advance(0.3)
    check("tab: another page and back lands on Residents", page_tab(spencer) == "residents", page_tab(spencer))
    spencer.lua("Greenfields.UI:ShowPage('roster', 'residents')")
    sim.advance(0.3)
    check("tab: 'residents' picks Residents", page_tab(spencer) == "residents")
    spencer.lua("Greenfields.UI:HideMain()")

    # --- pugs ---------------------------------------------------------------------------------------
    sim.add_pug("Randy", "McGee", "ROGUE", "Human", 60, guild="Southshore Swingers")
    sim.add_pug("Bazza", "Smith", "PRIEST", "Dwarf", 60)          # Bazza's namesake
    sim.add_pug("Kylie", "Pike", "PRIEST", "Dwarf", 60)           # guildie Kylie's namesake
    sim.add_pug("Bevan", "Doyle", "WARRIOR", "NightElf", 58)
    sim.add_pug("Tracey", "Dunn", "DRUID", "NightElf", 60)
    sim.add_pug("Wally", "Walkabout", "HUNTER", "NightElf", 60, online=False)
    # Macca's left the guild this session: the roster's said "Macca Greenfield", so he's still one of ours
    for c in sim.clients:
        c.Game.RemoveMember("Macca", None)
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(6)

    # --- run A: in a fight nobody starts; a guildie out of range isn't a pug; 7 minutes isn't enough ---
    spencer.Game.SetCombat(True)
    sim.set_group("party", ["Spencer", "Bazza", "Davo", "Randy McGee", "Bazza Smith"], "Spencer")
    sim.set_member("Davo", far=True)
    sim.advance(15)
    check("reads: in a fight nobody starts", members(spencer) == {}, members(spencer))
    check("reads: a read in a fight is incomplete", ev(spencer, "Greenfields.Pugs.diag.incomplete") >= 1)
    spencer.Game.SetCombat(False)
    sim.advance(5)
    m = members(spencer)
    check("reads: after the fight the two pugs start, the namesake too", sorted(m) == ["bazza_smith", "randy_mcgee"], sorted(m))
    m = members(bazza)
    check("reads: on Bazza's own client his namesake's a pug and he isn't", sorted(m) == ["bazza_smith", "randy_mcgee"], sorted(m))
    u = token_of(spencer, "Davo Greenfield")
    far = spencer.eval_json("{ g = GetGuildInfo(%s) or 'none', m = UnitIsInMyGuild(%s) and 'yes' or 'no' }" % (L(u), L(u)))
    check("reads: Davo's out of range (no guild from the client) and still not a pug", "davo_greenfield" not in members(spencer)
          and far == {"g": "none", "m": "no"}, (u, far))
    for c in (spencer, bazza):
        c.Game.EnterInstance(c.rt.execute("return " + L(DM)))
    sim.advance(25)
    check("session: in Deadmines", spencer.eval_json("{Greenfields.Pugs.session.inInstance, Greenfields.Pugs.session.z}") == [True, "Deadmines"])
    check("rate: not before ten minutes together", rate(spencer, "Randy McGee", 1) == [False, "notmet"])
    spencer.lua("Greenfields.db.settings.pugMenu = true")
    ent = lst(spencer.unit_menu("party3"))
    txt = {e.get("text"): e.get("enabled") for e in ent}
    check("menu: before ten minutes the two are there, greyed", txt.get("Kudos (after 10 minutes together)") is False
          and txt.get("Pleb (after 10 minutes together)") is False and "Greenfields" in txt and "Pugs page" in txt, ent)
    ok, why = spencer.click_menu("Kudos (after 10 minutes together)")
    check("menu: a greyed one does nothing", (ok, why) == (False, "disabled") and (entry(spencer, "randy_mcgee") or {}).get("n") == 0,
          (ok, why, (entry(spencer, "randy_mcgee") or {}).get("n")))
    spencer.lua("Greenfields.db.settings.pugMenu = false")
    check("menu: setting off, nothing", lst(spencer.unit_menu("party3")) == [])
    # names and GUIDs hidden for a couple of reads: incomplete, nobody's time ends, the run goes on
    inc0, sec0 = ev(spencer, "Greenfields.Pugs.diag.incomplete"), ev(spencer, "Greenfields.Pugs.diag.skippedSecret")
    started = ev(spencer, "Greenfields.Pugs.session.started")
    spencer.Game.SetSecret("names", True)
    spencer.Game.SetSecret("guids", True)
    sim.advance(130)
    m = members(spencer)
    spencer.Game.SetSecret("names", False)
    spencer.Game.SetSecret("guids", False)
    inc1, sec1 = ev(spencer, "Greenfields.Pugs.diag.incomplete"), ev(spencer, "Greenfields.Pugs.diag.skippedSecret")
    check("reads: hidden names make the reads incomplete", inc1 >= inc0 + 2 and sec1 > sec0, (inc0, inc1, sec0, sec1, ev(spencer, "Greenfields.Pugs.diag.lastRead")))
    check("reads: an incomplete read ends nobody's time and not the run", sorted(m) == ["bazza_smith", "randy_mcgee"]
          and not any(x.get("left") or x.get("closed") for x in m.values()) and ev(spencer, "Greenfields.Pugs.session.started") == started, m)
    sim.advance(250)
    leave((spencer, bazza))
    check("ask: seven minutes in Deadmines isn't enough", asks(spencer) == [] and asks(bazza) == [], asks(spencer))
    check("ask: the doctor says why", "nobody long enough" in (ev(spencer, "Greenfields.Pugs.diag.noAsk") or ""),
          ev(spencer, "Greenfields.Pugs.diag.noAsk"))
    check("session: leaving ends it", ev(spencer, "Greenfields.Pugs.session.started") is None)

    # --- run B: a fight hides who left; 13 minutes and the ask goes up --------------------------------
    group(["Spencer", "Bazza", "Davo", "Randy McGee", "Bazza Smith"], inst=DM, clients=(spencer, bazza))
    sim.set_member("Davo", far=True)
    sim.advance(120)
    spencer.Game.SetCombat(True)
    sim.set_group("party", ["Spencer", "Bazza", "Davo", "Randy McGee"], "Spencer")
    sim.set_member("Davo", far=True)
    sim.advance(70)
    m = members(spencer).get("bazza_smith") or {}
    mb = members(bazza).get("bazza_smith") or {}
    check("reads: in a fight a pug who's gone isn't marked gone", m and not m.get("left") and not m.get("closed"), m)
    check("reads: out of the fight (Bazza's client) the same read sees him go", mb.get("left") is not None, mb)
    sim.set_group("party", ["Spencer", "Bazza", "Davo", "Randy McGee", "Bazza Smith"], "Spencer")
    sim.set_member("Davo", far=True)
    spencer.Game.SetCombat(False)
    sim.advance(560)
    check("rate: after ten minutes together, in the group", spencer.eval_json("{Greenfields.Pugs:CanRate('Randy McGee')}") == [True],
          spencer.eval_json("{Greenfields.Pugs:CanRate('Randy McGee')}"))
    check("rate: in my group", spencer.eval_json("Greenfields.Pugs:InMyGroup('randy_mcgee')") is True)
    check("rate: a guildie can't be", rate(spencer, "Bazza Greenfield", 1) == [False, "guildie"])
    check("rate: nor an out-of-range one", rate(spencer, "Davo Greenfield", 1) == [False, "guildie"])
    check("rate: nor Macca, who left the guild today", spencer.eval_json("{Greenfields.Pugs:CanRate('Macca Greenfield')}") == [False, "guildie"],
          spencer.eval_json("{Greenfields.Pugs:CanRate('Macca Greenfield')}"))
    check("rate: nor yourself", rate(spencer, "Spencer Greenfield", 1) == [False, "self"])
    check("rate: nor a bare first name", rate(spencer, "Wally", 1) == [False, "noname"])
    check("rate: nor someone never met", rate(spencer, "Wally Walkabout", 1) == [False, "notmet"])
    spencer.lua("Greenfields.db.settings.pugMenu = true")
    tok = lambda full: token_of(spencer, full)
    ent = lst(spencer.unit_menu(tok("Randy McGee")))
    texts = [e.get("text") for e in ent]
    check("menu: a pug in my group gets Greenfields, Kudos, Pleb, Pugs page",
          [e.get("kind") for e in ent][:2] == ["divider", "title"] and texts[1:] == ["Greenfields", "Kudos", "Pleb", "Pugs page"], ent)
    check("menu: nothing on a guildie", lst(spencer.unit_menu(tok("Bazza Greenfield"))) == [], tok("Bazza Greenfield"))
    check("menu: nothing on an out-of-range guildie", lst(spencer.unit_menu(tok("Davo Greenfield"))) == [])
    check("menu: nothing off a group frame", lst(spencer.unit_menu("target", which="PARTY")) == [])
    check("menu: hidden name fields make no difference", "Kudos" in [e.get("text") for e in lst(spencer.unit_menu(tok("Randy McGee"), secret=True))])
    ok, why = spencer.click_menu("Kudos")
    sim.advance(1)
    e = entry(spencer, "randy_mcgee") or {}
    check("menu: Kudos rates them, with the role their class guesses", ok and (e.get("mine") or {}).get("v") == 1
          and (e.get("mine") or {}).get("tg") == 4, (ok, why, e.get("mine")))
    check("menu: and a toast says so", any(t.get("title") == "Kudos to Randy McGee" for t in toasts(spencer)), toasts(spencer)[-3:])
    spencer.lua("Greenfields.db.settings.pugMenu = false")
    leave((spencer, bazza))
    a = asks(spencer)
    check("ask: after 13 minutes, one ask; Randy's rated so he's left out", len(a) == 1 and a[0].get("pugs") == ["bazza_smith"], a)
    check("ask: where and how long", a and a[0].get("z") == "Deadmines" and a[0].get("secs", 0) >= 600, a)
    a = asks(bazza)
    check("ask: Bazza's client asks about both", len(a) == 1 and sorted(a[0].get("pugs", [])) == ["bazza_smith", "randy_mcgee"], a)
    check("ask: Shazza wasn't there", asks(shazza) == [])
    sim.advance(1)
    check("card: up by itself after the run", shown(spencer, PR) is True and prompt_rows(spencer) == ["bazza_smith"], prompt_rows(spencer))
    check("card: the title", spencer.eval_json(PR + ".title:GetText()") == "Rate your pugs")
    sub = spencer.eval_json(PR + ".sub:GetText()") or ""
    check("card: where, how long, and whose name goes on it", sub.startswith("Deadmines, ") and "minutes" in sub
          and sub.endswith("Your name goes on it."), sub)
    check("card: the buttons", spencer.eval_json("{%s.good.label:GetText(), %s.done.label:GetText(), %s.later.label:GetText(), "
                                                 "%s.never.label:GetText(), %s.quiet.label:GetText(), %s.close.label:GetText()}" % ((PR,) * 6))
          == ["Kudos all", "Done", "Later", "Skip", "Not today", "Close"])
    check("card: on Bazza's client too, both of them", shown(bazza, PR) is True and sorted(prompt_rows(bazza)) == ["bazza_smith", "randy_mcgee"])
    render(spencer, "pugs-prompt", crop=PR)
    check("tab: the ask's counted on the tab", spencer.eval_json(PAGE + ".tabs.buttons[2].countText:GetText()") == "1",
          spencer.eval_json(PAGE + ".tabs.buttons[2].countText:GetText()"))
    check("sidebar: and on Residents", spencer.eval_json("{%s.nav.buttons.roster.badge:IsShown() and true or false, "
                                                         "%s.nav.buttons.roster.badge.label:GetText()}" % (MAIN_FRAME, MAIN_FRAME)) == [True, "1"],
          spencer.eval_json("%s.nav.buttons.roster.badge.label:GetText()" % MAIN_FRAME))

    # Bazza: a pleb for his namesake with a tag, then Kudos all kudos Randy
    i = prompt_row(bazza, "bazza_smith")
    click(bazza, "%s.rows[%d].pleb" % (PR, i))
    sim.advance(0.2)
    chips = lst(bazza.eval_json("(function() local o = {} for _, c in ipairs(GreenfieldsPugPrompt.rows[%d].chips) do "
                                "o[#o + 1] = { c.tag.key, c.on == true } end return o end)()" % i))
    check("card: a pleb gets the role chips and the bad tags, the guess ticked", ["healer", True] in chips
          and any(k == "afk" for k, _ in chips) and not any(k == "tactics" for k, _ in chips), chips)
    bazza.lua_hw("for _, c in ipairs(GreenfieldsPugPrompt.rows[%d].chips) do if c.tag.key == 'afk' then c:Click() end end" % i)
    click(bazza, PR + ".good")
    sim.advance(1)
    check("Kudos all: the ask's answered", asks(bazza) == [] and shown(bazza, PR) is False)
    mine = bazza.eval_json("{(Greenfields.Pugs:Get('randy_mcgee').mine or {}).v, (Greenfields.Pugs:Get('randy_mcgee').mine or {}).tg, "
                           "(Greenfields.Pugs:Get('bazza_smith').mine or {}).v, (Greenfields.Pugs:Get('bazza_smith').mine or {}).tg}")
    check("Kudos all: the one not picked gets kudos (guessed role), the pick stands with its tag",
          mine and mine[0] == 1 and mine[1] == 4 and mine[2] == -1 and mine[3] == 2 + 4096, mine)
    check("Kudos all: a toast", any(t.get("title") == "Kudos all" for t in toasts(bazza)), toasts(bazza)[-2:])
    # Spencer: Later
    click(spencer, PR + ".later")
    sim.advance(1)
    a = asks(spencer)
    check("Later: the card goes, the ask waits", shown(spencer, PR) is False and len(a) == 1 and a[0].get("later"), a)

    # --- votes land everywhere -------------------------------------------------------------------------
    sim.advance(5)
    e = entry(shazza, "randy_mcgee") or {}
    check("sync: Shazza's book has Randy on two kudos", e.get("kudos") == 2 and e.get("n") == 2 and e.get("half") == 4.5
          and (e.get("tier") or {}).get("key") == "great", {k: e.get(k) for k in ("kudos", "pleb", "n", "half")})
    check("sync: whose kudos, by name", e.get("kudosBy") == ["Bazza", "Spencer"], e.get("kudosBy"))
    check("sync: the role from the votes, not a guess", e.get("role") == "melee" and not e.get("guessed"), (e.get("role"), e.get("guessed")))
    check("sync: identity from the vote", e.get("name") == "Randy McGee" and e.get("class") == "ROGUE" and e.get("level") == 60
          and e.get("guild") == "Southshore Swingers" and e.get("where") == "Deadmines", {k: e.get(k) for k in ("name", "class", "level", "guild", "where")})
    e = entry(shazza, "bazza_smith") or {}
    check("sync: Bazza Smith's a Pleb on just one vote", e.get("pleb") == 1 and (e.get("tier") or {}).get("key") == "pleb"
          and e.get("oneWord") is True and e.get("plebBy") == ["Bazza"], {k: e.get(k) for k in ("pleb", "oneWord", "plebBy")})
    check("sync: top tags leave the role out", e.get("top") == [13] and e.get("role") == "healer", (e.get("top"), e.get("role")))
    check("sync: mine says which character voted", (entry(spencer, "randy_mcgee") or {}).get("mine", {}).get("by") == "Spencer")
    mism, _ = compare_datasets(sim, ["pugs"])
    check("sync: every client holds the same pugs docs", not mism, mism)

    # --- asks: one waiting ask a pug, mutes, skip -------------------------------------------------------
    # VOTE_GAP down to a second for this run, so it's the waiting ask that keeps him out, not the mute
    shrink(spencer, VOTE_GAP=1)
    group(["Spencer", "Bazza", "Bazza Smith"], inst=DM, clients=(spencer, bazza))
    sim.advance(700)
    leave((spencer, bazza))
    shrink(spencer, VOTE_GAP=43200)
    check("ask: someone already waiting in an ask isn't asked about twice", len(asks(spencer)) == 1
          and "asked lately" in (ev(spencer, "Greenfields.Pugs.diag.noAsk") or ""), (asks(spencer), ev(spencer, "Greenfields.Pugs.diag.noAsk")))
    check("ask: a vote mutes them (Bazza voted on his namesake)", asks(bazza) == [], asks(bazza))
    spencer.lua("Greenfields.UI:ShowPage('roster', 'pugs')")
    sim.advance(0.5)
    wt = spencer.eval_json(V + ".waiting.text:GetText()") or ""
    check("tab: the 'Waiting on you' strip", shown(spencer, V + ".waiting") is True and "Deadmines, 1 pug" in wt, wt)
    click(spencer, V + ".waiting.skip")
    sim.advance(0.5)
    check("tab: Skip drops the ask", asks(spencer) == [] and shown(spencer, V + ".waiting") is False)
    spencer.lua("Greenfields.UI:HideMain()")
    group(["Spencer", "Bazza Smith"], inst=DM, clients=(spencer,))
    sim.advance(700)
    leave((spencer,))
    check("ask: asked about once, muted for VOTE_GAP after", asks(spencer) == [], asks(spencer))
    # VOTE_GAP is 12 hours: shrunk to a minute here instead of waiting it out
    shrink(spencer, VOTE_GAP=60)
    sim.advance(61)
    group(["Spencer", "Bazza Smith"], inst=DM, clients=(spencer,))
    sim.advance(700)
    leave((spencer,))
    a = asks(spencer)
    check("ask: after VOTE_GAP they're asked about again", len(a) == 1 and a[0].get("pugs") == ["bazza_smith"], a)
    sim.advance(1)
    click(spencer, PR + ".never")
    sim.advance(1)
    check("Skip: the ask's gone, nobody rated", asks(spencer) == [] and ((entry(spencer, "bazza_smith") or {}).get("mine") is None))

    # --- who gets asked (MIN_SECS down to a minute: the ten-minute rule's had its real-time test above) -----
    for c in sim.clients:
        shrink(c, MIN_SECS=60, VOTE_GAP=60)
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    spencer.lua("Greenfields.cdb.pugs.asks = {}")
    group(["Spencer", "Randy McGee", "Bazza Smith", "Kylie Pike", "Bevan Doyle", "Tracey Dunn"], kind="raid")
    sim.advance(90)
    check("reads: an open-world raid of five pugs, all tracked", len(members(spencer)) == 5, sorted(members(spencer)))
    leave()
    check("ask: none for an open-world group of five pugs", asks(spencer) == []
          and ev(spencer, "Greenfields.Pugs.diag.noAsk") == "open-world group of 5", ev(spencer, "Greenfields.Pugs.diag.noAsk"))
    group(["Spencer", "Kylie Pike", "Bevan Doyle"])
    sim.advance(90)
    leave()
    a = asks(spencer)
    check("ask: an open-world party of two pugs is asked about", len(a) == 1 and sorted(a[0].get("pugs", [])) == ["bevan_doyle", "kylie_pike"], a)
    check("ask: Kylie Pike's a pug though guildie Kylie shares her name", "kylie_pike" in (a[0].get("pugs", []) if a else []))
    sim.advance(1)
    click(spencer, PR + ".later")
    sim.advance(1)
    runs0 = tbl(ev(spencer, "Greenfields.cdb.pugs.met.tracey_dunn")).get("runs") or 0
    group(["Spencer", "Tracey Dunn"], inst=DM, clients=(spencer,))
    sim.advance(90)
    spencer.Game.LeaveInstance("Westfall")
    sim.advance(300)
    check("session: out of the instance under INST_GRACE, the run's still on", ev(spencer, "Greenfields.Pugs.session.inInstance") is True
          and len(asks(spencer)) == 1)
    sim.advance(320)
    a = asks(spencer)
    check("session: out of the instance for INST_GRACE ends the run, still grouped", len(a) == 2 and a[-1].get("pugs") == ["tracey_dunn"], a)
    sim.advance(70)
    check("session: and a new one starts, still grouped", ev(spencer, "Greenfields.Pugs.session.started") is not None
          and (tbl(ev(spencer, "Greenfields.cdb.pugs.met.tracey_dunn")).get("runs") == runs0 + 2), (runs0, ev(spencer, "Greenfields.cdb.pugs.met.tracey_dunn")))
    leave()
    sim.advance(1)
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    for a in asks(spencer):
        spencer.lua("Greenfields.Pugs:Drop(%s)" % L(a["id"]))
    sim.advance(61)
    group(["Spencer", "Tracey Dunn"])
    sim.advance(10)
    spencer.Game.EnterInstance(spencer.rt.execute("return " + L(WSG)))
    sim.advance(90)
    leave((spencer,))
    check("ask: none from a battleground", asks(spencer) == [] and ev(spencer, "Greenfields.Pugs.diag.noAsk") == "battleground",
          ev(spencer, "Greenfields.Pugs.diag.noAsk"))
    spencer.lua("Greenfields.db.settings.pugAsk = false")
    group(["Spencer", "Tracey Dunn"], inst=DM, clients=(spencer,))
    sim.advance(90)
    leave((spencer,))
    check("ask: none with the setting off", asks(spencer) == [] and ev(spencer, "Greenfields.Pugs.diag.noAsk") == "asks are off",
          ev(spencer, "Greenfields.Pugs.diag.noAsk"))
    spencer.lua("Greenfields.db.settings.pugAsk = true")
    slash(spencer, "pugs quiet")
    check("/gf pugs quiet: no asks for a day", (ev(spencer, "Greenfields.Pugs:Quieted()") or 0) > 86000,
          (ev(spencer, "Greenfields.Pugs:Quieted()"), [str(x) for x in spencer.jsonv(spencer.MOCK.printLog)][-2:]))
    group(["Spencer", "Tracey Dunn"], inst=DM, clients=(spencer,))
    sim.advance(90)
    leave((spencer,))
    check("ask: none on a 'Not today'", asks(spencer) == [] and ev(spencer, "Greenfields.Pugs.diag.noAsk") == "not today",
          ev(spencer, "Greenfields.Pugs.diag.noAsk"))
    spencer.lua("Greenfields.Pugs:Quiet(0)")
    check("quiet: Quiet(0) undoes it", ev(spencer, "Greenfields.Pugs:Quieted() == nil") is True)
    # ten waiting at most, and a day old is gone
    spencer.lua("local c = Greenfields.cdb.pugs local t = GetServerTime() c.asks = {} "
                "for i = 1, 10 do c.asks[i] = { id = 'q' .. i, t = t - 1000 + i, z = 'Stockade', secs = 900, pugs = { 'nobody_number' .. i }, people = {} } end "
                "c.asks[1].t = t - 86401")
    check("ask: a day old and it's gone", len(asks(spencer)) == 9 and asks(spencer)[0].get("id") == "q2")
    spencer.lua("local c = Greenfields.cdb.pugs local t = GetServerTime() "
                "table.insert(c.asks, 1, { id = 'q0', t = t - 2000, z = 'Stockade', secs = 900, pugs = { 'nobody_number0' }, people = {} })")
    spencer.lua("local s = Greenfields.Pugs.session s.started = GetServerTime() - 900 s.inInstance = true s.z = 'Stockade' "
                "s.members = { zed_testing = { secs = 900, n = 'Zed Testing' } } Greenfields.Pugs:EndSession('test')")
    a = asks(spencer)
    check("ask: ten waiting at most, the oldest goes", len(a) == 10 and a[-1].get("pugs") == ["zed_testing"] and a[0].get("id") == "q2",
          [x.get("id") for x in a])
    sim.advance(1)
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    spencer.lua("Greenfields.cdb.pugs.asks = {} Greenfields.Pugs:Invalidate()")
    sim.advance(1)

    # --- votes: who can, the family rule, the officers' markers -------------------------------------------
    def seed_met(c, people, secs=900):
        # as if they'd grouped: name, class, level, GUID, how long together (people: pugs, or (name, class, level))
        recs = {}
        for p in people:
            full, w = (p, sim.world[p]) if isinstance(p, str) else (p[0], {"class": p[1], "race": "Human", "level": p[2], "guid": guid_for(p[0])})
            recs[full.lower().replace(" ", "_")] = {"n": full, "c": w["class"], "r": w["race"], "l": w["level"], "g": w["guid"],
                                                    "gu": w.get("guildName"), "z": "Deadmines", "secs": secs, "runs": 1}
        c.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() for id, r in pairs(...) do r.first, r.last, r.seen = t - 3600, t, t m[id] = r end",
              c.rt.execute("return " + L(recs)))

    check("rate: Shazza's never grouped with Randy", rate(shazza, "Randy McGee", -1) == [False, "notmet"], rate(shazza, "Randy McGee", -1))
    seed_met(shazza, ["Randy McGee", "Kylie Pike"])
    r = rate(shazza, "Randy McGee", -1, "fire")
    check("rate: after a run together she can", r == [True], r)
    sim.advance(5)

    def counts(c, x):
        e = entry(c, x) or {}
        return [e.get("n"), e.get("kudos"), e.get("pleb")]

    check("book: three voters, three votes", counts(spencer, "randy_mcgee") == [3, 2, 1], counts(spencer, "randy_mcgee"))
    shazza.lua("Greenfields.Profile:SetMain('Nobodyhome')")
    sim.advance(60)
    check("family: a main nobody on the roster answers to changes nothing", counts(spencer, "randy_mcgee") == [3, 2, 1],
          counts(spencer, "randy_mcgee"))
    shazza.lua("Greenfields.Profile:SetMain('Bazza')")
    sim.advance(60)
    e = entry(spencer, "randy_mcgee") or {}
    check("family: claiming to be Bazza's alt can't outvote Bazza's own vote", counts(spencer, "randy_mcgee") == [2, 2, 0]
          and e.get("kudosBy") == ["Bazza", "Spencer"], (counts(spencer, "randy_mcgee"), e.get("kudosBy")))
    r = bazza.eval_json("{Greenfields.Pugs:Retract('randy_mcgee')}")
    sim.advance(5)
    e = entry(spencer, "randy_mcgee") or {}
    check("family: Bazza takes his back, and the alt's vote speaks for the family", r == [True] and counts(spencer, "randy_mcgee") == [2, 1, 1]
          and e.get("plebBy") == ["Bazza"], (r, counts(spencer, "randy_mcgee"), e.get("plebBy")))
    check("family: Shazza's book shows it's hers", (entry(shazza, "randy_mcgee") or {}).get("mine", {}).get("by") == "Shazza")
    rate(bazza, "Randy McGee", 1, "pumps")
    sim.advance(5)
    check("family: the main's own vote's back on top", counts(spencer, "randy_mcgee") == [2, 2, 0], counts(spencer, "randy_mcgee"))
    shazza.lua("Greenfields.Profile:SetMain(nil)")
    sim.advance(60)
    check("family: claim dropped, three votes again", counts(spencer, "randy_mcgee") == [3, 2, 1], counts(spencer, "randy_mcgee"))
    check("retract: nothing to take back", spencer.eval_json("{Greenfields.Pugs:Retract('kylie_pike')}") == [False, "none"])
    docs = spencer.eval_json("(function() local o = {} for id, d in pairs(Greenfields.Store:All('pugs')) do if id:find('^Spencer:') then "
                             "for pid in pairs(d.v) do local s = 0 for i = 1, #pid do s = s + pid:byte(i) end o[#o + 1] = { id, pid, s % 10 } end end end return o end)()")
    check("buckets: my votes sit in Spencer:spencer_greenfield:<byte sum mod 10>",
          docs and all(d[0] == "Spencer:spencer_greenfield:%d" % d[2] for d in docs), docs)

    # officers' markers
    check("clear: officers only", shazza.eval_json("{Greenfields.Pugs:Clear('randy_mcgee')}") == [False, "notofficer"])
    r = spencer.eval_json("{Greenfields.Pugs:Clear('randy_mcgee')}")
    sim.advance(5)
    check("clear: every vote on Randy so far stops counting, everywhere", r == [True]
          and [counts(c, "randy_mcgee")[0] for c in sim.clients] == [0, 0, 0], [counts(c, "randy_mcgee") for c in sim.clients])
    sim.advance(2)
    r = rate(spencer, "Randy McGee", 1, "pumps")
    sim.advance(5)
    check("clear: a vote after the marker counts", r == [True] and counts(bazza, "randy_mcgee") == [1, 1, 0], counts(bazza, "randy_mcgee"))
    r = rate(shazza, "Kylie Pike", 1, "healer")
    sim.advance(5)
    check("clear voter: Shazza's kudos for Kylie Pike is in", r == [True] and counts(bazza, "kylie_pike") == [1, 1, 0], counts(bazza, "kylie_pike"))
    check("clear voter: officers only", shazza.eval_json("{Greenfields.Pugs:ClearVoter('spencer_greenfield')}") == [False, "notofficer"])
    r = bazza.eval_json("{Greenfields.Pugs:ClearVoter('shazza_greenfield')}")
    sim.advance(5)
    check("clear voter: everything that voter's cast so far stops counting", r == [True]
          and [counts(c, "kylie_pike")[0] or 0 for c in sim.clients] == [0, 0, 0], [counts(c, "kylie_pike") for c in sim.clients])
    cw = spencer.eval_json(
        "(function() local d, t = Greenfields.Store.defs.pugs, GetServerTime() local function w(...) return d.canWrite(...) and true or false end return { "
        "w('Shazza', '!clear:randy_mcgee:Shazza', { t = t }, nil), w('Bazza', '!clear:randy_mcgee:Bazza', { t = t }, nil), "
        "w('Shazza', 'Bazza:bazza_greenfield:3', { v = {} }, nil), w('Bazza', 'Bazza:bazza_greenfield:3', { v = {} }, nil), "
        "w('Spencer', 'Bazza:bazza_greenfield:3', nil, { v = {} }), w('Shazza', 'Bazza:bazza_greenfield:3', nil, { v = {} }), "
        "w('Bazza', 'Bazza:bazza_greenfield:3', nil, nil), w('Shazza', 'Bazza:bazza_greenfield:3', nil, nil), "
        "w('Shazza', '!voter:bazza_greenfield:Shazza', nil, { t = t }), w('Spencer', 'junk', { v = {} }, nil) } end)()")
    check("canWrite: markers go by shape (the book honours an officer's only); a bucket is its owner's; an officer can delete one",
          cw == [True, True, False, True, True, False, True, False, True, False], cw)

    # the validator, with junk
    now = int(spencer.eval_json("GetServerTime()"))

    def vd(id_, doc):
        return spencer.eval_json("Greenfields.Pugs.ValidDoc(%s, %s)" % (L(id_), L(doc)))

    good = {"v": {"randy_mcgee": {"p": "Randy McGee", "v": 1, "t": now, "tg": 17, "l": 60, "c": "ROGUE", "g": "Player-1-0000ABCD",
                                  "gu": "Southshore Swingers", "z": "Deadmines"}}}
    check("validate: a good bucket", vd("Spencer:spencer_greenfield:3", good) is True)

    def one(**kw):
        e = {"p": "Randy McGee", "v": 1, "t": now}
        e.update(kw)
        return {"v": {"randy_mcgee": e}}

    junk = {
        "a pleb with no tags": (one(v=-1), True),
        "four tags": (one(tg=1 + 16 + 32 + 64), False),
        "a bad tag on kudos": (one(tg=512), False),
        "a good tag on a pleb": (one(v=-1, tg=16), False),
        "a role tag on a pleb": (one(v=-1, tg=2), True),
        "a mask past bit 15": (one(tg=32768), False),
        "half a bit": (one(tg=1.5), False),
        "a | in the name": ({"v": {"randy|mcgee": {"p": "Randy|McGee", "v": 1, "t": now}}}, False),
        "a 49-byte name": ({"v": {("a" * 24 + "_" + "b" * 24): {"p": "a" * 24 + " " + "b" * 24, "v": 1, "t": now}}}, False),
        "the key isn't the name's id": ({"v": {"randy_smith": {"p": "Randy McGee", "v": 1, "t": now}}}, False),
        "no surname": ({"v": {"randy": {"p": "Randy", "v": 1, "t": now}}}, False),
        "two spaces": ({"v": {"randy_mc_gee": {"p": "Randy Mc Gee", "v": 1, "t": now}}}, False),
        "v = 0": (one(v=0), False),
        "v = 2": (one(v=2), False),
        "t past tomorrow": (one(t=now + 2 * 86400), False),
        "t = 0": (one(t=0), False),
        "no t": ({"v": {"randy_mcgee": {"p": "Randy McGee", "v": 1}}}, False),
        "level 61": (one(l=61), False),
        "level 0": (one(l=0), False),
        "level 59.5": (one(l=59.5), False),
        "a lower-case class": (one(c="rogue"), False),
        "a 17-letter class": (one(c="A" * 17), False),
        "an unknown key": (one(x=1), False),
        "an unknown top key": ({"v": {}, "x": 1}, False),
        "v isn't a table": ({"v": 3}, False),
        "a guild with a |": (one(gu="a|b"), False),
        "a 33-byte guild": (one(gu="g" * 33), False),
        "a 33-byte place": (one(z="z" * 33), False),
        "a GUID that's not a player's": (one(g="Creature-1-0000"), False),
        "a 41-byte GUID": (one(g="Player-" + "1" * 34), False),
        "an empty bucket": ({"v": {}}, True),
    }
    bad = {k: vd("Spencer:spencer_greenfield:3", d) for k, (d, want) in junk.items() if vd("Spencer:spencer_greenfield:3", d) is not want}
    check("validate: %d junk vectors" % len(junk), not bad, bad)
    over = {"v": {}}
    for i in range(16):
        full = "Pug%c%c Smith" % (65 + i, 97 + i)
        over["v"][full.lower().replace(" ", "_")] = {"p": full, "v": 1, "t": now}
    check("validate: 16 votes in a bucket is one too many", vd("Spencer:spencer_greenfield:3", over) is False)
    check("validate: markers are { t } and nothing else", [vd("!clear:randy_mcgee:Bazza", {"t": now}), vd("!voter:bazza_greenfield:Bazza", {"t": now}),
                                                             vd("!clear:randy_mcgee:Bazza", {"t": now, "x": 1}), vd("!clear:randy_mcgee:Bazza", {"t": "x"}),
                                                             vd("!clear:randy_mcgee:Bazza", {"t": now + 2 * 86400}), vd("!clear:randy_mcgee", {"t": now})]
          == [True, True, False, False, False, False])
    check("validate: the id's shape", [vd("Spencer:3", good), vd("Spencer:spencer_greenfield:x", good), vd("!other:x", {"t": now}),
                                       vd("Spencer:spencer_greenfield:3:4", good)] == [False, False, False, False])

    # one name, two people: only the votes on the face we know count
    sim.advance(61)
    seed_met(spencer, ["Tracey Dunn"])
    shazza.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() m.tracey_dunn = { n = 'Tracey Dunn', c = 'DRUID', l = 60, "
               "g = 'Player-1-0BADFACE', secs = 900, first = t - 600, last = t, seen = t }")
    r1 = rate(spencer, "Tracey Dunn", 1, "healer")
    sim.advance(2)
    r2 = rate(shazza, "Tracey Dunn", -1, "mouthy")
    sim.advance(5)
    e1, e2 = entry(spencer, "tracey_dunn") or {}, entry(bazza, "tracey_dunn") or {}
    check("new face: my GUID's votes count, the other's don't", r1 == [True] and r2 == [True] and counts(spencer, "tracey_dunn") == [1, 1, 0]
          and e1.get("newFace") is True, (counts(spencer, "tracey_dunn"), e1.get("newFace")))
    check("new face: never met them, the newest vote's GUID wins", counts(bazza, "tracey_dunn") == [1, 0, 1] and e2.get("newFace") is True,
          (counts(bazza, "tracey_dunn"), e2.get("newFace")))

    # two of you answer to Spencer (Flazon hit this on the real server, 5 Dec): rating still works, and
    # the vote lands in Spencer Greenfield's own bucket, where the namesake can't reach it
    for c in sim.clients:
        c.Game.AddMember("Spencer", "Smith", 3, True)
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(3)
    check("clash: the roster sees two Spencers", spencer.eval_json("Greenfields.Roster:Clash('Spencer') ~= nil") is True)
    r = spencer.eval_json("{Greenfields.Pugs:CanRate('Randy McGee')}")
    check("clash: a namesake on the roster doesn't stop a vote", r == [True], r)
    r = spencer.eval_json("{Greenfields.Pugs:Rate('Randy McGee', -1, nil, 'test')}")
    sim.advance(5)
    mine = spencer.eval_json("(function() local n = 0 for id, d in pairs(Greenfields.Store:All('pugs')) do "
                             "if id:find('^Spencer:spencer_greenfield:') and d.v and d.v.randy_mcgee and d.v.randy_mcgee.v == -1 then n = n + 1 end end return n end)()")
    seen = bazza.eval_json("(function() local e = Greenfields.Pugs:Get('randy_mcgee') if not e then return false end for _, f in ipairs(e.plebBy or {}) do if f == 'Spencer' then return true end end return false end)()")
    check("clash: the vote goes out, under the full name", r == [True] and mine == 1, (r, mine))
    check("clash: the guild sees it", seen is True, (seen, counts(bazza, "randy_mcgee")))
    spencer.eval_json("{Greenfields.Pugs:Rate('Randy McGee', 1, nil, 'test')}")
    sim.advance(5)
    for c in sim.clients:
        c.Game.RemoveMember("Spencer", "Smith")
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(3)
    check("clash: gone again, rating still fine", spencer.eval_json("{Greenfields.Pugs:CanRate('Randy McGee')}") == [True])

    # moved in: Bevan Doyle joins the guild
    r = rate(spencer, "Bevan Doyle", 1, "tank")
    sim.advance(5)
    check("moved in: Bevan Doyle's in the book first", r == [True] and counts(bazza, "bevan_doyle") == [1, 1, 0], (r, counts(bazza, "bevan_doyle")))
    for c in sim.clients:
        c.Game.AddMember("Bevan", "Doyle", 3, False)
        c.fire("GUILD_ROSTER_UPDATE", False)
    sim.advance(8)
    check("moved in: off every client's book", [entry(c, "bevan_doyle") for c in sim.clients] == [None, None, None])
    check("moved in: can't be rated now", spencer.eval_json("{Greenfields.Pugs:CanRate('Bevan Doyle')}") == [False, "guildie"])
    held = spencer.eval_json("(function() for id, d in pairs(Greenfields.Store:All('pugs')) do if id:find('^Spencer:') and d.v.bevan_doyle "
                             "then return true end end return false end)()")
    check("moved in: my vote's still in my bucket till I log in again", held is True)
    # log Spencer out and back in: the new runtime meets the same world (pugs and Bevan's roster row)
    _login = sim.login

    def login_again(c):
        for full, rec in sim.pugs.items():
            r2 = {k: v for k, v in rec.items() if k not in ("online", "full")}
            c.Game.AddPlayer(c.rt.execute("return " + L(r2)))
        c.Game.AddMember("Bevan", "Doyle", 3, False)
        c.Game.RemoveMember("Macca", None)
        _login(c)

    sim.login = login_again
    try:
        reload_client(sim, res, spencer, report=False)
    finally:
        sim.login = _login
    spencer = sim.by_name["Spencer"]
    spencer.set_scenario("pugs")
    listen(spencer)
    # a fresh login holds Rate and Retract for SETTLE (2 minutes, so a stale bucket can't go over the
    # guild's newer one): the settling has its own checks further down, so it's off for the rest of this run
    shrink(spencer, SETTLE=0)
    sim.advance(10)
    held = spencer.eval_json("(function() for id, d in pairs(Greenfields.Store:All('pugs')) do if id:find('^Spencer:') and d.v.bevan_doyle "
                             "then return true end end return false end)()")
    check("moved in: at login my vote on him comes back off", held is False, held)
    sim.advance(5)
    held = bazza.eval_json("(function() for id, d in pairs(Greenfields.Store:All('pugs')) do if id:find('^Spencer:') and d.v.bevan_doyle "
                           "then return true end end return false end)()")
    check("moved in: and that's synced", held is False)
    check("reload: votes and met records survive", counts(spencer, "randy_mcgee") == [1, 1, 0]
          and spencer.eval_json("Greenfields.cdb.pugs.met.randy_mcgee ~= nil") is True)

    # the bucket cap and the pleb cap (BUCKETS down to 1 and BUCKET_MAX to 3, so five votes overflow)
    fakes = ["Pug%s Smith" % ch for ch in "abcde"]
    seed_met(spencer, [(f, "ROGUE", 60) for f in fakes])
    shrink(spencer, BUCKETS=1, BUCKET_MAX=3)
    for f in fakes:
        rate(spencer, f, 1)
        sim.advance(1.1)
    b0 = lst(spencer.eval_json("(function() local o = {} local d = Greenfields.Store:Get('pugs', 'Spencer:spencer_greenfield:0') "
                               "for k in pairs(d and d.v or {}) do o[#o + 1] = k end table.sort(o) return o end)()"))
    check("bucket cap: one too many and the bucket's oldest vote goes", len(b0) <= 3
          and [x for x in b0 if x.startswith("pug")] == ["pugc_smith", "pugd_smith", "puge_smith"], b0)
    shrink(spencer, BUCKETS=10, BUCKET_MAX=15, PLEB_DAY=2)
    # Randy's vote sat in bucket 0 too, and went first: put it back
    rate(spencer, "Randy McGee", 1, "pumps")
    spencer.lua("Greenfields.db.pugs.pleb = { day = '', n = 0 }")
    r = [rate(spencer, f, -1) for f in fakes[2:5]]
    check("pleb cap: the day's third new pleb is refused", r == [[True], [True], [False, "plebcap"]], r)
    check("pleb cap: plebbing the same one again isn't new", rate(spencer, fakes[2], -1, "fire") == [True])
    shrink(spencer, PLEB_DAY=15)
    check("rate: a bad tag on kudos is refused", rate(spencer, fakes[4], 1, "ninja") == [False, "invalid"])
    check("rate: 0 isn't a vote", rate(spencer, fakes[4], 0) == [False, "invalid"])
    check("rate: four tags is one too many", rate(spencer, fakes[4], 1, "tank", "pumps", "value", "snacks") == [False, "invalid"])

    # the index stays small: it's bounded by voters (BUCKETS docs each), not by votes. The worst case has
    # random letters at every id's longest, so deflate gets nothing for free.
    def letters(seed, n):
        x, out = seed * 7919 + 17, []
        for _ in range(n):
            x = (x * 16807) % 2147483647
            out.append(chr(97 + x % 26))
        return "".join(out)

    worst = {}
    for v in range(40):
        key, vf = "K" + letters(v + 1, 11), letters(v + 101, 23) + "_" + letters(v + 201, 24)
        for b in range(10):
            worst["%s:%s:%d" % (key, vf, b)] = 1796800000 + v * 10 + b
        # markers carry their author's key: a twelve-letter name, the longest a character gets
        worst["!voter:" + vf + ":O" + letters(v + 251, 11)] = 1796800000 + v
    for c in range(100):
        worst["!clear:" + letters(c + 301, 23) + "_" + letters(c + 401, 24) + ":O" + letters(c + 451, 11)] = 1796800000 + c
    raw = spencer.eval_json("Greenfields.Serialize.Encode({ 'SX', { c = 'pg', x = %s }, Greenfields.PROTOCOL })" % L(worst))

    def wire_chunks(raw):
        # Comm deflates, base64s and sends 250 bytes a message (the mock's compression is a stand-in)
        z = base64.b64encode(zlib.compress(raw.encode("latin-1"), 6)[2:-4])
        return -(-(len(z) + 1) // 250), len(raw), len(z) + 1

    ch, rawlen, wlen = wire_chunks(raw)
    check("index: the worst case (40 voters, every bucket, 140 markers, longest ids) fits 60 messages",
          len(worst) == 540 and ch <= 60, {"entries": len(worst), "raw": rawlen, "wire": wlen, "messages": ch})
    live = spencer.eval_json("(function() local x = {} for id in pairs(Greenfields.Store:All('pugs')) do x[id] = (Greenfields.Store:Rec('pugs', id) or {}).r or 0 end "
                             "return Greenfields.Serialize.Encode({ 'SX', { c = 'pg', x = x }, Greenfields.PROTOCOL }) end)()")
    check("index: this guild's, now", wire_chunks(live)[0] <= 4, wire_chunks(live))
    fat = {"v": {}}
    for i in range(15):
        full = (letters(i + 501, 1).upper() + letters(i + 601, 22) + " " + letters(i + 701, 1).upper() + letters(i + 801, 23))
        fat["v"][full.lower().replace(" ", "_")] = {"p": full, "v": 1, "t": now - i, "tg": 1 + 16 + 32, "c": "WARRIOR", "l": 60,
                                                    "g": "Player-1234-%s" % letters(i + 901, 28).upper(),
                                                    "gu": letters(i + 1001, 32), "z": letters(i + 1101, 32)}
    check("index: a full bucket with every field at its longest still passes", vd("Spencer:spencer_greenfield:9", fat) is True)
    raw = spencer.eval_json("Greenfields.Serialize.Encode({ 'SU', { c = 'pg', l = { { 'Spencer:spencer_greenfield:9', 1796800000, 'Spencer', "
                            "1796800000, %s } } }, Greenfields.PROTOCOL })" % L(fat))
    check("index: and goes in one update of 16 messages or fewer", wire_chunks(raw)[0] <= 16, wire_chunks(raw))

    # --- a book for the Pug finder --------------------------------------------------------------------------
    for x in ("puga_smith", "pugb_smith", "pugc_smith", "pugd_smith", "puge_smith", "tracey_dunn"):
        spencer.lua("Greenfields.Pugs:Retract(%s) Greenfields.cdb.pugs.met[%s] = nil" % (L(x), L(x)))
    spencer.lua("Greenfields.cdb.pugs.met.tracey_dunn = nil")
    shazza.lua("Greenfields.Pugs:Retract('tracey_dunn')")
    BOOK = [("Mick", "Dundee", "WARRIOR", "Dwarf", 60, "Brick Dunny"), ("Davo", "Larrikin", "PALADIN", "Human", 60, None),
            ("Tazza", "Nguyen", "MAGE", "Gnome", 60, "Mandurah Mages"), ("Shaz", "Dunn", "DRUID", "NightElf", 60, None),
            ("Narelle", "Fox", "HUNTER", "Dwarf", 60, None), ("Narelle", "Kerr", "ROGUE", "Human", 60, None),
            ("Kev", "Bloggs", "SHAMAN", "Dwarf", 60, None), ("Trev", "Swift", "ROGUE", "Human", 60, None),
            ("Wayne", "Kerr", "HUNTER", "NightElf", 60, "Light Fingers Inc"), ("Jodie", "Fenn", "WARLOCK", "Human", 60, None),
            ("Gary", "Gumtree", "PRIEST", "Human", 52, None)]
    for first, sur, cls, race, lvl, guild in BOOK:
        sim.add_pug(first, sur, cls, race, lvl, guild=guild)
    fulls = [f + " " + s for f, s, *_ in BOOK]
    for c in sim.clients:
        seed_met(c, fulls)
    # who Spencer's seen about lately (the Pug finder goes by this first)
    spencer.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() local ago = { mick_dundee = 300, kev_bloggs = 900, "
                "narelle_fox = 1500, davo_larrikin = 7200, tazza_nguyen = 9000, shaz_dunn = 20000, narelle_kerr = 30000, "
                "trev_swift = 40000, randy_mcgee = 50000, wayne_kerr = 600, jodie_fenn = 700, gary_gumtree = 800 } "
                "for id, a in pairs(ago) do m[id].seen = t - a m[id].last = t - a end")
    VOTES = {"Spencer": [("Mick Dundee", 1, ["tank", "tactics"]), ("Davo Larrikin", 1, ["healer"]), ("Shaz Dunn", 1, ["healer"]),
                         ("Narelle Fox", 1, ["ranged"]), ("Trev Swift", 1, []), ("Wayne Kerr", -1, ["ninja"]), ("Gary Gumtree", 1, ["healer"])],
             "Bazza": [("Mick Dundee", 1, ["tank", "snacks"]), ("Davo Larrikin", 1, []), ("Shaz Dunn", 1, []), ("Narelle Fox", 1, []),
                       ("Narelle Kerr", 1, ["melee"]), ("Kev Bloggs", 1, ["healer"]), ("Trev Swift", 1, []), ("Wayne Kerr", -1, ["afk"])],
             "Shazza": [("Mick Dundee", 1, ["tactics"]), ("Tazza Nguyen", 1, ["ranged", "pumps"]), ("Shaz Dunn", -1, ["mouthy"]),
                        ("Trev Swift", -1, ["ninja"]), ("Jodie Fenn", -1, ["mouthy"])]}
    refusedv = []
    for c in sim.clients:
        for full, v, tg in VOTES[c.name]:
            r = rate(c, full, v, *tg)
            if r != [True]:
                refusedv.append((c.name, full, r))
    sim.advance(10)
    check("book: everyone's votes went in", not refusedv, refusedv)
    e = entry(shazza, "mick_dundee") or {}
    check("book: Mick's three kudos make him Great, and he tanks", counts(shazza, "mick_dundee") == [3, 3, 0] and e.get("half") == 4.5
          and e.get("role") == "tank" and e.get("top") == [5, 8], {k: e.get(k) for k in ("n", "half", "role", "top")})
    e = entry(spencer, "trev_swift") or {}
    check("book: Trev's flagged as a ninja looter", e.get("half") == 3.5 and e.get("ninja") is True and e.get("warn") == "Ninja looter",
          {k: e.get(k) for k in ("half", "ninja", "warn")})
    e = entry(spencer, "kev_bloggs") or {}
    check("book: just one vote", e.get("oneWord") is True and e.get("half") == 4.0, {k: e.get(k) for k in ("oneWord", "half")})
    e = entry(spencer, "randy_mcgee") or {}
    check("book: no role votes, a guess from the class", e.get("role") is None and e.get("roleGuess") == "melee" and e.get("guessed") is True,
          {k: e.get(k) for k in ("role", "roleGuess", "guessed")})
    e = entry(spencer, "kylie_pike") or {}
    check("book: met, never rated", e.get("metOnly") is True and e.get("n") == 0 and e.get("half") is None, {k: e.get(k) for k in ("metOnly", "n")})
    order = [x.get("id") for x in lst(spencer.eval_json("(function() local o = {} for _, e in ipairs(Greenfields.Pugs:Book().list) do "
                                                         "o[#o + 1] = { id = e.id } end return o end)()"))]
    check("book: best first, ties by more votes, then newest, then name; unrated last",
          order[:3] == ["mick_dundee", "davo_larrikin", "narelle_fox"] and order.index("shaz_dunn") < order.index("trev_swift")
          and order.index("jodie_fenn") < order.index("wayne_kerr") and order[-1] == "kylie_pike", order)

    # --- Pug finder: who's on the list ----------------------------------------------------------------
    def cands(c, opts=None):
        return [x.get("id") for x in lst(c.eval_json("(function() local o = {} for _, e in ipairs(Greenfields.Pugs:RingCandidates(%s)) do "
                                                      "o[#o + 1] = { id = e.id } end return o end)()" % L(opts or {})))]

    c0 = cands(spencer)
    check("candidates: 3 stars or better, more kudos than pleb, 60s, seen lately first",
          c0 == ["mick_dundee", "kev_bloggs", "narelle_fox", "davo_larrikin", "tazza_nguyen", "shaz_dunn", "narelle_kerr", "trev_swift", "randy_mcgee"], c0)
    check("candidates: 4.5 stars and up", cands(spencer, {"min": 4.5}) == ["mick_dundee", "narelle_fox", "davo_larrikin"], cands(spencer, {"min": 4.5}))
    check("candidates: not just 60s brings in Gary", "gary_gumtree" in cands(spencer, {"lvl60": False}))
    check("candidates: healers (voted, or by class)", cands(spencer, {"role": "healer"}) == ["kev_bloggs", "davo_larrikin", "shaz_dunn"],
          cands(spencer, {"role": "healer"}))
    check("candidates: the search goes on guild too", cands(spencer, {"search": "Mandurah"}) == ["tazza_nguyen"], cands(spencer, {"search": "Mandurah"}))
    group(["Spencer", "Mick Dundee"])
    sim.advance(3)
    check("candidates: not anyone in my group", "mick_dundee" not in cands(spencer), cands(spencer))
    leave()
    spencer.lua("local m, t = Greenfields.cdb.pugs.met.mick_dundee, GetServerTime() m.seen = t - 300 m.last = t - 300")
    check("candidates: the Plebs and SuperPlebs never", not set(cands(spencer, {"min": 1})) & {"wayne_kerr", "jodie_fenn", "bazza_smith"})
    msg = spencer.eval_json("Greenfields.Pugs:RingMessage({})")
    check("message: no raid up, the plain one", msg == "Hi {first}, Greenfields are filling a group. Interested? Reply yes and I'll send an invite.", msg)
    check("whisper: Shazza's not a manager", shazza.eval_json("{Greenfields.Pugs:CanRing()}") == [False, "notmanager"])
    n0 = len(whispers(shazza))
    check("whisper: and her Ring sends nothing", shazza.eval_json("(function() local s, why = Greenfields.Pugs:Ring({'mick_dundee'}) return { s, why } end)()")
          == [0, "notmanager"] and len(whispers(shazza)) == n0)

    # --- the tab, with a book in it --------------------------------------------------------------------
    spencer.lua("Greenfields.UI:OpenMain('roster', 'pugs')")
    sim.advance(1)

    def listed(c):
        return [x.get("id") for x in lst(c.eval_json("(function() local o = {} for _, e in ipairs(%s.list.items) do o[#o + 1] = { id = e.id } end "
                                                      "return o end)()" % V))]

    allv = listed(spencer)
    check("tab: everyone in the book is listed", len(allv) == len(order) and set(allv) == set(order), (len(allv), len(order)))
    check("tab: the Pug finder's live now", spencer.eval_json(V + ".ringBtn:IsEnabled() and true or false") is True)
    row = spencer.eval_json("(function() local r = %s.list.rows[1] return { r.name:GetText(), r.sub:GetText(), r.score:GetText(), r.tier:GetText(), "
                            "r.counts:GetText(), r.seen:GetText(), r.tags[1]:IsShown() and r.tags[1].label:GetText() or '' } end)()" % V)
    check("tab: a row says who, what, how many stars, the votes, the tags and when", row and "Mick Dundee" in row[0] and "60 Warrior" in row[1]
          and "Brick Dunny" in row[1] and row[2] == "4.5" and row[3] == "Great" and row[4] == "3 kudos"
          and row[5] == "Seen 5 min ago" and row[6] == "Knows the fights x2", row)
    sub = spencer.eval_json(PAGE + ".header.sub:GetText()") or ""
    check("tab: the header says how many", "in the book" in sub and "rated" in sub, sub)
    check("layout ok: the tab", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-tab")
    # hover a row: the voters, tags, my vote, when we met
    spencer.Game.CursorTo(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.list.rows[1])
    spencer.MOCK.UserEnter(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.list.rows[1])
    tl = " / ".join(tip_lines(spencer))
    check("tab: the row's tooltip names the voters, the tags, my vote and when we met",
          "4.5 stars" in tl and "Bazza, Shazza, Spencer" in tl.replace(" and ", ", ") and "Tank" in tl and "x2" in tl
          and "Your vote" in tl and "Last grouped" in tl, tl)
    render(spencer, "pugs-tab-tooltip", crop="(screen)")
    spencer.MOCK.UserLeave(spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.list.rows[1])
    spencer.lua("GameTooltip:Hide()")
    # the filters
    spencer.lua(V + ".stars:Select('3')")
    sim.advance(0.3)
    f3 = listed(spencer)
    check("filter: 3+ stars", set(f3) == set(c0) | {"gary_gumtree"}, f3)
    summ = spencer.eval_json(V + ".summary:GetText()") or ""
    check("filter: the summary says what's on", summ.startswith("10 of %d pugs: 3+ stars." % len(allv)), summ)
    check("filter: Clear's up", shown(spencer, V + ".clear") is True)
    spencer.lua(V + ".role:Select('healer')")
    sim.advance(0.3)
    check("filter: 3+ healers", set(listed(spencer)) == {"kev_bloggs", "davo_larrikin", "shaz_dunn", "gary_gumtree"}, listed(spencer))
    check("filter: says healers", "healers" in (spencer.eval_json(V + ".summary:GetText()") or ""))
    click(spencer, V + ".lvl")
    sim.advance(0.3)
    check("filter: 60s only", set(listed(spencer)) == {"kev_bloggs", "davo_larrikin", "shaz_dunn"}, listed(spencer))
    render(spencer, "pugs-tab-filtered")
    click(spencer, V + ".clear")
    sim.advance(0.3)
    check("filter: Clear brings everyone back", len(listed(spencer)) == len(allv) and shown(spencer, V + ".clear") is False)
    spencer.lua(V + ".stars:Select('4')")
    sim.advance(0.3)
    check("filter: 4+ stars", set(listed(spencer)) == {"mick_dundee", "davo_larrikin", "narelle_fox", "tazza_nguyen", "narelle_kerr", "kev_bloggs",
                                                        "randy_mcgee", "gary_gumtree"}, listed(spencer))
    spencer.lua(V + ".stars:Select('unrated')")
    sim.advance(0.3)
    check("filter: unrated", set(listed(spencer)) == {"kylie_pike"}, listed(spencer))
    spencer.lua(V + ".stars:Select('plebs')")
    sim.advance(0.3)
    check("filter: the plebs", set(listed(spencer)) == {"wayne_kerr", "jodie_fenn", "bazza_smith"}, listed(spencer))
    click(spencer, V + ".clear")
    type_text(sim, spencer, spencer.G.Greenfields.UI.pages.roster.frame.views.pugs.search, "Mandurah")
    sim.advance(0.5)
    check("filter: search finds a guild", listed(spencer) == ["tazza_nguyen"], listed(spencer))
    click(spencer, V + ".clear")
    spencer.lua(V + ".search:ClearFocus()")
    sim.advance(0.3)
    chips = lst(spencer.eval_json("(function() local o = {} for k, b in pairs(%s.chips) do if b:IsShown() then o[#o + 1] = k end end "
                                  "table.sort(o) return o end)()" % V))
    check("chips: one a class", chips == sorted({"WARRIOR", "PALADIN", "MAGE", "DRUID", "HUNTER", "ROGUE", "SHAMAN", "WARLOCK", "PRIEST"}), chips)
    click(spencer, V + ".chips.ROGUE")
    sim.advance(0.3)
    check("chips: a click shows one class", set(listed(spencer)) == {"randy_mcgee", "narelle_kerr", "trev_swift"}, listed(spencer))
    click(spencer, V + ".chips.ROGUE")
    sim.advance(0.3)
    check("chips: again and everyone's back", len(listed(spencer)) == len(allv))
    spencer.lua("Greenfields.db.settings.pugsUI.sort = 'name' %s:Render(true)" % V)
    sim.advance(0.3)
    byname = listed(spencer)
    names_sorted = sorted(byname, key=lambda i: (spencer.eval_json("Greenfields.Pugs:Get(%s).name" % L(i)) or i).lower())
    check("sort: by name", byname == names_sorted, byname)
    spencer.lua("Greenfields.db.settings.pugsUI.sort = 'seen' %s:Render(true)" % V)
    sim.advance(0.3)
    check("sort: seen lately", listed(spencer)[:2] == ["mick_dundee", "wayne_kerr"], listed(spencer)[:4])
    spencer.lua("Greenfields.db.settings.pugsUI.sort = 'stars' %s:Render(true)" % V)
    sim.advance(0.3)
    # the open tab keeps itself up to date: a vote from Bazza turns up without anyone refreshing
    rate(bazza, "Gary Gumtree", 1)
    sim.advance(2)
    gary = spencer.eval_json("(function() for _, r in ipairs(%s.list.rows) do if r:IsShown() and r.entry and r.entry.id == 'gary_gumtree' "
                             "then return r.counts:GetText() end end end)()" % V)
    check("tab: a vote from another client shows up by itself", gary == "2 kudos", gary)
    # the window at its smallest and biggest
    mf = main_frame(spencer)
    for w, h in ((900, 580), (1400, 900)):
        mf.SetSize(mf, w, h)
        spencer.MOCK.Flush()
        sim.advance(0.5)
        check("layout ok: the tab at %dx%d" % (w, h), not layout_issues(spencer), layout_issues(spencer))
        if w == 900:
            render(spencer, "pugs-tab-900")
    mf.SetSize(mf, 1040, 680)
    spencer.MOCK.Flush()
    sim.advance(0.5)

    # the list's menu: Kudos and tags from the tab
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('tazza_nguyen'))")
    sim.advance(0.1)

    def menu_rows(c):
        return [str(x) for x in lst(c.eval_json("(function() local o = {} for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() then "
                                                "o[#o + 1] = r.text:GetText() or '' end end return o end)()"))]

    def menu_click(c, text):
        return c.lua_hw("for _, r in ipairs(GreenfieldsMenu.rows) do if r:IsShown() and r.text:GetText() == %s then r:Click() return true end end "
                        "return false" % L(text))

    mr = menu_rows(spencer)
    check("menu: Kudos, Pleb, Tags, Whisper, Invite, Mark as yes, and the officers' items",
          all(any(x in t for t in mr) for x in ("Kudos", "Pleb", "Tags...", "Whisper", "Invite", "Mark as yes", "Don't whisper", "Clear their ratings", "Voters...")), mr)
    render(spencer, "pugs-tab-menu", crop="(screen)")
    menu_click(spencer, "Kudos")
    sim.advance(1)
    e = entry(spencer, "tazza_nguyen") or {}
    check("menu: Kudos lands, with the role they're known for", (e.get("mine") or {}).get("v") == 1 and (e.get("mine") or {}).get("tg") == 8
          and e.get("n") == 2, e.get("mine"))
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('tazza_nguyen'))")
    menu_click(spencer, "Tags...")
    sim.advance(0.1)
    mr = menu_rows(spencer)
    check("menu: the tags that go with kudos", any("Pumps" in t for t in mr) and not any("Toxic" in t for t in mr), mr)
    menu_click(spencer, "Pumps")
    sim.advance(1)
    tg = ((entry(spencer, "tazza_nguyen") or {}).get("mine") or {}).get("tg") or 0
    check("menu: a tag goes on", tg == 8 + 32, tg)
    spencer.lua("Greenfields.UI:CloseMenu()")
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('tazza_nguyen'))")
    menu_click(spencer, "Take my vote back")
    sim.advance(1)
    check("menu: Take my vote back", (entry(spencer, "tazza_nguyen") or {}).get("mine") is None and counts(spencer, "tazza_nguyen")[0] == 1)
    spencer.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('jodie_fenn'))")
    menu_click(spencer, "Clear their ratings")
    sim.advance(0.3)
    check("menu: Clear asks first", shown(spencer, "GreenfieldsModal") is True)
    click(spencer, "GreenfieldsModal.dialog.buttons[2]")
    sim.advance(5)
    check("menu: and Jodie Fenn starts again unrated, everywhere", [counts(c, "jodie_fenn")[0] for c in sim.clients] == [0, 0, 0],
          [counts(c, "jodie_fenn") for c in sim.clients])
    shazza.lua("Greenfields.PugsUI.Menu(Greenfields.Pugs:Get('mick_dundee'))")
    mr = menu_rows(shazza)
    check("menu: a member gets no officers' items", not any(x in t for t in mr for x in ("Don't whisper", "Clear their ratings")), mr)
    shazza.lua("Greenfields.UI:CloseMenu()")

    # --- the Pug finder: Send from the click, five at a time, to full names -------------------------------
    sim.chat_routed.clear()
    click(spencer, V + ".ringBtn")
    sim.advance(0.5)
    check("panel: the Pug finder button opens it", shown(spencer, RP) is True)
    items = lst(spencer.eval_json("(function() local o = {} for _, e in ipairs(GreenfieldsRingPanel.items) do "
                                  "o[#o + 1] = { e.id, GreenfieldsRingPanel.ticked[e.id] == true } end return o end)()"))
    check("panel: the list, frozen in order, everyone ticked but the ninja looter", [i[0] for i in items] == c0
          and [i[0] for i in items if not i[1]] == ["trev_swift"], items)
    check("panel: the bits", spencer.eval_json("{%s.title:GetText(), %s.threshold.buttons[1].label:GetText(), %s.threshold.buttons[2].label:GetText(), "
                                               "%s.threshold.buttons[3].label:GetText(), %s.lvl:GetChecked()}" % ((RP,) * 5))
          == ["Pug finder", "3 stars and up", "3.5 stars and up", "4.5 stars and up", True])
    check("panel: the message is filled in", spencer.eval_json(RP + ".msg:GetText()") == msg)
    check("panel: Send says how many and how many after", spencer.eval_json(RP + ".send.label:GetText()") == "Send to 5 (3 left)",
          spencer.eval_json(RP + ".send.label:GetText()"))
    st = spencer.eval_json("(function() for i, r in ipairs(GreenfieldsRingPanel.rows) do if r.item and r.item.id == 'trev_swift' then "
                           "return { r.status:GetText(), r.warn:IsShown() } end end end)()")
    check("panel: the ninja looter says why he's unticked", st and "Ninja looter" in (st[0] or "") and st[1] is True, st)
    check("layout ok: the panel", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-ring", crop=RP)
    n0 = len(whispers(spencer))
    spencer.lua("Greenfields.PugsUI:OpenRing() GreenfieldsRingPanel:Refresh()")
    sim.advance(11)
    check("panel: opening it, its refreshes and its timers send nothing", len(whispers(spencer)) == n0)
    spencer.MOCK.UserType(spencer.G[RP].msg, "Hi {first}, raid tonight? Reply yes|", True)
    click(spencer, RP + ".send")
    sim.advance(1)
    w = whispers(spencer)[n0:]
    check("whisper: one click sends five", len(w) == 5, len(w))
    check("whisper: every one from the click", w and all(x.get("hw") for x in w), [x.get("hw") for x in w])
    check("whisper: to full names", w and all(re.match(r"^[A-Z][a-z]+ [A-Z][A-Za-z]+$", x.get("target") or "") for x in w), [x.get("target") for x in w])
    check("whisper: {first} filled in, no |", w and w[0].get("text") == "Hi Mick, raid tonight? Reply yes" and all("|" not in x["text"] for x in w),
          [x.get("text") for x in w][:2])
    check("whisper: the first five on the list", [x.get("target") for x in w] == ["Mick Dundee", "Kev Bloggs", "Narelle Fox", "Davo Larrikin", "Tazza Nguyen"],
          [x.get("target") for x in w])
    sim.advance(1)
    stat = [spencer.eval_json("Greenfields.Pugs:RingStatus(%s)" % L(i)) for i in c0[:5]]
    check("whisper: they were all delivered", stat == ["got"] * 5, stat)
    check("panel: and says so", (spencer.eval_json(RP + ".note:GetText()") or "").startswith("5 sent. 5 delivered"),
          spencer.eval_json(RP + ".note:GetText()"))
    check("panel: Send's on to the rest", spencer.eval_json(RP + ".send.label:GetText()") == "Send to 3", spencer.eval_json(RP + ".send.label:GetText()"))
    st = bazza.eval_json("GreenfieldsDB.pugs.rang.mick_dundee")
    check("stamps: the guild hears who's been whispered, and by who", tbl(st).get("by") == "Spencer", st)
    check("stamps: so nobody whispers them twice", not set(cands(bazza)) & set(c0[:5]), cands(bazza))
    check("whisper: whispered lately, not a candidate", not set(cands(spencer)) & set(c0[:5]), cands(spencer))
    click(spencer, RP + ".send")
    sim.advance(2)
    w = whispers(spencer)[n0:]
    check("whisper: the next click sends the rest", len(w) == 8 and [x.get("target") for x in w][5:] == ["Shaz Dunn", "Narelle Kerr", "Randy McGee"],
          [x.get("target") for x in w])
    check("whisper: the batch stays at five when every whisper's answered", spencer.eval_json("Greenfields.Pugs.T.RING_BATCH") == 5)
    render(spencer, "pugs-ring-sent", crop=RP)
    bazza.lua("Greenfields.PugsUI:OpenRing()")
    sim.advance(0.5)
    st = bazza.eval_json("(function() for i, r in ipairs(GreenfieldsRingPanel.rows) do if r.item and r.item.id == 'mick_dundee' then "
                         "return r.status:GetText() end end end)()")
    check("panel: Bazza sees who Spencer whispered", st and "Sent by" in st and "Spencer" in st, st)
    bazza.lua("GreenfieldsRingPanel:Hide()")
    # six hours is a long wait: RING_GAP down to a minute on Bazza's client
    shrink(bazza, RING_GAP=60)
    sim.advance(61)
    check("stamps: after RING_GAP they can be whispered again", set(c0[:5]) <= set(cands(bazza)), cands(bazza))
    shrink(bazza, RING_GAP=21600)

    # --- replies -------------------------------------------------------------------------------------------
    def replied(c, i):
        return tbl(c.eval_json("GreenfieldsDB.pugs.replied[%s]" % L(i)))

    sim.pug_whisper(spencer, "Randy McGee", "yeah mate inv", sender="Randy")
    sim.advance(1)
    check("reply: matched on the GUID, whatever the name", replied(spencer, "randy_mcgee").get("yes") is True
          and spencer.eval_json("Greenfields.Pugs:RingStatus('randy_mcgee')") == "keen", replied(spencer, "randy_mcgee"))
    t = [x for x in toasts(spencer) if x.get("title") == "Randy McGee said yes"]
    check("reply: a toast with what they said", t and "yeah mate inv" in (t[-1].get("text") or ""), toasts(spencer)[-2:])
    sim.pug_whisper(spencer, "Narelle Fox", "yep", sender="Narelle", guid=None)
    sim.advance(1)
    check("reply: two Narelles whispered, a bare Narelle is nobody's", not replied(spencer, "narelle_fox") and not replied(spencer, "narelle_kerr"))
    sim.pug_whisper(spencer, "Kev Bloggs", "yep", sender="Kev-Arugal", guid=None)
    sim.advance(1)
    check("reply: one Kev whispered and no guildie Kev: matched on the first name", replied(spencer, "kev_bloggs").get("yes") is True
          and spencer.eval_json("Greenfields.Pugs.diag.sender") == "First-Realm")
    sim.pug_whisper(spencer, "Davo Larrikin", "yep", sender="Davo", guid=None)
    sim.advance(1)
    check("reply: a bare Davo could be guildie Davo: ignored", not replied(spencer, "davo_larrikin"))
    sim.pug_whisper(spencer, "Mick Dundee", "nah", sender="Mick Dundee-Arugal", guid=None)
    sim.advance(2)
    check("reply: matched on the full name, realm and all", replied(spencer, "mick_dundee").get("text") == "nah"
          and not replied(spencer, "mick_dundee").get("yes"))
    check("reply: a plain no is a week off, not Don't whisper", spencer.eval_json("GreenfieldsDB.pugs.saidNo.mick_dundee ~= nil and GreenfieldsDB.pugs.noRing.mick_dundee == nil") is True
          and spencer.eval_json("Greenfields.Pugs:RingStatus('mick_dundee')") == "replied")
    check("reply: and the guild hears it", bazza.eval_json("GreenfieldsDB.pugs.saidNo.mick_dundee ~= nil") is True
          and "mick_dundee" not in cands(bazza, {"includeRung": True}))
    sim.pug_whisper(spencer, "Tazza Nguyen", "who is this")
    sim.advance(1)
    check("reply: neither yes nor no is just a reply", replied(spencer, "tazza_nguyen").get("text") == "who is this"
          and spencer.eval_json("Greenfields.Pugs:RingStatus('tazza_nguyen')") == "replied" and not replied(spencer, "tazza_nguyen").get("yes"))
    sec0 = ev(spencer, "Greenfields.Pugs.diag.replySecret")
    spencer.Game.SetSecret("chat", True)
    sim.pug_whisper(spencer, "Shaz Dunn", "yes")
    sim.advance(1)
    spencer.Game.SetSecret("chat", False)
    check("reply: hidden text is left alone", not replied(spencer, "shaz_dunn") and ev(spencer, "Greenfields.Pugs.diag.replySecret") > sec0,
          (replied(spencer, "shaz_dunn"), sec0, ev(spencer, "Greenfields.Pugs.diag.replySecret")))
    yes = ["y", "ye", "yes", "yep", "yeah", "yeh", "keen", "sure", "ok", "okay", "inv", "invite", "+", "1", "on my way", "omw",
           "Yeah mate, inv pls", "+1", "nah yeah", "no worries"]
    no = ["no", "nah", "nope", "stop", "not interested", "stop whispering", "yeah nah", "stop whispering me", "Nah cheers", "maybe later"]
    got = {x: spencer.eval_json("{Greenfields.Pugs.Classify(%s)}" % L(x)) for x in yes + no + ["who is this"]}
    wrong = {x: v for x, v in got.items() if v != ([True, False] if x in yes else [False, True] if x in no else [False, False])}
    check("reply: the yes and no lists", not wrong, wrong)
    spencer.lua("Greenfields.Pugs:MarkKeen('narelle_fox')")
    check("Mark as yes: for in a dungeon, where replies come hidden", spencer.eval_json("Greenfields.Pugs:RingStatus('narelle_fox')") == "keen")
    check("don't whisper: officers only", shazza.eval_json("{Greenfields.Pugs:NoRing('trev_swift')}") == [False, "notofficer"])
    r = bazza.eval_json("{Greenfields.Pugs:NoRing('trev_swift')}")
    sim.advance(2)
    check("don't whisper: an officer's call goes round", r == [True] and spencer.eval_json("GreenfieldsDB.pugs.noRing.trev_swift ~= nil") is True)

    # --- invites ---------------------------------------------------------------------------------------------
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    sim.advance(0.5)
    check("invite: the yeses counted", spencer.eval_json(RP + ".inviteKeen.label:GetText()") == "Invite who said yes (3)",
          spencer.eval_json(RP + ".inviteKeen.label:GetText()"))
    fn = spencer.eval_json("(function() for i, t in ipairs(Greenfields_PugToasts) do if t.title == 'Randy McGee said yes' then return i end end end)()")
    i0 = len(sim.invites)
    spencer.lua_hw("Greenfields_PugToastFns[%d]()" % fn)
    sim.advance(1)
    check("invite: a click on the reply's toast invites them, full name", [x["target"] for x in sim.invites[i0:]] == ["Randy McGee"],
          sim.invites[i0:])
    i0 = len(sim.invites)
    sim.advance(121)
    click(spencer, RP + ".inviteKeen")
    sim.advance(1)
    inv = sim.invites[i0:]
    check("invite: solo, all three (four slots)", sorted(x["target"] for x in inv) == ["Kev Bloggs", "Narelle Fox", "Randy McGee"]
          and all(x.get("pug") for x in inv), inv)
    check("invite: says 'Invites sent', not 'invited'", (spencer.eval_json(RP + ".note:GetText()") or "").startswith("Invites sent to 3."),
          spencer.eval_json(RP + ".note:GetText()"))
    i0 = len(sim.invites)
    click(spencer, RP + ".inviteKeen")
    sim.advance(1)
    check("invite: not twice in two minutes", len(sim.invites) == i0)
    group(["Spencer", "Bazza", "Shazza"])
    sim.advance(121)
    click(spencer, RP + ".inviteKeen")
    sim.advance(1)
    inv = sim.invites[i0:]
    check("invite: a party of three has room for two", len(inv) == 2, inv)
    note = spencer.eval_json(RP + ".note:GetText()") or ""
    check("invite: the rest need a raid, and it says so", "Invites sent to 2." in note and "Make it a raid" in note and shown(spencer, RP + ".raid") is True, note)
    render(spencer, "pugs-ring-raid", crop=RP)
    click(spencer, RP + ".raid")
    sim.advance(1)
    check("invite: 'Make it a raid' turns the party into one", sim.group and sim.group["kind"] == "raid")
    sim.advance(121)
    i0 = len(sim.invites)
    r = hw(spencer, "local s, why, raid = Greenfields.Pugs:InviteKeen({ 'randy_mcgee', 'kev_bloggs', 'narelle_fox' }) "
                       "return tostring(s) .. ':' .. tostring(why) .. ':' .. tostring(raid)")
    sim.advance(1)
    check("invite: in a raid there's room (40 when no raid's up)", r == "3:nil:false" and len(sim.invites) == i0 + 3, r)
    group(["Spencer", "Randy McGee"])
    sim.advance(121)
    r = hw(spencer, "local s, why = Greenfields.Pugs:InviteKeen({ 'randy_mcgee' }) return tostring(s) .. ':' .. tostring(why)")
    check("invite: nobody already in the group", r == "0:none", r)
    group(["Bazza", "Spencer"], leader="Bazza")
    r = hw(spencer, "local s, why = Greenfields.Pugs:InviteKeen({ 'kev_bloggs' }) return tostring(s) .. ':' .. tostring(why)")
    check("invite: not without lead or assist", r == "0:notlead", r)
    click(spencer, RP + ".inviteKeen")
    sim.advance(0.5)
    check("invite: the panel says why", "lead or assist" in (spencer.eval_json(RP + ".note:GetText()") or ""), spencer.eval_json(RP + ".note:GetText()"))
    leave()
    click(spencer, RP + ".close")
    sim.advance(0.5)
    check("panel: Close shuts it", shown(spencer, RP) is False)

    # --- what stops a whisper ------------------------------------------------------------------------------------
    def ring(c, ids, hard=True):
        code = "local s, why, left = Greenfields.Pugs:Ring(%s) return tostring(s) .. ':' .. tostring(why) .. ':' .. #left" % L(ids)
        return hw(c, code) if hard else c.lua(code)

    seed_met(spencer, ["Wally Walkabout"])
    rate(spencer, "Wally Walkabout", 1)
    rate(spencer, "Gary Gumtree", 1, "healer")
    r = ring(spencer, ["wally_walkabout"])
    sim.advance(1)
    check("bounce: Wally's offline", r == "1:nil:0" and spencer.eval_json("Greenfields.Pugs:RingStatus('wally_walkabout')") == "bounced", r)
    check("bounce: no 'sent' stamp, and he's left a while", spencer.eval_json("GreenfieldsDB.pugs.rang.wally_walkabout == nil and "
                                                                               "GreenfieldsDB.pugs.bounced.wally_walkabout ~= nil") is True
          and "wally_walkabout" not in cands(spencer))
    sim.advance(3)
    check("bounce: an answer's an answer, the batch stays at five", spencer.eval_json("Greenfields.Pugs.T.RING_BATCH") == 5)
    # nothing comes back for one: one at a time from here
    real_chat_to = sim.chat_to
    sim.chat_to = lambda clients, event, *a: None if event == "CHAT_MSG_WHISPER_INFORM" else real_chat_to(clients, event, *a)
    try:
        r = ring(spencer, ["gary_gumtree"])
        sim.advance(4)
    finally:
        sim.chat_to = real_chat_to
    check("short: no answer for a whisper drops the batch to one", r == "1:nil:0" and spencer.eval_json("Greenfields.Pugs.T.RING_BATCH") == 1
          and "only 0 of 1" in (spencer.eval_json("Greenfields.Pugs.diag.batchWhy") or ""), (r, spencer.eval_json("Greenfields.Pugs.diag.batchWhy")))
    shrink(spencer, RING_BATCH=5)
    spencer.lua("GreenfieldsDB.pugs.rang = {} GreenfieldsDB.pugs.replied = {} GreenfieldsDB.pugs.noRing = {} GreenfieldsDB.pugs.saidNo = {} "
                "Greenfields.Pugs.ring.live = {}")
    spencer.Game.BlockChat("WHISPER", True)
    r1 = ring(spencer, ["narelle_kerr", "shaz_dunn"])
    sim.advance(1)
    r2 = ring(spencer, ["narelle_kerr"])
    check("block: the game blocks one: the batch drops to one", spencer.eval_json("Greenfields.Pugs.T.RING_BATCH") == 1
          and "SendChatMessage" in (spencer.eval_json("Greenfields.Pugs.diag.block") or ""), (r1, spencer.eval_json("Greenfields.Pugs.diag.block")))
    check("block: the next Send says so and sends nothing", r2 == "0:blocked:1", r2)
    check("block: a toast says so", any(t.get("title") == "Blocked" for t in toasts(spencer)))
    spencer.Game.BlockChat("WHISPER", False)
    r3 = ring(spencer, ["narelle_kerr", "shaz_dunn"])
    check("block: then one at a time", r3 == "1:nil:1", r3)
    sim.advance(4)
    spencer.Game.SetChatLockdown(True)
    sim.advance(0.5)
    r = ring(spencer, ["shaz_dunn"])
    check("lockdown: Ring won't", r == "0:lockdown:1", r)
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    sim.advance(0.5)
    check("lockdown: Send's greyed and says why", spencer.eval_json(RP + ".send:IsEnabled() and true or false") is False
          and "Can't whisper from in here" in (spencer.eval_json(RP + ".note:GetText()") or ""), spencer.eval_json(RP + ".note:GetText()"))
    render(spencer, "pugs-ring-lockdown", crop=RP)
    spencer.Game.SetChatLockdown(False)
    sim.advance(1)
    check("lockdown: lifted, the panel knows without a click", "Can't whisper" not in (spencer.eval_json(RP + ".note:GetText()") or "")
          and spencer.eval_json("{Greenfields.Pugs:CanRing()}") == [True], spencer.eval_json(RP + ".note:GetText()"))
    spencer.lua("GreenfieldsRingPanel:Hide()")
    spencer.Game.SetCombat(True)
    r = ring(spencer, ["shaz_dunn"])
    spencer.Game.SetCombat(False)
    check("combat: Ring won't", r == "0:combat:1", r)
    n = spencer.eval_json("#GreenfieldsDB.pugs.log")
    shrink(spencer, RING_CAP=n)
    r = ring(spencer, ["shaz_dunn"])
    check("cap: %d whispers in six hours is plenty" % n, r == "0:cap:1", r)
    shrink(spencer, RING_CAP=25)

    # --- the message from the next raid ------------------------------------------------------------------------
    r = hw(spencer, "local ok = Greenfields.Raids:CreateEvent({ title = 'Hyjal Wednesday', instance = 'Hyjal Summit', "
                       "time = GetServerTime() + 86400, duration = 10800 }, 1) return ok")
    sim.advance(2)
    m1 = spencer.eval_json("Greenfields.Pugs:RingMessage({ role = 'healer' })") or ""
    m2 = spencer.eval_json("Greenfields.Pugs:RingMessage({})") or ""
    check("message: a healer for the next raid, its day and server time", r is True and re.match(
        r"^Hi \{first\}, Greenfields need a healer for Hyjal Summit (Sun|Mon|Tue|Wed|Thu|Fri|Sat) \d{1,2}(:\d\d)?(am|pm) server time\. "
        r"Interested\? Reply yes and I'll send an invite\.$", m1) is not None, m1)
    check("message: no role, a hand", "Greenfields need a hand for Hyjal Summit" in m2, m2)
    check("message: one line, 200 at most, ratings never in it", all(len(x) <= 200 and "\n" not in x and not re.search(r"star|kudos|pleb|rated|\bgood\b|\bgreat\b", x, re.I)
                                                                     for x in (msg, m1, m2)))
    spencer.lua(V + ".role:Select('healer')")
    spencer.lua("Greenfields.PugsUI:OpenRing()")
    sim.advance(0.5)
    check("panel: the message follows the tab's role", spencer.eval_json(RP + ".msg:GetText()") == m1)
    check("panel: and so does the list", set(x[0] for x in lst(spencer.eval_json(
        "(function() local o = {} for _, e in ipairs(GreenfieldsRingPanel.items) do o[#o + 1] = { e.id } end return o end)()"))) <= {"kev_bloggs", "davo_larrikin", "shaz_dunn"})
    spencer.lua("GreenfieldsRingPanel:Hide() " + V + ".role:Select('any')")
    size = spencer.eval_json("Greenfields.Raids:Upcoming(1)[1].size")
    full_raid = (["Spencer", "Bazza", "Shazza"] + [m[0] for m in FAKE_MEMBERS])[:size if isinstance(size, int) else 20]
    group(full_raid, kind="raid")
    sim.advance(121)
    r = hw(spencer, "local s, why, raid = Greenfields.Pugs:InviteKeen({ 'narelle_kerr' }) "
                       "return tostring(s) .. ':' .. tostring(why) .. ':' .. tostring(raid)")
    check("invite: a raid's room comes from the raid that's up (%s, all here)" % size, r == "0:raidfull:false" and isinstance(size, int)
          and size < 40, (r, size))
    group(full_raid[:size - 1], kind="raid")
    r = hw(spencer, "local s, why = Greenfields.Pugs:InviteKeen({ 'narelle_kerr' }) return tostring(s) .. ':' .. tostring(why)")
    check("invite: one spot left, one invite", r == "1:nil", r)
    leave()

    # a member's panel: Send greyed, ask an officer
    shazza.lua("Greenfields.PugsUI:OpenRing()")
    sim.advance(0.5)
    check("member: Send's greyed", shazza.eval_json(RP + ".send:IsEnabled() and true or false") is False)
    check("member: ask an officer", shazza.eval_json(RP + ".note:GetText()") == "Ask an officer to use the Pug finder.", shazza.eval_json(RP + ".note:GetText()"))
    render(shazza, "pugs-ring-member", crop=RP)
    shazza.lua("GreenfieldsRingPanel:Hide()")

    # --- the rating card, up close ------------------------------------------------------------------------
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    spencer.lua("Greenfields.cdb.pugs.asks = {} Greenfields.Pugs:Invalidate()")
    sim.advance(1)
    slash(spencer, "pugs test")
    sim.advance(0.5)
    rows = prompt_rows(spencer)
    check("/gf pugs test: the card with three made-up pugs", shown(spencer, PR) is True and len(rows) == 3, rows)

    def chips(c, i):
        return lst(c.eval_json("(function() local o = {} for _, ch in ipairs(GreenfieldsPugPrompt.rows[%d].chips) do "
                               "o[#o + 1] = { ch.tag.key, ch.on == true } end return o end)()" % i))

    def chip(c, i, key):
        c.lua_hw("for _, ch in ipairs(GreenfieldsPugPrompt.rows[%d].chips) do if ch.tag.key == %s then ch:Click() end end" % (i, L(key)))

    check("card: Done is greyed till someone's picked", spencer.eval_json(PR + ".done:IsEnabled() and true or false") is False)
    click(spencer, PR + ".rows[1].kudos")
    click(spencer, PR + ".rows[3].pleb")
    sim.advance(0.3)
    c1, c3 = chips(spencer, 1), chips(spencer, 3)
    check("card: kudos brings the roles and the good words, the class's guess ticked", ["melee", True] in c1
          and any(k == "tactics" for k, _ in c1) and not any(k == "ninja" for k, _ in c1), c1)
    check("card: a pleb brings the bad words", any(k == "fire" for k, _ in c3) and not any(k == "pumps" for k, _ in c3), c3)
    for key in ("tactics", "pumps", "value"):
        chip(spencer, 1, key)
    on1 = [k for k, on in chips(spencer, 1) if on]
    check("card: three tags at most, the role included", on1 == ["melee", "tactics", "pumps"], on1)
    check("card: Done's live once someone's picked", spencer.eval_json(PR + ".done:IsEnabled() and true or false") is True)
    click(spencer, PR + ".rows[2].kudos")
    chip(spencer, 2, "tank")
    on2 = [k for k, on in chips(spencer, 2) if on]
    check("card: one role a vote", on2 == ["tank"], on2)
    click(spencer, PR + ".rows[2].kudos")
    click(spencer, PR + ".rows[2].kudos")
    on2 = [k for k, on in chips(spencer, 2) if on]
    check("card: unpick and pick again, back to the guess", on2 == ["healer"], on2)
    check("layout ok: the card", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-prompt-test", crop=PR)
    click(spencer, PR + ".good")
    sim.advance(1)
    check("test card: Kudos all shuts it and saves nothing", shown(spencer, PR) is False and asks(spencer) == []
          and any("Nothing's saved" in (t.get("text") or "") for t in toasts(spencer)))

    # a real ask from the end of a run: GF_PUG_ASK puts the card up, but never in a fight
    def end_run(c, ids, z="Stockade", secs=1500):
        c.lua("local s, m = Greenfields.Pugs.session, {} s.started = GetServerTime() - %d s.inInstance = true s.z = %s "
              "for _, id in ipairs(%s) do local r = Greenfields.cdb.pugs.met[id] m[id] = { secs = %d, n = r and r.n, g = r and r.g } end "
              "s.members = m Greenfields.Pugs:EndSession('test')" % (secs, L(z), L(ids), secs))

    asked0 = spencer.eval_json("Greenfields_PugEvents.GF_PUG_ASK or 0")
    spencer.Game.SetCombat(True)
    end_run(spencer, ["kev_bloggs", "narelle_kerr", "tazza_nguyen"])
    sim.advance(1)
    check("ask: GF_PUG_ASK fires at the end of a run", spencer.eval_json("Greenfields_PugEvents.GF_PUG_ASK or 0") == asked0 + 1
          and len(asks(spencer)) == 1, asks(spencer))
    check("card: not in a fight", shown(spencer, PR) is False)
    spencer.Game.SetCombat(False)
    sim.advance(6)
    check("card: up once the fight's over (Tazza's out: rated today, so muted)", shown(spencer, PR) is True
          and sorted(prompt_rows(spencer)) == ["kev_bloggs", "narelle_kerr"], (shown(spencer, PR), prompt_rows(spencer)))
    render(spencer, "pugs-prompt-ask", crop=PR)
    aid = asks(spencer)[0]["id"]
    for hold, on, off in (
            ("a chat lockdown", lambda: spencer.Game.SetChatLockdown(True), lambda: spencer.Game.SetChatLockdown(False)),
            ("the 60 ceremony", lambda: slash(spencer, "sixty test"), lambda: spencer.lua("GreenfieldsSixty.done:Click()")),
            ("a Most Wanted poster", lambda: spencer.lua("local N = Greenfields.Nemesis N.realPopupShowing = N.PopupShowing "
                                                         "N.PopupShowing = function() return true end"),
             lambda: spencer.lua("local N = Greenfields.Nemesis N.PopupShowing = N.realPopupShowing N.realPopupShowing = nil"))):
        click(spencer, PR + ".later")
        sim.advance(1)
        on()
        sim.advance(4)
        spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1])")
        sim.advance(1)
        up = shown(spencer, PR)
        off()
        sim.advance(6.5)
        check("card: waits out %s, then comes up" % hold, up is False and shown(spencer, PR) is True, (up, shown(spencer, PR)))
    # untouched for 30 s it goes; the ask waits
    spencer.MOCK.hoverObject = None
    spencer.Game.SetCursor(2, 2)
    sim.advance(32)
    a = asks(spencer)
    check("card: untouched, it goes after 30 s; the ask waits", shown(spencer, PR) is False and len(a) == 1 and a[0].get("later"), a)
    # Done: only who you picked
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1], { force = true })")
    sim.advance(0.5)
    i = prompt_row(spencer, "kev_bloggs")
    click(spencer, "%s.rows[%d].kudos" % (PR, i))
    click(spencer, PR + ".done")
    sim.advance(1)
    check("Done: saves the picks, skips the rest", asks(spencer) == [] and ((entry(spencer, "kev_bloggs") or {}).get("mine") or {}).get("v") == 1
          and (entry(spencer, "narelle_kerr") or {}).get("mine") is None, [asks(spencer), (entry(spencer, "kev_bloggs") or {}).get("mine")])
    check("Done: a toast", any(t.get("title") == "Done" for t in toasts(spencer)))
    # a raid's worth: four rows and "+2 more"; Escape is Later
    ids6 = ["narelle_kerr", "tazza_nguyen", "jodie_fenn", "gary_gumtree", "kylie_pike", "bazza_smith"]
    spencer.lua("Greenfields.cdb.pugs.met.narelle_kerr.mute = nil Greenfields.cdb.pugs.met.tazza_nguyen.mute = nil")
    spencer.lua("table.insert(Greenfields.cdb.pugs.asks, { id = 'raid1', t = GetServerTime(), z = 'Hyjal Summit', secs = 9000, pugs = %s, people = {} })" % L(ids6))
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1])")
    sim.advance(1)
    check("raid card: four rows", len(prompt_rows(spencer)) == 4, prompt_rows(spencer))
    more = spencer.eval_json(PR + ".more:IsShown() and " + PR + ".more.label:GetText()")
    check("U4: raid card: and '+2 more wait on the Pugs tab'", more == "+2 more wait on the Pugs tab", more)
    click(spencer, PR + ".rows[3].pleb")
    click(spencer, PR + ".rows[4].kudos")
    sim.advance(0.3)
    check("layout ok: the raid card", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-prompt-raid", crop=PR)
    spencer.MOCK.PressEscape()
    sim.advance(0.6)
    check("Escape: the card goes, the ask waits as Later", shown(spencer, PR) is False and (asks(spencer) or [{}])[0].get("later") is not None)
    spencer.lua("Greenfields.PugsUI:Present(Greenfields.Pugs:Asks()[1], { force = true })")
    sim.advance(0.5)
    click(spencer, PR + ".more")
    sim.advance(1)
    check("'+2 more' opens the Pugs tab", shown(spencer, PR) is False and spencer.eval_json("Greenfields.UI:CurrentPage()") == "roster"
          and page_tab(spencer) == "pugs")
    check("tab: the waiting strip says where and how many", "Hyjal Summit, 6 pugs" in (spencer.eval_json(V + ".waiting.text:GetText()") or ""),
          spencer.eval_json(V + ".waiting.text:GetText()"))
    click(spencer, V + ".waiting.rate")
    sim.advance(0.5)
    check("tab: Rate brings the card back", shown(spencer, PR) is True)
    click(spencer, PR + ".quiet")
    sim.advance(1)
    check("Not today: no more asks today, this one waits", (ev(spencer, "Greenfields.Pugs:Quieted()") or 0) > 86000 and len(asks(spencer)) == 1
          and any(t.get("title") == "Not today" for t in toasts(spencer)))
    spencer.lua("Greenfields.Pugs:Quiet(0) Greenfields.Pugs:Drop('raid1')")
    sim.advance(0.5)

    # --- tooltips and sightings ------------------------------------------------------------------------------
    t0s = spencer.eval_json("GetServerTime()")
    spencer.lua("Greenfields.cdb.pugs.met.randy_mcgee.seen = GetServerTime() - 9999")
    spencer.Game.SetUnit("target", "Randy McGee")
    sim.advance(0.5)
    check("sighting: targeting a pug stamps them seen", (ev(spencer, "Greenfields.cdb.pugs.met.randy_mcgee.seen") or 0) >= t0s)

    def unit_tip(c, token):
        c.lua("GameTooltip:SetOwner(UIParent, 'ANCHOR_NONE') GameTooltip:SetUnit(%s) GameTooltip:Show()" % L(token))
        lines = [str(x) for x in lst(c.eval_json("(function() local o = {} for i = 1, GameTooltip:NumLines() do local l = _G['GameTooltipTextLeft' .. i] "
                                                 "o[#o + 1] = l and l:GetText() or '' end return o end)()"))]
        c.lua("GameTooltip:Hide()")
        return [x for x in lines if "icon_star" in x or "kudos" in x or "pleb" in x]

    tip = unit_tip(spencer, "target")
    check("tooltip: one line, an inline star, the score and the tier",
          tip == ["|TInterface\\AddOns\\Greenfields\\Media\\icon_star_fill:12|t 4 Good (1 kudos)"], tip)
    spencer.lua("Greenfields.db.settings.tooltipPugs = false")
    check("tooltip: the setting turns it off", unit_tip(spencer, "target") == [])
    spencer.lua("Greenfields.db.settings.tooltipPugs = true")
    spencer.Game.SetUnit("target", "Kylie Pike")
    check("tooltip: nothing for someone nobody's rated", unit_tip(spencer, "target") == [])
    spencer.Game.SetUnit("target", "Bazza")
    check("tooltip: nothing for a guildie", unit_tip(spencer, "target") == [])
    spencer.Game.SetUnit("target", None)
    shazza.lua("Greenfields.cdb.pugs.met.mick_dundee.seen = GetServerTime() - 9999")
    shazza.Game.SetUnit("mouseover", "Mick Dundee")
    sim.advance(0.5)
    check("sighting: mousing over one stamps them too", (ev(shazza, "Greenfields.cdb.pugs.met.mick_dundee.seen") or 0) >= t0s)
    shazza.Game.SetUnit("mouseover", None)

    # --- the Residents tab still does what it did --------------------------------------------------------------
    spencer.lua("Greenfields.UI:ShowPage('roster', 'residents')")
    sim.advance(1)

    def res_items(c):
        return lst(c.eval_json("(function() local o = {} for _, e in ipairs(%s.list.items) do o[#o + 1] = { key = e.key, class = e.class, "
                               "level = e.level, online = e.online and true or false, indent = e.indent and true or false } end return o end)()" % PAGE))

    items = res_items(spencer)
    tiles = spencer.eval_json("{ %s.tiles.total.value:GetText(), %s.tiles.online.value:GetText(), %s.tiles.addon.value:GetText(), #%s.entries }"
                              % ((PAGE,) * 4))
    check("residents: the tiles count the street", tiles and str(tiles[0]) == str(tiles[3]) and int(tiles[3]) > 20 and int(tiles[1]) >= 3
          and int(tiles[2]) >= 3, tiles)
    check("residents: everyone's listed", len(items) == int(tiles[3]), (len(items), tiles))
    click(spencer, PAGE + ".mix.segs.WARRIOR")
    sim.advance(0.3)
    war = res_items(spencer)
    check("residents: the class mix filters", war and all(x["class"] == "WARRIOR" for x in war) and len(war) < len(items), [x["key"] for x in war])
    click(spencer, PAGE + ".mix.segs.WARRIOR")
    sim.advance(0.3)
    check("residents: and lets go", len(res_items(spencer)) == len(items))
    tile = spencer.rt.eval("function() return %s.tiles.online end" % PAGE)()
    spencer.Game.CursorTo(tile)
    spencer.MOCK.UserClick(tile, "LeftButton")
    sim.advance(0.3)
    on = res_items(spencer)
    check("residents: the Home now tile filters", on and all(x["online"] for x in on) and len(on) < len(items), len(on))
    spencer.MOCK.UserClick(tile, "LeftButton")
    sim.advance(0.3)
    check("residents: click it again for everyone", len(res_items(spencer)) == len(items))
    sort0 = spencer.eval_json("Greenfields.db.settings.residents.sort")
    click(spencer, PAGE + ".cols.labels.level")
    sim.advance(0.3)
    lv = [x["level"] for x in res_items(spencer) if not x["indent"]]
    check("residents: the Lvl column sorts", spencer.eval_json("Greenfields.db.settings.residents.sort") == "level" and lv == sorted(lv, reverse=True), lv)
    click(spencer, PAGE + ".cols.labels.name")
    sim.advance(0.3)
    ks = [x["key"] for x in res_items(spencer) if not x["indent"]]
    check("residents: the Resident column sorts", ks == sorted(ks), ks)
    spencer.lua("Greenfields.db.settings.residents.sort = %s" % L(sort0))
    type_text(sim, spencer, spencer.G.Greenfields.UI.pages.roster.frame.searchBox, "Baz")
    sim.advance(0.6)
    found = [x["key"] for x in res_items(spencer)]
    check("residents: the search", "Bazza" in found and len(found) < len(items), found)
    spencer.MOCK.UserType(spencer.G.Greenfields.UI.pages.roster.frame.searchBox, "", True)
    spencer.lua(PAGE + ".searchBox:ClearFocus()")
    sim.advance(0.6)
    check("layout ok: Residents", not layout_issues(spencer), layout_issues(spencer))
    render(spencer, "pugs-residents")

    # --- settings, slash commands, the doctor -------------------------------------------------------------------
    spencer.lua("Greenfields.UI:ShowPage('settings')")
    sim.advance(0.5)
    st = texts_under(spencer, "Greenfields.UI.pages.settings.frame")
    check("settings: the Pugs section and its three switches", "pugs" in [x.lower() for x in st] and "Ask me to rate pugs after a group" in st
          and "Stars on pugs' tooltips" in st and "Kudos and Pleb on the right-click menu (try it out first)" in st, [x for x in st if "ing" in x][:20])
    spencer.lua("Greenfields.UI:HideMain()")
    slash(spencer, "pugs")
    sim.advance(0.5)
    check("/gf pugs: the Pugs tab", spencer.eval_json("Greenfields.UI:CurrentPage()") == "roster" and page_tab(spencer) == "pugs")
    slash(spencer, "pugs find")
    sim.advance(0.5)
    check("/gf pugs find: the Pug finder", shown(spencer, RP) is True)
    spencer.lua("GreenfieldsRingPanel:Hide()")
    slash(spencer, "ring")
    sim.advance(0.5)
    check("/gf ring: gone (it's /gf pugs find now), no Pug finder", shown(spencer, RP) is False
          and spencer.eval_json("Greenfields.slash.ring == nil") is True)
    spencer.lua("GreenfieldsRingPanel:Hide()")
    slash(spencer, "doctor")
    lines = [str(x) for x in lst(spencer.eval_json("GreenfieldsDB.doctor.lines"))]
    dl = [x for x in lines if x.startswith("Pugs")]
    check("doctor: four Pugs lines", len(dl) == 4 and dl[0].startswith("Pugs: ") and dl[1].startswith("Pugs reads: ")
          and dl[2].startswith("Pugs whispers: ") and dl[3].startswith("Pugs menu hooked: yes"), dl)
    check("doctor: what it says", all(x in " ".join(dl) for x in ("met", "asks waiting", "complete", "incomplete", "no surname", "hidden",
                                                                  "last sender came as", "sent (", "delivered", "offline", "batch size now", "last block")), dl)

    # events, for anything else that wants to listen
    ec = {e: spencer.eval_json("Greenfields_PugEvents and Greenfields_PugEvents[%s] or 0" % L(e))
          for e in ("GF_PUGS_CHANGED", "GF_PUG_ASK", "GF_PUG_REPLIED", "GF_PUG_RING")}
    check("events: GF_PUGS_CHANGED, GF_PUG_ASK, GF_PUG_REPLIED and GF_PUG_RING all fired", all(v and v > 0 for v in ec.values()), ec)

    # --- housekeeping -------------------------------------------------------------------------------------------
    met = lst(spencer.eval_json("(function() local o = {} for _, m in ipairs(Greenfields.Pugs:Met(30)) do o[#o + 1] = { m.id, m.last } end return o end)()"))
    check("Met: the last month's, newest first", len(met) >= 12 and [m[1] for m in met] == sorted([m[1] for m in met], reverse=True), met[:3])
    spencer.lua("local c, p, t = Greenfields.cdb.pugs, Greenfields.db.pugs, GetServerTime() "
                "c.met.old_timer = { n = 'Old Timer', last = t - 31 * 86400, secs = 900 } "
                "p.rang.old_timer = { t = t - 8 * 86400, by = 'Spencer' } p.replied.old_timer = { t = t - 8 * 86400, text = 'x' } "
                "p.bounced.old_timer = t - 8 * 86400 p.rang.new_timer = { t = t - 3600, by = 'Spencer' } "
                "table.insert(c.asks, { id = 'old', t = t - 86401, z = 'Stockade', secs = 900, pugs = { 'old_timer' } }) "
                "Greenfields.Pugs:Prune()")
    pr = spencer.eval_json("(function() local c, p = Greenfields.cdb.pugs, Greenfields.db.pugs return { c.met.old_timer == nil, p.rang.old_timer == nil, "
                           "p.replied.old_timer == nil, p.bounced.old_timer == nil, p.rang.new_timer ~= nil, #c.asks == 0, c.met.randy_mcgee ~= nil } end)()")
    check("prune: a month-old met record, a day-old ask and week-old whisper stamps go; the rest stay", pr == [True] * 7, pr)
    spencer.lua("local m, t = Greenfields.cdb.pugs.met, GetServerTime() for i = 1, 310 do m['filler_' .. i] = { n = 'Filler Number' .. i, "
                "last = t - 86400 - i, secs = 1 } end Greenfields.Pugs:Prune()")
    pr = spencer.eval_json("(function() local m, n = Greenfields.cdb.pugs.met, 0 for _ in pairs(m) do n = n + 1 end "
                           "return { n, m.filler_1 ~= nil, m.filler_310 == nil, m.randy_mcgee ~= nil } end)()")
    check("prune: 300 met records at most, the oldest go", pr == [300, True, True, True], pr)
    spencer.lua("local m = Greenfields.cdb.pugs.met for id in pairs(m) do if id:find('^filler_') then m[id] = nil end end Greenfields.Pugs:Invalidate()")
    sim.advance(1)

    # --- the fuzzer over the Pugs tab, with a book in it ---------------------------------------------------
    stats = {}
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    spencer.lua("Greenfields.UI:OpenMain('roster', 'pugs')")
    sim.advance(0.5)
    n0 = len(whispers(spencer))
    e0 = len(collect_client_report(spencer)["errors"]) + len(collect_client_report(spencer)["addonErrors"])
    fuzz_root(sim, spencer, "roster", "pugs", spencer.G.Greenfields.UI.pages.roster.frame, stats, "pugs-fuzz")
    sim.advance(2)
    rep = collect_client_report(spencer)
    check("fuzz: clicking everything on the tab breaks nothing", len(rep["errors"]) + len(rep["addonErrors"]) == e0,
          {k: stats.get(k) for k in ("buttons", "clicks", "typed")})
    check("fuzz: and every whisper it set off came from a click", all(x.get("hw") for x in whispers(spencer)[n0:]))
    spencer.MOCK.HideSpecials(MAIN_FRAME)
    spencer.lua("Greenfields.UI:HideMain()")

    # --- the review's fixes, on clients of their own ------------------------------------------------------
    pugs_fixes(res, check)

    # --- the second round's fixes (R1-R6, U1-U4), on clients of their own -------------------------------------
    pugs_round2(res, check)

    # --- the whole run ---------------------------------------------------------------------------------------
    for c in sim.clients:
        rep = collect_client_report(c)
        check("no Lua errors on " + c.name, not rep["errors"] and not rep["addonErrors"], (rep["errors"] + rep["addonErrors"])[:3])
        check("nothing blocked or forbidden on " + c.name, not rep["forbidden"], rep["forbidden"][:3])
        auto = [w for w in rep.get("warnings", []) if "automatic" in json.dumps(w) and ("Pugs" in json.dumps(w))]
        check("no whisper from Pugs without a click on " + c.name, not auto, auto[:2])
        w = [x for x in rep.get("warnings", []) if any(m in json.dumps(x) for m in ("Pugs.lua", "PugsUI.lua", "Residents.lua"))]
        check("no warnings from Pugs or Residents on " + c.name, not w, w[:3])
        ws = [x for x in whispers(c) if x.get("scenario") == "pugs"]
        check("every whisper on %s went to a full name, from a click" % c.name, all(" " in (x.get("target") or "") and x.get("hw") for x in ws),
              [x for x in ws if not (" " in (x.get("target") or "") and x.get("hw"))][:3])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_rules(res):
    """Launch-week rules on their own clients: stats that can't be redone later (world map emotes, double
    deaths, one week for everyone), crowns that don't flood the guild, parties that aren't failed, the
    rough wealth score and the first-login lines. A failed check fails the run."""
    sc = res.scenario("rules")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("rules: %s (got %r)" % (name, got))

    sim = Sim(3, "rules")
    spencer, bazza, shazza = sim.clients[:3]
    for c in sim.clients:
        sim.login(c)
    sim.advance(120)

    def stat(c, key):
        return c.eval_json("Greenfields.cdb.stats[%s] or 0" % to_lua(key))

    def slash(c, msg):
        c.MOCK.HardwareCall("/gf " + msg, c.G.SlashCmdList.GREENFIELDS, msg)
        sim.advance(0.2)

    def emote_line(c):
        slash(c, "doctor")
        lines = [str(l) for l in c.eval_json("GreenfieldsDB.doctor.lines")]
        return str(next((l for l in lines if l.startswith("Emote hook")), None))

    def errors(c):
        rep = collect_client_report(c)
        return rep["errors"] + rep["addonErrors"]

    # --- one week for everyone --------------------------------------------------------
    def utc(*a):
        return calendar.timegm(a + (0,) * (6 - len(a)))

    week = spencer.rt.eval("function(ts) return Greenfields.Util.WeekKey(ts), Greenfields.Util.WeekStart(ts) end")
    for tz in (8, 11, -8, 0):        # Mandurah, Sydney in summer, the west coast of America, London
        spencer.MOCK.SetTZ(tz)
        for label, ts, key in (
            ("a second before the flip",      utc(2026, 11, 3, 15, 59, 59), 20261028),
            ("the flip, Tue 16:00 UTC",       utc(2026, 11, 3, 16),         20261104),
            ("launch morning",                utc(2026, 11, 4, 23),         20261104),
            ("the end of that week",          utc(2026, 11, 10, 15, 59, 59), 20261104),
            ("the week that spans new year",  utc(2026, 12, 29, 16),        20261230),
            ("new year's day, that week",     utc(2027, 1, 1, 5),           20261230),
            ("still that week in January",    utc(2027, 1, 5, 15, 59, 59),  20261230),
            ("first week of 2027",            utc(2027, 1, 5, 16),          20270106),
            ("the flip lands on 1 January",   utc(2024, 12, 31, 16),        20250101),
            ("just before that one",          utc(2024, 12, 31, 15, 59, 59), 20241225),
            ("over a leap day",               utc(2028, 2, 29, 16),         20280301),
        ):
            got = week(ts)
            check("week key at UTC%+d: %s" % (tz, label), got[0] == key, got[0])
    start = week(utc(2026, 11, 7, 3))[1]
    check("WeekStart is the Tuesday 16:00 UTC before", start == utc(2026, 11, 3, 16), start)
    keys = {week(utc(2026, 1, 7, 16) + i * 604800)[0] for i in range(104)}
    check("two years of weeks, 104 different keys", len(keys) == 104, len(keys))
    spencer.MOCK.SetTZ(8)

    # --- world map emotes -------------------------------------------------------------
    before = stat(spencer, "emotes")
    check("doctor: says when the hook hasn't fired", "hasn't fired" in emote_line(spencer), emote_line(spencer))
    spencer.lua("DoEmote('DANCE')")
    sim.advance(0.2)
    check("a real emote counts", stat(spencer, "emotes") == before + 1, stat(spencer, "emotes"))
    check("doctor: shows the arguments", "last DoEmote(DANCE, nil, nil), counted 1, ignored 0" in emote_line(spencer), emote_line(spencer))
    spencer.lua("DoEmote('READ', nil, true)")
    sim.advance(0.2)
    check("the world map's emote doesn't", stat(spencer, "emotes") == before + 1, stat(spencer, "emotes"))
    spencer.lua("C_ChatInfo.PerformEmote('READ', nil, true)")
    sim.advance(0.2)
    check("nor through the other door", stat(spencer, "emotes") == before + 1, stat(spencer, "emotes"))
    check("doctor: shows what it ignored", "last PerformEmote(READ, nil, true), counted 1, ignored 2" in emote_line(spencer), emote_line(spencer))
    spencer.lua("DoEmote('FLEX', nil, false)")
    sim.advance(0.2)
    check("false still counts", stat(spencer, "emotes") == before + 2, stat(spencer, "emotes"))
    spencer.rt.eval("function(M) DoEmote('WAVE', nil, M.Secret(true)) end")(spencer.MOCK)
    sim.advance(0.2)
    check("a secret third argument counts, and doesn't throw", stat(spencer, "emotes") == before + 3, stat(spencer, "emotes"))
    check("doctor: a secret argument only says hidden", ", hidden)" in emote_line(spencer), emote_line(spencer))

    # --- double deaths ----------------------------------------------------------------
    before = stat(spencer, "deaths_total")
    spencer.Game.Die()
    sim.advance(1)
    spencer.Game.Die()
    sim.advance(0.5)
    check("a repeat death inside 2 s is one death", stat(spencer, "deaths_total") == before + 1, stat(spencer, "deaths_total"))
    sim.advance(3)
    spencer.Game.Die()
    sim.advance(0.5)
    check("the next death still counts", stat(spencer, "deaths_total") == before + 2, stat(spencer, "deaths_total"))

    # --- the wealth score -------------------------------------------------------------
    score = spencer.rt.eval("function(v) return Greenfields.WealthScore(v) end")
    for label, copper, want in (("nothing", 0, 0), ("under a gold", 9999, 0), ("1g", 10000, 6), ("just under 3g", 29999, 6),
                                ("3g", 30000, 12), ("7g", 70000, 18), ("15g", 150000, 24), ("31g", 310000, 30),
                                ("63g", 630000, 36), ("1,023g", 10230000, 60), ("a million gold", 10000000000, 114),
                                ("in debt", -5, 0), ("junk", "abc", 0), ("nil", None, 0)):
        check("wealth score: " + label, score(copper) == want, score(copper))
    check("wealth score: an absurd number stops and stays sane", 0 <= score(1e300) <= 400, score(1e300))
    check("wealth score: infinity stops and stays sane", 0 <= spencer.eval_json("Greenfields.WealthScore(1/0)") <= 400)
    check("wealth score: not-a-number reads as nothing", spencer.eval_json("Greenfields.WealthScore(0/0)") == 0)
    # the promise in Settings: two amounts sharing a score are never more than double apart
    bands = {}
    for g in range(1, 200000, 7):
        bands.setdefault(score(g * 10000), []).append(g)
    worst = max((max(v) + 1) / (min(v) + 1) for v in bands.values())
    check("wealth score: a band is never wider than double", worst <= 2.0, worst)
    check("wealth score: 1g to 200,000g fits in 18 bands", len(bands) <= 18, len(bands))
    for rel in (("UI", "Settings.lua"), ("Data", "Titles.lua"), ("Modules", "Stats.lua"), ("Modules", "Fun.lua")):
        text = open(os.path.join(ADDON_DIR, *rel), encoding="utf-8").read()
        check("wealth wording is honest in " + rel[1], "within about double" in text and "12%" not in text)

    # --- crowns -----------------------------------------------------------------------
    def leader(c, key, scope="all"):
        return c.eval_json("(Greenfields.Stats:Leader(%s, %s))" % (to_lua(key), to_lua(scope)))

    def top(c, key):
        return [r["key"] for r in c.eval_json("Greenfields.Stats:Board(%s)" % to_lua(key))]

    def held(c):
        return [t["key"] for t in c.eval_json("Greenfields.Stats:TitlesOf(%s)" % to_lua(c.name))]

    def signs(c):
        return c.eval_json("rawget(_G, 'Greenfields_ToastLog')") or []

    def rows(c, kind):
        return [r["text"] for r in c.eval_json("Greenfields.Feed:Recent(50)") if r["kind"] == kind]

    for c in sim.clients:
        c.lua("local n = {} rawset(_G, 'Greenfields_ToastLog', n) local UI = Greenfields.UI local o = UI.Toast "
              "UI.Toast = function(s, t) n[#n + 1] = t.title return o(s, t) end")
    sim.advance(100)      # past the login settle time, so crowns announce
    d = stat(spencer, "deaths_total")
    check("deaths: under the minimum to start with", 0 < d < 5, d)
    check("deaths: on the board, but no crown yet", top(spencer, "deaths_total")[:1] == ["Spencer"] and leader(spencer, "deaths_total") is None,
          (top(spencer, "deaths_total"), leader(spencer, "deaths_total")))
    check("deaths: TitlesOf doesn't hand it out either", "deaths_total" not in held(spencer), held(spencer))
    check("deaths: no feed row for it yet", not any("Spirit Healer" in t for t in rows(spencer, "title")), rows(spencer, "title"))
    while stat(spencer, "deaths_total") < 5:
        spencer.Game.Die()
        sim.advance(3)
    sim.advance(20)
    check("deaths: the minimum claims it", leader(spencer, "deaths_total") == "Spencer", leader(spencer, "deaths_total"))
    check("deaths: TitlesOf has it now", "deaths_total" in held(spencer), held(spencer))
    check("the new crown is a feed row", any("Spirit Healer" in t for t in rows(spencer, "title")), rows(spencer, "title"))
    check("and no sign for the one who took it", "New crown in town" not in signs(spencer), signs(spencer))
    sim.advance(5)
    check("the others get the feed row", any("Spirit Healer" in t for t in rows(bazza, "title")), rows(bazza, "title"))
    check("and no sign either", "New crown in town" not in signs(bazza), signs(bazza))
    # an old copy of the addon still flags crowns; dings, badges and joins keep their signs
    spencer.lua("Greenfields.Comm:Guild('FD', { k = 'title', x = 'An old copy took a crown.', o = 1 })")
    sim.advance(1)
    check("an old copy can't make a crown sign", any("old copy" in t for t in rows(bazza, "title")) and "New crown in town" not in signs(bazza), signs(bazza))
    for kind, headline in (("level", "Ding on the street"), ("badge", "Badge earned"), ("join", "New neighbour")):
        spencer.lua("Greenfields.Feed:Post(%s, %s)" % (to_lua(kind), to_lua("Testing the %s sign." % kind)))
        sim.advance(2)
        check(kind + " keeps its sign", headline in signs(bazza), signs(bazza))

    # what the pages make of a crown nobody's claimed: emotes are on the board, under their minimum
    home = "Greenfields.UI.pages.home.frame"
    fame = "Greenfields.UI.pages.fame.frame"
    spencer.lua("Greenfields.UI:ShowPage('fame', 'shame')")
    sim.advance(1)
    card = spencer.eval_json("(function() for _, c in ipairs(%s.views.grid.cards) do if c.def and c.def.key == 'emotes' then "
                             "return { claimed = c.claimed, held = c.held, name = c.name:GetText() } end end end)()" % fame)
    check("Hall: on the board under the minimum is up for grabs", top(spencer, "emotes")[:1] == ["Spencer"] and card
          and card["claimed"] is False and "Up for grabs" in str(card["name"]), card)
    spencer.lua("Greenfields.UI:ShowPage('fame', 'emotes')")
    sim.advance(1)
    check("Leaderboard: no crown on the top row yet", spencer.eval_json("%s.crownKey" % fame) is None, spencer.eval_json("%s.crownKey" % fame))
    spencer.lua("Greenfields.UI:ShowPage('fame', 'deaths_total')")
    sim.advance(1)
    check("Leaderboard: the holder wears it", spencer.eval_json("%s.crownKey" % fame) == "Spencer", spencer.eval_json("%s.crownKey" % fame))

    # the wealth pair: nobody's crowned until somebody's got something, and ties settle the same everywhere
    def money(s, b, m):
        spencer.Game.SetMoney(s * 10000)
        bazza.Game.SetMoney(b * 10000)
        shazza.Game.SetMoney(m * 10000)
        sim.advance(330)      # the stats doc waits up to five minutes to go out

    def home_tile(c, key):
        c.lua("Greenfields.UI:ShowPage('home')")
        sim.advance(1)
        return c.eval_json("(function() for _, t in ipairs(%s.crowns.tiles) do if t.def and t.def.key == %s then "
                           "return t.name:GetText() end end end)()" % (home, to_lua(key)))

    money(20, 40, 5)
    for c in sim.clients:
        check("everyone under 63g: no richest on " + c.name, leader(c, "wealth") is None, leader(c, "wealth"))
        check("everyone under 63g: no poorest on " + c.name, leader(c, "wealth_low") is None, leader(c, "wealth_low"))
        check("the board still shows the order on " + c.name, top(c, "wealth") == ["Bazza", "Spencer", "Shazza"], top(c, "wealth"))
    check("Home: the richest crown's up for grabs", "Up for grabs" in str(home_tile(spencer, "wealth")), home_tile(spencer, "wealth"))
    money(1200, 40, 5)
    for c in sim.clients:
        check("someone clears the bar: richest on " + c.name, leader(c, "wealth") == "Spencer", leader(c, "wealth"))
        check("and the poorest can be crowned on " + c.name, leader(c, "wealth_low") == "Shazza", leader(c, "wealth_low"))
        board = c.eval_json("Greenfields.Stats:Board('wealth')")
        check("rank stats still hide the score on " + c.name, all("value" not in r and "score" not in r for r in board), board)
    check("Home: the richest crown's claimed", "Spencer" in str(home_tile(spencer, "wealth")), home_tile(spencer, "wealth"))
    money(100, 110, 90)
    for c in sim.clients:
        check("a three-way tie goes by name on " + c.name, top(c, "wealth") == ["Bazza", "Shazza", "Spencer"], top(c, "wealth"))
        check("the richest of a tie agrees on " + c.name, leader(c, "wealth") == "Bazza", leader(c, "wealth"))
        check("the poorest of a tie isn't the same person on " + c.name, leader(c, "wealth_low") == "Spencer", leader(c, "wealth_low"))
    bazza.lua("Greenfields.db.settings.shareWealth = false")
    sim.advance(340)
    check("opting out takes you off the board", top(spencer, "wealth") == ["Shazza", "Spencer"], top(spencer, "wealth"))
    bazza.lua("Greenfields.db.settings.shareWealth = true")

    # --- parties aren't failures ------------------------------------------------------
    def analyze(members):
        return spencer.eval_json("(function() local r = Greenfields.Buffs:Analyze(%s) local out = { score = r.score, missing = r.missing, "
                                 "under60 = r.under60, covered = r.covered, applicable = r.applicable, cats = {} } "
                                 "for k, e in pairs(r.cats) do out.cats[k] = { status = e.status, tooLow = e.tooLow } end return out end)()" % to_lua(members))

    low = [{"key": "Davo", "class": "WARRIOR", "level": 14}, {"key": "Kylie", "class": "PALADIN", "level": 14},
           {"key": "Macca", "class": "HUNTER", "level": 14}, {"key": "Sheila", "class": "PRIEST", "level": 14},
           {"key": "Tazza", "class": "WARLOCK", "level": 14}]
    rep = analyze(low)
    for k in ("kings", "spirit", "crit"):
        check("level 14: %s, which nobody can learn, isn't missing" % k, rep["cats"][k]["status"] == "na" and rep["cats"][k].get("tooLow") is True, rep["cats"][k])
        check("level 14: nor on the missing list: " + k, k not in (rep["missing"] or []), rep["missing"])
    check("level 14: what they can learn still counts", rep["cats"]["wisdom"]["status"] != "na" and rep["cats"]["stamina"]["status"] != "na", rep["cats"])
    check("level 14: flagged under 60", rep["under60"] is True)
    check("level 14: the count adds up", rep["applicable"] == 6 and 0 <= rep["covered"] <= 6, (rep["covered"], rep["applicable"]))
    edge = analyze([{"key": "Kylie", "class": "PALADIN", "level": 19}, {"key": "Macca", "class": "HUNTER", "level": 19}])
    check("level 19: Kings still too low", edge["cats"]["kings"]["status"] == "na", edge["cats"]["kings"])
    edge = analyze([{"key": "Kylie", "class": "PALADIN", "level": 20}, {"key": "Macca", "class": "HUNTER", "level": 19}])
    check("level 20: Kings is in play", edge["cats"]["kings"]["status"] != "na" and not edge["cats"]["kings"].get("tooLow"), edge["cats"]["kings"])
    edge = analyze([{"key": "Macca", "class": "HUNTER", "level": 20}, {"key": "Davo", "class": "WARRIOR", "level": 19}])
    check("level 20 with no paladin: Kings really is missing", edge["cats"]["kings"]["status"] == "missing", edge["cats"]["kings"])
    one = analyze(low + [{"key": "Kev", "class": "ROGUE", "level": 60}])
    check("one 60 in the group: everything's in play", all(not e.get("tooLow") for e in one["cats"].values()), one["cats"])
    full = analyze([dict(m, level=60) for m in low])
    check("all 60: nothing's too low", all(not e.get("tooLow") for e in full["cats"].values()), full["cats"])
    check("all 60: not flagged", full["under60"] is False)
    strangers = [{"key": "Stranger%d" % i, "class": m["class"]} for i, m in enumerate(low)]
    blank = analyze(strangers)
    known = analyze([dict(m, level=60) for m in strangers])
    check("a level nobody can read counts as 60, as it always has", blank["score"] == known["score"] and blank["under60"] is False
          and blank["cats"]["kings"]["status"] != "na", (blank["score"], known["score"], blank["cats"]["kings"]))
    # someone whose profile proves they've got the spell isn't told it's not yet
    spencer.lua("local P = Greenfields.Profile P.__get = P.Get P.Get = function(s, k) if k == 'Kylie' then return { class = 'PALADIN', level = 14, caps = { 'kings' } } end return s.__get(s, k) end")
    proven = analyze(low)
    spencer.lua("local P = Greenfields.Profile P.Get = P.__get P.__get = nil")
    check("a proven caster under the learn level still counts", proven["cats"]["kings"]["status"] == "class", proven["cats"]["kings"])

    def party(names, level, kind="party"):
        for n in names:
            sim.world[n]["level"] = level
        if spencer.eval_json("UnitLevel('player')") != level:
            spencer.Game.SetLevel(level)
        sim.set_group(kind, names, names[0])
        sim.advance(2)

    def camp_card():
        spencer.lua("Greenfields.UI:ShowPage('home')")
        sim.advance(1)
        return spencer.eval_json("(function() local c = %s.camp local r, g, b = c.score:GetTextColor() local red = Greenfields.UI.col('red') "
                                 "return { score = c.score:GetText(), label = c.scoreLabel:GetText(), summary = c.summary:GetText(), "
                                 "red = (r == red[1] and g == red[2] and b == red[3]) } end)()" % home)

    def header():
        spencer.lua("Greenfields.UI:ShowPage('buffs', 'group')")
        sim.advance(1)
        return spencer.eval_json("Greenfields.UI.pages.buffs.frame.score:IsShown() and true or false")

    names = ["Spencer", "Davo", "Kylie", "Macca", "Sheila"]
    party(names, 14)
    got = camp_card()
    check("level 14 party, Home: no mark out of 100", re.fullmatch(r"\d+/\d+", str(got["score"])) is not None, got)
    check("level 14 party, Home: not red", got["red"] is False, got)
    check("level 14 party, Home: says why", "till 60" in str(got["summary"]) or "Sorted" in str(got["summary"]), got)
    check("level 14 party, Home: labelled for what it is", got["label"] == "covered", got)
    check("level 14 party, Buff Check: no score", header() is False)
    tile = spencer.eval_json("(function() for _, t in ipairs(Greenfields.UI.pages.buffs.frame.tiles) do if t.cat.key == 'kings' then "
                             "return { status = t.status, who = t.who:GetText() } end end end)()")
    check("level 14 party, Buff Check: Kings says not yet", tile and tile["status"] == "na" and "not yet" in str(tile["who"]), tile)

    # a booked lineup always gets its mark, even with the same people
    spencer.lua("local R = Greenfields.Raids R.__up, R.__lu = R.Upcoming, R.Lineup "
                "R.Upcoming = function() return { { id = 'fake', title = 'Test run', time = GetServerTime() + 3600, instance = 'Other' } } end "
                "R.Lineup = function() return { groups = { { 'Davo', 'Kylie', 'Macca', 'Sheila', 'Spencer' } } } end "
                "local Ro = Greenfields.Roster Ro.__lvl = Ro.Level Ro.Level = function() return 14 end")
    spencer.lua("Greenfields.UI:ShowPage('buffs', 'fake')")
    sim.advance(1)
    buffs = "Greenfields.UI.pages.buffs.frame"
    check("a booked lineup under 60 keeps its mark", spencer.eval_json("%s.view.kind" % buffs) == "event" and spencer.eval_json("%s.rep.under60" % buffs) is True
          and spencer.eval_json("%s.score:IsShown() and true or false" % buffs) is True, spencer.eval_json("%s.view.kind" % buffs))
    spencer.lua("local R = Greenfields.Raids R.Upcoming, R.Lineup = R.__up, R.__lu R.__up, R.__lu = nil, nil "
                "local Ro = Greenfields.Roster Ro.Level = Ro.__lvl Ro.__lvl = nil")

    party(names, 60)
    got = camp_card()
    check("level 60 party, Home: back to the number", re.fullmatch(r"\d+", str(got["score"])) is not None and got["label"] == "score", got)
    check("level 60 party, Buff Check: score shows", header() is True)
    party(names, 14, "raid")
    got = camp_card()
    check("raid under 60, Home: the raid maths stay", re.fullmatch(r"\d+", str(got["score"])) is not None and got["label"] == "score", got)
    check("raid under 60, Buff Check: score shows", header() is True)
    sim.clear_group()
    sim.advance(1)

    for c in sim.clients:
        check("no Lua errors on " + c.name, not errors(c), errors(c))

    # --- first login ------------------------------------------------------------------
    sim2 = Sim(5, "rules2")
    a, b, m, k, t = sim2.clients[:5]
    TELL = ["profession windows", "/gf main", "within about double"]

    def told(c):
        lines = [str(l) for l in c.jsonv(c.MOCK.printLog)]
        return [sum(1 for l in lines if text in l) for text in TELL]

    def gate_test(c):
        c.MOCK.HardwareCall("/gf gate test", c.G.SlashCmdList.GREENFIELDS, "gate test")

    m.Game.SetGuild(None)                # invited later
    k.Game.SetGuild("Gooner Gang")       # someone else's guild, then ours
    for c in sim2.clients:
        sim2.login(c)
    sim2.advance(1)
    gate_test(t)
    sim2.advance(5)
    check("first login: not straight away", told(a) == [0, 0, 0], told(a))
    sim2.advance(15)
    check("first login: three lines, once", told(a) == [1, 1, 1], told(a))
    check("first login: on every character", told(b) == [1, 1, 1], told(b))
    check("first login: and it's saved on the character", a.eval_json("GreenfieldsCharDB.toldNew") is True)
    sim2.advance(120)
    check("first login: the gate test holds it back", told(t) == [0, 0, 0], told(t))
    check("first login: no guild, nothing said", told(m) == [0, 0, 0], told(m))
    check("first login: another guild, nothing said", told(k) == [0, 0, 0], told(k))
    check("first login: and it's not marked as told", m.eval_json("GreenfieldsCharDB.toldNew") is None and k.eval_json("GreenfieldsCharDB.toldNew") is None)
    gate_test(t)
    sim2.advance(20)
    check("first login: told once the test's over", told(t) == [1, 1, 1], told(t))
    m.Game.SetGuild("Greenfields")
    m.fire("PLAYER_GUILD_UPDATE", "player")
    k.Game.SetGuild("Greenfields")
    k.fire("PLAYER_GUILD_UPDATE", "player")
    sim2.advance(5)
    check("first login: not the moment the gate opens", told(m) == [0, 0, 0], told(m))
    sim2.advance(15)
    check("first login: a late joiner gets it", told(m) == [1, 1, 1], told(m))
    check("first login: so does someone leaving another guild", told(k) == [1, 1, 1], told(k))
    m.Game.SetGuild(None)
    m.fire("PLAYER_GUILD_UPDATE", "player")
    sim2.advance(45)
    m.Game.SetGuild("Greenfields")
    m.fire("PLAYER_GUILD_UPDATE", "player")
    sim2.advance(30)
    check("first login: leaving and coming back doesn't repeat it", told(m) == [1, 1, 1], told(m))
    a.fire("PLAYER_ENTERING_WORLD", False, True)
    sim2.advance(20)
    check("first login: a loading screen doesn't repeat it", told(a) == [1, 1, 1], told(a))
    back = reload_client(sim2, res, a, report=False)
    fresh = sim2.by_name[back["client"]]
    sim2.advance(20)
    check("first login: nor does logging back in", told(fresh) == [0, 0, 0], told(fresh))
    for c in sim2.clients:
        check("no Lua errors on " + c.name, not errors(c), errors(c))
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_doctor(res):
    """The Black Box, /gf report, /gf doctor and /gf mic. On its own clients, because it breaks things on
    purpose to see them reported. A failed check fails the run."""
    sc = res.scenario("doctor")
    t0 = time.time()
    sim = Sim(3, "doctor")
    spencer, bazza, shazza = sim.clients

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("doctor: %s (got %r)" % (name, got))

    def slash(c, msg):
        # typed in the chat box, so it's a keypress, and the keypress is over when the handler returns
        c.MOCK.HardwareCall("/gf " + msg, c.G.SlashCmdList.GREENFIELDS, msg)
        sim.advance(0.2)

    def prints(c):
        return [str(l) for l in c.jsonv(c.MOCK.printLog)]

    def said(c, text):
        return sum(1 for l in prints(c) if text in l)

    def box_text(c):
        return str(c.eval_json("GreenfieldsModal.dialog.edit:GetText()"))

    def box_up(c):
        return c.eval_json("(rawget(_G, 'GreenfieldsModal') and GreenfieldsModal:IsShown()) and true or false") is True

    def report(c):
        slash(c, "report")
        text = box_text(c)
        c.lua("Greenfields.UI:CloseModal()")
        return text

    def doctor(c):
        slash(c, "doctor")
        return [str(l) for l in c.eval_json("GreenfieldsDB.doctor.lines")]

    def line(lines, start):
        return next((l for l in lines if l.startswith(start)), None)

    def errors(c):
        return c.eval_json("#Greenfields.errors")

    def boom(c, label, msg):
        return c.eval_json("Greenfields:Safe(%s, function() error(%s) end)" % (to_lua(label), to_lua(msg)))

    def tool_errors(c):
        # /gf report, /gf doctor and /gf mic going wrong themselves, as opposed to what they were handed
        return c.eval_json("(function() local n = 0 for _, e in ipairs(Greenfields.errors) do "
                           "if e.label == 'report' or e.label == 'doctor' or e.label == 'mic' or e.label == 'slash mic' then n = n + 1 end end return n end)()")

    def party_lines(c):
        return [m for m in sim.chat_routed if m["from"] == c.name and m["chatType"] in ("PARTY", "RAID", "INSTANCE_CHAT")]

    def stray_errors(c):
        # anything caught besides the booms this scenario sets off itself: a chat listener throwing runs under the
        # event's name, so going by the tools' own labels alone would miss it
        return [e for e in c.eval_json("(function() local t = {} for _, e in ipairs(Greenfields.errors) do "
                                       "t[#t + 1] = { label = e.label, err = e.err } end return t end)()") or []
                if e.get("label") not in ("too early", "fight", "pile", "junk", "nodb")]

    # --- the Black Box ------------------------------------------------------------------
    # broken before the saved variables are even loaded
    spencer.lua("Greenfields:Safe('too early', function() error('before the saved variables') end)")
    sim.login(spencer)
    sim.login(bazza)
    sim.login(shazza)
    sim.advance(60)
    check("no saved variables: starts empty and doesn't throw", "Errors this session: 0. In the Black Box: 0." in report(bazza), report(bazza))
    check("an error from before the saved variables loaded still lands", "before the saved variables" in report(spencer))
    boom(spencer, "fight", "wheels fell off")
    boom(spencer, "fight", "wheels fell off")
    text = report(spencer)
    check("an error shows in the report", "wheels fell off" in text, text)
    check("with what it was doing", "] fight" in text, text)
    check("once, however often it happens in a session", text.count("wheels fell off") == 1, text)
    check("event that wouldn't register: nothing yet", "wouldn't register: none" in text, text)
    spencer.lua("Greenfields:RegisterEvent('NOT_A_REAL_EVENT', function() end); Greenfields:RegisterUnitEvent('ALSO_NOT_REAL', 'player', function() end)")
    text = report(spencer)
    check("events that wouldn't register are listed", "NOT_A_REAL_EVENT" in text and "ALSO_NOT_REAL:player" in text, text)
    slash(spencer, "errors")
    check("/gf errors points at the Black Box", said(spencer, "in the Black Box") == 1, prints(spencer)[-3:])
    doctor(spencer)
    text = report(spencer)
    check("the report carries the doctor's lines", "Addon senders seen" in text and "Guild lock:" in text, text)
    check("the report is plain text", "|c" not in text and "|r" not in text, text)

    # a /reload: Lua starts again, the saved variables don't
    check("nothing else threw before the reload", not stray_errors(spencer), stray_errors(spencer))
    r = reload_client(sim, res, spencer, report=False)
    spencer = next(c for c in sim.clients if c.name == "Spencer")
    check("a reload wipes this session's list", errors(spencer) == 0, errors(spencer))
    text = report(spencer)
    check("but the error survives it", "wheels fell off" in text, [r, text])
    check("and the report says which is which", "Errors this session: 0. In the Black Box: 2." in text, text)
    boom(spencer, "fight", "wheels fell off")
    text = report(spencer)
    check("the same one next session is counted, not repeated", text.count("wheels fell off") == 1 and "2 sessions" in text, text)

    for i in range(45):
        boom(spencer, "pile", "error number %d" % i)
    kept = spencer.eval_json("#GreenfieldsDB.blackBox")
    check("keeps the last 30", kept == 30, kept)
    text = report(spencer)
    check("the newest stay, the oldest go", "error number 44" in text and "error number 0\n" not in text and "wheels fell off" not in text, text[:300])
    check("the saved text stays small", spencer.eval_json("(function() local m = 0 for _, b in ipairs(GreenfieldsDB.blackBox) do m = math.max(m, #b.err) end return m end)()") <= 900)

    # saved data from an older version, or something that's been at it with a hex editor
    for junk in ("'junk'", "7", "{ 1, 'two', { label = 5 }, { err = 9 }, { label = 'ok', err = 'old one' } }", "nil"):
        spencer.lua("GreenfieldsDB.blackBox = %s; GreenfieldsDB.doctor = %s; GreenfieldsDB.mic = %s" % (junk, junk, junk))
        text = report(spencer)
        check("bad saved data %s: the report still opens" % junk, "Greenfields" in text and "Black Box" in text, text)
        check("bad saved data %s: it just reads as not there" % junk, "Mic check: not run" in text and "Doctor: not run" in text and "untested" not in text, text)
        if "old one" in junk:
            check("bad saved data: the good entries still show", "old one" in text and "] ok" in text, text)
        check("bad saved data %s: errors still land" % junk, boom(spencer, "junk", "after " + junk) is False and spencer.eval_json("type(GreenfieldsDB.blackBox)") == "table")
        slash(spencer, "errors")
    spencer.lua("GreenfieldsDB.mic = { lines = { 1, {} } }; GreenfieldsDB.doctor = { lines = 'x' }")
    check("half-written saved data doesn't throw", "Mic check" in report(spencer))
    spencer.lua("GreenfieldsDB.mic = nil; GreenfieldsDB.doctor = nil")
    check("nothing the report did went wrong", tool_errors(spencer) == 0, tool_errors(spencer))
    spencer.lua("Greenfields.dbWas = Greenfields.db; Greenfields.db = nil")
    boom(spencer, "nodb", "no database at all")
    slash(spencer, "report")
    check("no saved variables at all: the report still opens", "no database at all" in box_text(spencer), box_text(spencer))
    spencer.lua("Greenfields.UI:CloseModal()")
    slash(spencer, "doctor")
    check("and so does the doctor", said(spencer, "Doctor's report") >= 1 and tool_errors(spencer) == 0, tool_errors(spencer))
    spencer.lua("Greenfields.db = Greenfields.dbWas; Greenfields.dbWas = nil")
    # the copy box is broken: the text still comes out, in chat
    spencer.lua("Greenfields.boxWas = Greenfields.UI.CopyBox; Greenfields.UI.CopyBox = function() error('no box') end")
    slash(spencer, "report")
    check("no copy box: it prints instead", said(spencer, "Errors this session") >= 1)
    spencer.lua("Greenfields.UI.CopyBox = Greenfields.boxWas")
    # one part of the report dying doesn't take the rest with it
    spencer.lua("Greenfields.failedWas = Greenfields.failedEvents; Greenfields.failedEvents = nil")
    text = report(spencer)
    check("a dead part of the report says untested", "Events: untested (" in text and "Errors this session" in text and "Guild lock:" in text, text)
    spencer.lua("Greenfields.failedEvents = Greenfields.failedWas; Greenfields.failedWas = nil")
    slash(spencer, "report clear")
    check("/gf report clear empties it", "In the Black Box: 0." in report(spencer))

    # --- the doctor ---------------------------------------------------------------------
    lines = doctor(bazza)
    bounces = line(lines, "Whisper bounces:") or ""
    check("doctor: says the not-found pattern got built", "pattern built" in bounces and "No player named" in bounces, bounces)
    bazza.lua("Greenfields.bounceWas = Greenfields.Comm.BouncePattern; Greenfields.Comm.BouncePattern = function() end")
    bounces = line(doctor(bazza), "Whisper bounces:") or ""
    check("doctor: says so when the pattern didn't get built", "no not-found pattern" in bounces, bounces)
    bazza.lua("Greenfields.Comm.BouncePattern = function() error('boom') end")
    bounces = line(doctor(bazza), "Whisper bounces:") or ""
    check("doctor: the whisper bounces line says untested if it dies", bounces.startswith("Whisper bounces: untested ("), bounces)
    bazza.lua("Greenfields.Comm.BouncePattern = Greenfields.bounceWas; Greenfields.bounceWas = nil")
    for start in ("Client", "Guild lock: Open", "Addon senders seen", "Sender naming: ", "Repeated first names: none in", "Loot methods the client lists: ",
                  "Restrictions: Chat=off Combat=off Encounter=off Map=off PvPMatch=off ChallengeMode=off", "Meter API: C_DamageMeter has 3", "Loot history API: C_LootHistory has 2",
                  "Guild location (loaded", "Guild location, can change", "Errors captured"):
        check("doctor says: " + start, line(lines, start) is not None, lines)
    check("doctor reads how senders are named", "as Name-Suffix" in line(lines, "Sender naming"), line(lines, "Sender naming"))
    check("doctor reads the loot methods", "Group" in line(lines, "Loot methods") and "Masterlooter" in line(lines, "Loot methods") and "Now: solo" in line(lines, "Loot methods"), line(lines, "Loot methods"))
    check("doctor reads the guild's location", line(lines, "Guild location (loaded").endswith("): true, 0, 3, 0, 0, 30"), line(lines, "Guild location (loaded"))
    check("and who can change it", line(lines, "Guild location, can change").endswith("): false, true"), line(lines, "Guild location, can change"))
    check("the meter answers with both its returns", 'IsDamageMeterAvailable says true, ""' in line(lines, "Meter API"), line(lines, "Meter API"))
    check("the doctor lists the meter's reset but never calls it", "ResetAllCombatSessions" in line(lines, "Meter API") and "must never call" not in line(lines, "Meter API"), line(lines, "Meter API"))
    bazza.lua("Enum.AddOnRestrictionType.Housing = 6")
    got = line(doctor(bazza), "Restrictions")
    check("a restriction type we didn't know about gets asked too", "ChallengeMode=off Housing=off" in got, got)
    bazza.lua("Enum.AddOnRestrictionType.Housing = nil")
    bazza.Game.SetCombat(True)
    lines = doctor(bazza)
    check("doctor sees a restriction come on", "Combat=on" in line(lines, "Restrictions"), line(lines, "Restrictions"))
    bazza.Game.SetCombat(False)
    # a probe that dies says so, and the rest carry on
    n = errors(bazza)
    bazza.lua("local C = Greenfields.Comm; C.peersWas = C.OnlinePeers; C.OnlinePeers = function() error('kaboom') end")
    lines = doctor(bazza)
    check("a dead probe says untested", (line(lines, "Comm") or "").startswith("Comm: untested (") and "kaboom" in line(lines, "Comm"), line(lines, "Comm"))
    check("and the rest still run", line(lines, "Errors captured") is not None and line(lines, "Guild lock") is not None, lines)
    check("and nothing's recorded as an error", errors(bazza) == n)
    bazza.lua("local C = Greenfields.Comm; C.OnlinePeers = C.peersWas; C.peersWas = nil")
    # every probe dying at once
    bazza.lua("Greenfields.apiWas = Greenfields.API.GuildMembers; Greenfields.API.GuildMembers = function() error('no roster') end; "
              "Greenfields.rosterWas = Greenfields.Roster; Greenfields.Roster = nil; Greenfields.storeWas = Greenfields.Store; Greenfields.Store = nil")
    lines = doctor(bazza)
    check("with the roster and store gone: still a full report", line(lines, "Errors captured") is not None
          and "untested" in line(lines, "Roster:") and "untested" in line(lines, "Repeated first names") and errors(bazza) == n, lines)
    bazza.lua("Greenfields.API.GuildMembers = Greenfields.apiWas; Greenfields.Roster = Greenfields.rosterWas; Greenfields.Store = Greenfields.storeWas")
    # things that can't be told apart from "no" unless they say so
    bazza.lua("local R = C_RestrictedActions; R.realCheck = R.IsAddOnRestrictionActive; "
              "R.IsAddOnRestrictionActive = function(k) if k == Enum.AddOnRestrictionType.Map then error('nope') end return R.realCheck(k) end; "
              "Enum.AddOnRestrictionType.PvPMatch = nil")
    got = line(doctor(bazza), "Restrictions")
    check("a restriction that won't answer is untested, not off", "Map=untested" in got and "PvPMatch=untested" in got and "Chat=off" in got, got)
    bazza.lua("local R = C_RestrictedActions; R.IsAddOnRestrictionActive = R.realCheck; R.realCheck = nil; Enum.AddOnRestrictionType.PvPMatch = 4")
    bazza.lua("C_DamageMeter.IsDamageMeterAvailable = function() error('meter says no') end; C_DamageMeter.GetAvailableCombatSessions = function() return { MOCK_NOTHING = 1 } end; C_LootHistory.GetAllEncounterInfos = nil; C_LootHistory.GetLootHistoryTime = nil; C_LootHistory.SomethingElse = function() end")
    lines = doctor(bazza)
    check("a meter call that fails is untested", "IsDamageMeterAvailable untested (" in line(lines, "Meter API") and "meter says no" in line(lines, "Meter API"), line(lines, "Meter API"))
    check("and the others still answer", "GetAvailableCombatSessions says {MOCK_NOTHING=1}" in line(lines, "Meter API"), line(lines, "Meter API"))
    check("no call we know is untested", "SomethingElse" in line(lines, "Loot history API") and "untested" in line(lines, "Loot history API"), line(lines, "Loot history API"))
    bazza.lua("C_DamageMeter = nil; C_LootHistory = nil; C_GuildInfo.GetPreferredPlaySettings = nil")
    lines = doctor(bazza)
    check("no meter table says so", "isn't on this client" in line(lines, "Meter API"), line(lines, "Meter API"))
    check("no location setting says so", "no such setting" in line(lines, "Guild location"), line(lines, "Guild location"))
    bazza.lua("C_GuildInfo.GetPreferredPlaySettings = function() error('not your guild') end")
    got = line(doctor(bazza), "Guild location")
    check("a location call that fails is untested", got.startswith("Guild location: untested") and "not your guild" in got, got)
    bazza.lua("Greenfields.API.ownMembers = Greenfields.API.GuildMembers; Greenfields.API.GuildMembers = function() return "
              "{ { name = 'Davo Smith', key = 'Davo' }, { name = 'Davo Jones', key = 'Davo' }, { name = 'Kylie Ng', key = 'Kylie' } }, 2 end")
    got = line(doctor(bazza), "Repeated first names")
    check("repeated first names get named", "Davo x2 (Davo Smith, Davo Jones)" in got and "Kylie" not in got and "2 rows were hidden" in got, got)
    bazza.lua("Greenfields.API.GuildMembers = function() return {}, 0 end")
    got = line(doctor(bazza), "Repeated first names")
    check("no rows read is untested, not none", got.startswith("Repeated first names: untested"), got)
    bazza.lua("Greenfields.API.GuildMembers = Greenfields.API.ownMembers; Greenfields.API.ownMembers = nil")
    # nobody else heard from: a fresh look at the senders
    bazza.lua("local C = Greenfields.Comm; C.sendersWas = C.senders; C.senders = {}")
    got = line(doctor(bazza), "Sender naming")
    check("no senders seen is untested", got.startswith("Sender naming: untested"), got)
    bazza.lua("local C = Greenfields.Comm; C.senders = C.sendersWas; C.sendersWas = nil")
    bazza.Game.SetSecret("chat", True)
    bazza.Game.SetSecret("names", True)
    bazza.Game.SetSecret("roster", True)
    lines = doctor(bazza)
    check("with names and chat hidden the doctor still finishes", line(lines, "Errors captured") is not None, lines)
    for cat in ("chat", "names", "roster"):
        bazza.Game.SetSecret(cat, False)

    # --- /gf mic ------------------------------------------------------------------------
    slash(bazza, "mic")
    check("mic, solo: says so and sends nothing", said(bazza, "Nobody to test on") == 1 and not party_lines(bazza))
    sim.set_group("party", ["Spencer", "Bazza", "Shazza"], "Spencer")
    sim.advance(1)
    before = spencer.eval_json("Greenfields.Store:Count('loot')")
    slash(bazza, "mic")
    sim.advance(0.2)
    check("mic: one line to the party", len(party_lines(bazza)) == 1 and party_lines(bazza)[0]["chatType"] == "PARTY", party_lines(bazza))
    check("mic: sent in the keypress, not a tick later", bazza.jsonv(bazza.MOCK.chatLog)[-1].get("hw") is True, bazza.jsonv(bazza.MOCK.chatLog)[-1])
    slash(bazza, "mic")
    check("mic: asking again while it's listening sends nothing", len(party_lines(bazza)) == 1 and said(bazza, "Still listening") == 1)
    shazza.lua_hw("RandomRoll(1, 100)")
    sim.advance(0.5)
    got = [str(l) for l in bazza.eval_json("GreenfieldsDB.mic.lines")]
    check("mic: it saw its own line come back, and from whom", "came back" in got[0] and "Bazza-" in got[0] and "key as Bazza" in got[0], got)
    check("mic: it read the roll", got[1].startswith("/roll: read") and "Shazza rolled" in got[1] and "in the group: true" in got[1], got)
    check("mic: the results go to chat", said(bazza, "/roll: read") == 1)
    check("mic: the results go in the report", "/roll: read" in report(bazza))
    # it's done: later rolls and a long wait do nothing more
    n = said(bazza, "Mic check:")
    shazza.lua_hw("RandomRoll(1, 100)")
    sim.advance(65)
    check("mic: it's stopped listening", said(bazza, "Mic check:") == n and len(party_lines(bazza)) == 1)
    check("mic: the group got one line and no rolls from it", not any(m for m in sim.chat_routed if m["from"] == "Bazza" and m["chatType"] != "PARTY"))
    check("mic: the Loot Desk didn't hear about it", bazza.eval_json("Greenfields.Loot:CurrentRoll() == nil") is True and spencer.eval_json("Greenfields.Store:Count('loot')") == before)
    check("mic: not saved anywhere the desk reads", bazza.eval_json("GreenfieldsDB.guilds[Greenfields.gdbKey].mic == nil and GreenfieldsCharDB.mic == nil") is True)
    # nobody rolls
    slash(spencer, "mic")
    sim.advance(61)
    got = [str(l) for l in spencer.eval_json("GreenfieldsDB.mic.lines")]
    check("mic: no roll is untested, not no", got[1].startswith("/roll: untested") and "Nobody rolled" in got[1], got)
    check("mic: the line still came back", "came back" in got[0], got)
    # the game hides the system channel and the group chat
    shazza.Game.SetSecret("chat", True)
    slash(shazza, "mic")
    bazza.lua_hw("RandomRoll(1, 100)")
    sim.advance(61)
    shazza.Game.SetSecret("chat", False)
    got = [str(l) for l in shazza.eval_json("GreenfieldsDB.mic.lines")]
    check("mic: a hidden line can't be claimed", "hid the text" in got[0], got)
    check("mic: a hidden roll is untested", got[1].startswith("/roll: untested") and "hid" in got[1], got)
    # locked down in a boss fight
    n = len(party_lines(bazza))
    bazza.Game.SetChatLockdown(True)
    slash(bazza, "mic")
    sim.advance(61)
    bazza.Game.SetChatLockdown(False)
    got = [str(l) for l in bazza.eval_json("GreenfieldsDB.mic.lines")]
    check("mic: chat lockdown is untested", "not posted (lockdown), so untested" in got[0] and len(party_lines(bazza)) == n, got)
    check("mic: the mock didn't catch it sending anyway", not any("lockdown" in str(f) for f in collect_client_report(bazza)["forbidden"]))
    # the game refuses the send after all
    slash(bazza, "mic")
    bazza.fire("ADDON_ACTION_BLOCKED", "Greenfields", "SendChatMessage()")
    sim.advance(61)
    got = [str(l) for l in bazza.eval_json("GreenfieldsDB.mic.lines")]
    check("mic: a blocked send says so", "blocked" in got[0] and "SendChatMessage" in got[0], got)
    # a roll on at the desk: this would feed it
    bazza.lua("local L = Greenfields.Loot; L.rollWas = L.CurrentRoll; L.CurrentRoll = function() return { done = false } end")
    n = len(party_lines(bazza))
    slash(bazza, "mic")
    check("mic: stays out of a live desk roll", len(party_lines(bazza)) == n and said(bazza, "roll on at the Loot Desk") == 1)
    bazza.lua("local L = Greenfields.Loot; L.CurrentRoll = L.rollWas; L.rollWas = nil")
    # the guild lock
    n = len(party_lines(bazza))
    slash(bazza, "gate test")
    slash(bazza, "mic")
    sim.advance(0.5)
    check("mic, gate shut: nothing goes out", len(party_lines(bazza)) == n)
    check("mic, gate shut: gets the gate", bazza.eval_json("GreenfieldsGate:IsShown()") is True)
    bazza.lua("GreenfieldsGate:Hide()")
    slash(bazza, "report")
    check("/gf report opens with the gate shut", box_up(bazza) and bazza.eval_json("GreenfieldsGate:IsShown()") is False)
    check("and says the gate's shut", "Test mode" in box_text(bazza), box_text(bazza))
    bazza.lua("Greenfields.UI:CloseModal()")
    slash(bazza, "gate test")
    # started, then shut out part way through: it stops hearing things
    slash(bazza, "mic")
    n = len(party_lines(bazza))
    slash(bazza, "gate test")
    shazza.lua_hw("RandomRoll(1, 100)")
    sim.advance(0.5)
    slash(bazza, "gate test")
    bazza.lua("if rawget(_G, 'GreenfieldsGate') then GreenfieldsGate:Hide() end")
    check("mic: shut part way through, it hears nothing", said(bazza, "/roll: read") == 1, said(bazza, "/roll: read"))
    sim.advance(61)
    check("mic: and nothing more goes out", len(party_lines(bazza)) == n)
    for c in sim.clients:
        check("/gf report, doctor and mic never threw on " + c.name, tool_errors(c) == 0, tool_errors(c))
        check("and nothing else was caught throwing on " + c.name, not stray_errors(c), stray_errors(c))
        rep = collect_client_report(c)
        check("no uncaught Lua errors on " + c.name, not rep["errors"], rep["errors"])
        check("no taint on " + c.name, not rep["taint"], rep["taint"])
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_release(res):
    """tools/release.py with every git call and network call faked: the version guard, the stable zip, the
    upload order and the commit message. Nothing here can touch git or GitHub, because the module's own
    subprocess and opener are swapped out before anything runs. A failed check fails the run."""
    sc = res.scenario("release")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("release: %s (got %r)" % (name, got))

    path = os.path.join(ROOT, "tools", "release.py")
    spec = importlib.util.spec_from_file_location("gf_release_under_test", path)
    rel = importlib.util.module_from_spec(spec)
    was_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(rel)
    finally:
        sys.dont_write_bytecode = was_dont_write

    class Done:
        def __init__(self, stdout=""):
            self.returncode, self.stdout, self.stderr = 0, stdout, ""

    git_calls = []
    local, remote = [], []
    # the fakes below are the whole safety of this test, so a call that gets past them is stopped dead here
    real_calls = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def no_real_process(cmd, *a, **k):
        real_calls.append(cmd)
        raise AssertionError("the release test tried to run a real process: %r" % (cmd,))

    subprocess.run, subprocess.Popen = no_real_process, no_real_process

    def fake_run(cmd, **kw):
        git_calls.append(list(cmd))
        if cmd[:2] == ["git", "tag"] and "--list" in cmd:
            return Done("\n".join(local))
        if cmd[:2] == ["git", "ls-remote"]:
            wanted = [c for c in cmd[3:] if c != "origin"]
            lines = ["%040d\trefs/tags/%s" % (i, t) for i, t in enumerate(remote)
                     if not wanted or "refs/tags/" + t in wanted]
            return Done("\n".join(lines))
        if cmd[:2] == ["git", "symbolic-ref"]:
            return Done("main")
        if cmd[:2] == ["git", "rev-parse"] and "--is-inside-work-tree" in cmd:
            return Done("true")
        if cmd[:2] == ["git", "rev-parse"] and "refs/tags/" in " ".join(cmd):
            r = Done()
            r.returncode = 1
            return r
        return Done("")

    class FakeSubprocess:
        run = staticmethod(fake_run)

    class Refused:
        def open(self, *a, **k):
            raise AssertionError("the release test tried to use the network")

    gh = []

    def fake_gh(method, url, token, body=None, data=None, content_type="application/json"):
        gh.append((method, url))
        if method == "GET" and "/releases?" in url:
            return []
        if method == "POST" and url.endswith("/releases"):
            return {"id": 7, "upload_url": rel.UPLOADS + "repos/x/y/releases/7/assets{?name,label}", "assets": []}
        if method == "PATCH":
            return {"html_url": "https://example.invalid/fake"}
        if method == "GET":
            return {"permissions": {"push": True}}
        return {}

    rel.subprocess = FakeSubprocess
    rel._opener = Refused()
    rel.gh_api = fake_gh
    rel.github_token = lambda: "fake-token"

    def stopped(fn, *a):
        """True when `fn` refused (release.py's die() exits with 1)."""
        out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            fn(*a)
            return False
        except SystemExit:
            return True
        finally:
            sys.stdout.close()
            sys.stdout = out

    # --- never at or below the highest tag --------------------------------------------
    tags = ["v1.0.3", "v1.1.0", "v1.1.2", "v1.0.10", "v1.2.0-beta", "oddball"]
    check("the highest tag ignores betas and strays", rel.highest_tag(tags) == (1, 1, 2), rel.highest_tag(tags))
    check("no tags, no objection", not stopped(rel.check_against_tags, "0.0.1", []))
    check("the highest tag compares numbers, not text", rel.highest_tag(["v1.0.9", "v1.0.10"]) == (1, 0, 10), rel.highest_tag(["v1.0.9", "v1.0.10"]))
    for version, rebuild, refuse, why in (
        ("1.1.3", False, False, "a higher patch goes"),
        ("1.2.0", False, False, "a higher minor goes"),
        ("1.1.2", False, True, "the same version is refused"),
        ("1.1.1", False, True, "a lower patch is refused"),
        ("1.0.99", False, True, "a lower minor is refused, whatever the digits look like"),
        ("1.1.2", True, False, "--rebuild can finish the highest tag"),
        ("1.1.1", True, True, "--rebuild can't go below it"),
        ("1.1.3", True, False, "--rebuild above it is fine"),
    ):
        check("tags: " + why, stopped(rel.check_against_tags, version, tags, rebuild) == refuse, (version, rebuild))
    check("numbers compare as numbers: 1.0.10 beats 1.0.9",
          stopped(rel.check_against_tags, "1.0.9", ["v1.0.10"]))

    # main() from the top. Everything past the guard is booby-trapped, so a broken guard can't write a file.
    class Reached(Exception):
        pass

    def trap(*a, **k):
        raise Reached()

    for name in ("release_changelog", "write_changelog_lua", "write_toc_version", "run_checks", "package", "publish"):
        setattr(rel, name, trap)
    argv = sys.argv

    def main_with(*args):
        sys.argv = ["release.py"] + list(args)
        out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            rel.main()
            return "finished"
        except SystemExit:
            return "refused"
        except Reached:
            return "past the guard"
        finally:
            sys.stdout.close()
            sys.stdout = out
            sys.argv = argv

    current = rel.read_toc_version()
    a, b, c = rel.vkey(current)
    above = "%d.%d.%d" % (a + 1, 0, 0)
    far = "%d.0.0" % (a + 5)
    local[:] = ["v" + current]
    got = main_with(above)
    check("main: a version above every tag gets through", got == "past the guard", got)
    local[:] = ["v" + current, "v" + far]
    got = main_with(above)
    check("main: refuses below a local tag, even when it's above the TOC", got == "refused", got)
    got = main_with("--rebuild")
    check("main: --rebuild refuses below a local tag too", got == "refused", got)
    local[:] = ["v" + current]
    got = main_with(far)
    check("main: a far higher version still gets through", got == "past the guard", got)
    check("main: the check reads the local tags", ["git", "tag", "--list"] in git_calls, git_calls[-3:])

    # origin can be ahead of this PC, which is only a publish's business
    remote[:] = ["v" + current, "v" + far]
    check("preflight: refuses below a tag that's only on origin",
          stopped(rel.preflight, above, "owner/repo", False))
    remote[:] = ["v" + current]
    check("preflight: fine once it's above origin's too", not stopped(rel.preflight, above, "owner/repo", False))

    # --- the package ------------------------------------------------------------------
    tmp = tempfile.mkdtemp(prefix="gf_release_")
    source = importlib.util.module_from_spec(spec)
    was_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(source)
    finally:
        sys.dont_write_bytecode = was_dont_write
    # the real package() and publish(), still with this test's fakes around them
    source.subprocess = FakeSubprocess
    source._opener = Refused()
    source.gh_api = fake_gh
    source.github_token = rel.github_token
    source.ROOT = tmp
    try:
        out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            folder, manifest = source.package(current, ["A note."], "owner/repo", None)
        finally:
            sys.stdout.close()
            sys.stdout = out
        versioned = os.path.join(folder, "Greenfields-%s.zip" % current)
        stable = os.path.join(folder, "Greenfields.zip")
        check("package: the stable zip is there", os.path.exists(stable))
        check("package: and it's the same bytes", os.path.exists(stable) and source.read_bytes(stable) == source.read_bytes(versioned))
        check("package: it passes the updater's own rules", not stopped(source.check_addon_zip, stable, current))
        with open(os.path.join(folder, "release.json"), encoding="utf-8") as f:
            flavors = [m["flavor"] for m in json.load(f)["releases"][0]["metadata"]]
        check("release.json: a Forever install and a retail-typed one both match the versioned zip", sorted(flavors) == ["forever", "mainline"], flavors)
        check("the manifest still names the versioned zip", manifest["url"].endswith("Greenfields-%s.zip" % current), manifest["url"])

        # --- publishing, with the network and git faked -----------------------------------
        del gh[:]
        del git_calls[:]
        st = {"token": "fake-token", "branch": "main", "tag": "v" + current, "tag_exists": False, "release": None}
        fake_staged = FakeSubprocess

        class StagedSubprocess(fake_staged):
            @staticmethod
            def run(cmd, **kw):
                if cmd[:3] == ["git", "diff", "--cached"]:
                    git_calls.append(list(cmd))
                    return Done("Greenfields/Greenfields.toc\n")
                return fake_run(cmd, **kw)

        source.subprocess = StagedSubprocess
        out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            source.publish(current, folder, ["A note."], "owner/repo", st, {"staged": False, "committed": False})
        finally:
            sys.stdout.close()
            sys.stdout = out
        uploads = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["name"][0] for m, u in gh if m == "POST" and "?name=" in u]
        check("publish: uploads the stable zip", "Greenfields.zip" in uploads, uploads)
        check("publish: and still the versioned one", "Greenfields-%s.zip" % current in uploads, uploads)
        check("publish: the manifest goes up last", uploads and uploads[-1] == "latest.json", uploads)
        check("publish: every file once", len(uploads) == len(set(uploads)) and len(uploads) == 6, uploads)
        order = [m for m, u in gh]
        check("publish: the release only goes live after the uploads", order and order[-1] == "PATCH", order)
        commit = next((c for c in git_calls if c[:2] == ["git", "commit"]), None)
        check("publish: it commits", commit is not None, git_calls)
        if commit:
            parts = [commit[i + 1] for i, x in enumerate(commit) if x == "-m"]
            check("commit: starts with the release line", parts[:1] == ["Release v" + current], parts)
            check("commit: ends with the attribution, in its own paragraph",
                  parts[-1:] == ["Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>"] and len(parts) == 2, parts)
        # --- origin moved while we were busy: the push gets refused ------------------------------
        pushes = []

        class RefusedPush(StagedSubprocess):
            @staticmethod
            def run(cmd, **kw):
                if cmd[:2] == ["git", "push"]:
                    pushes.append(list(cmd))
                    # what a real server does: without --atomic the branch fails and the tag still lands
                    if "--atomic" not in cmd:
                        remote.append(st["tag"])
                    r = Done()
                    r.returncode, r.stderr = 1, "! [rejected] main -> main (non-fast-forward)"
                    return r
                return StagedSubprocess.run(cmd, **kw)

        source.subprocess = RefusedPush
        del git_calls[:], gh[:], remote[:]
        st["tag"] = "v" + above
        said = io.StringIO()
        out, sys.stdout = sys.stdout, said
        try:
            source.publish(above, folder, ["A note."], "owner/repo", st, {"staged": False, "committed": False})
            refused = False
        except SystemExit:
            refused = True
        finally:
            sys.stdout = out
        check("push refused: the release stops", refused, said.getvalue())
        check("push refused: nothing's half up on origin", pushes and "--atomic" in pushes[0] and not remote, [pushes, remote])
        check("push refused: nothing goes to GitHub", not gh, gh)
        check("push refused: the local tag's taken back", ["git", "tag", "-d", st["tag"]] in git_calls, git_calls)
        check("push refused: it says what to do next", "Nothing was published" in said.getvalue() and "--rebuild --publish" in said.getvalue(), said.getvalue())
        check("push refused: and doing that gets through", not stopped(rel.preflight, above, "owner/repo", True), remote)
        source.subprocess = FakeSubprocess
        st["tag"] = "v" + current
        remote[:] = ["v" + current]
        # a half-finished release gets its stable zip replaced, not doubled
        del gh[:]
        st["release"] = {"id": 7, "upload_url": rel.UPLOADS + "repos/x/y/releases/7/assets{?name,label}",
                         "assets": [{"name": "Greenfields.zip", "id": 41}, {"name": "latest.json", "id": 42}]}
        st["tag_exists"] = True
        source.subprocess = FakeSubprocess
        out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            source.publish(current, folder, ["A note."], "owner/repo", st, {"staged": False, "committed": False})
        finally:
            sys.stdout.close()
            sys.stdout = out
        deleted = [u.rsplit("/", 1)[-1] for m, u in gh if m == "DELETE"]
        check("resuming replaces the stable zip", "41" in deleted and "42" in deleted, deleted)
        check("resuming pulls the manifest first", gh and gh[0][0] == "DELETE" and gh[0][1].endswith("/42"), gh[:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        subprocess.run, subprocess.Popen = real_run, real_popen
    check("nothing got past the fake to a real git", not real_calls, real_calls)

    # --- the docs say what the script does --------------------------------------------
    with open(os.path.join(ROOT, "docs", "RELEASING.md"), encoding="utf-8") as f:
        doc = f.read()
    check("RELEASING: never delete", "Never delete a release" in doc)
    check("RELEASING: no advice to delete one", "delete it on GitHub" not in doc)
    check("RELEASING: -Force is the rollback", "-Force" in doc)
    # What's new only shows so many notes per version, and anything past that never reaches a player
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
        unreleased = f.read().split("## Unreleased", 1)[1].split("\n## ", 1)[0]
    notes = [l for l in unreleased.splitlines() if l.startswith("- ")]
    check("CHANGELOG: the Unreleased notes all fit in What's new (merge some if not)", len(notes) <= rel.WHATS_NEW_NOTES, len(notes))
    sc["time"] = round(time.time() - t0, 1)


def scenario_upgrades(res):
    """The launch-week small upgrades: /gf install, the books, Your Mob and no repeat jokes. On their own
    clients. A failed check fails the run."""
    sc = res.scenario("upgrades")
    t0 = time.time()

    def check(name, ok, got=None):
        sc["checks"].append({"name": name, "ok": bool(ok), "got": got})
        if not ok:
            sc["status"] = "fail"
            sc["notes"].append(name)
            res.harness_failures.append("upgrades: %s (got %r)" % (name, got))

    sim = Sim(5, "upgrades")
    spencer, bazza, shazza, kev, trish = sim.clients[:5]
    kev.Game.SetGuild("Gooner Gang")
    trish.Game.SetGuild("Greenfields", True)   # a guild name that's slow to turn up, so the gate stays open
    bazza.Game.SetLevel(14)                    # before login: the level the books start watching from
    for c in sim.clients:
        sim.login(c)
    sim.advance(120)

    def slash(c, msg):
        c.lua("SlashCmdList.GREENFIELDS(...)", msg)
        sim.advance(0.2)

    def sent(c):
        return c.eval_json("Greenfields.Comm.stats.sent or 0")

    def modal_up(c):
        return c.eval_json("GreenfieldsModal ~= nil and GreenfieldsModal:IsShown() and true or false")

    def modal_text(c):
        return str(c.eval_json("GreenfieldsModal.dialog.edit:GetText()"))

    def errors(c):
        rep = collect_client_report(c)
        return rep["errors"] + rep["addonErrors"]

    def rescan(c):
        c.fire("GUILD_ROSTER_UPDATE", False)
        sim.advance(1)

    # --- /gf install ------------------------------------------------------------------
    with open(os.path.join(ROOT, "tools", "release_config.json"), encoding="utf-8") as f:
        repo = json.load(f)["repo"]
    base = "https://github.com/%s/releases/latest/download/" % repo
    before = sent(spencer)
    slash(spencer, "install")
    check("install: the box opens", modal_up(spencer))
    post = modal_text(spencer) if modal_up(spencer) else ""
    check("install: the addon link matches the repo release.py publishes to", base + "Greenfields.zip" in post, post)
    check("install: so does the updater's", base + "GreenfieldsUpdater.zip" in post, post)
    check("install: the installer comes first", base + "GreenfieldsSetup.msi" in post
          and post.find("GreenfieldsSetup.msi") < post.find("GreenfieldsUpdater.zip"), post)
    check("install: it tells a Mac what to do", "_forever_/Interface/AddOns" in post, post)
    check("install: nothing WoW would read as a code", "|" not in post, post)
    check("install: nothing goes out", sent(spencer) == before, sent(spencer) - before)
    spencer.lua("GreenfieldsModal:Hide()")
    before = sent(kev)
    check("install: this character really is shut", kev.eval_json("Greenfields.gateShut") is True)
    slash(kev, "install")
    check("install: open with the gate shut", modal_up(kev) and base + "Greenfields.zip" in modal_text(kev))
    check("install: not the gate instead", not kev.eval_json("GreenfieldsGate ~= nil and GreenfieldsGate:IsShown() and true or false"))
    check("install: a shut gate sends nothing either", sent(kev) == before, sent(kev) - before)
    kev.lua("GreenfieldsModal:Hide()")
    ui = spencer.UI
    box = ui.CopyBox
    ui.CopyBox = spencer.rt.eval("function() error('box is broken') end")
    prints = len(spencer.jsonv(spencer.MOCK.printLog))
    slash(spencer, "install")
    ui.CopyBox = box
    printed = [str(l) for l in spencer.jsonv(spencer.MOCK.printLog)[prints:]]
    check("install: a broken box still gets the link out", any(base + "Greenfields.zip" in l for l in printed), printed)
    steps = spencer.eval_json("(function() local UI = Greenfields.UI local o, got = UI.Modal UI.Modal = function(_, opts) got = opts end "
                              "Greenfields.Update:ShowHowTo() UI.Modal = o local out = {} for _, b in ipairs(got.blocks) do out[#out + 1] = b.text end return out end)()")
    how = " ".join(str(s) for s in steps)
    check("how-to: manual steps a Mac can use", "/gf install" in how and "_forever_/Interface/AddOns" in how, how)
    with open(os.path.join(ADDON_DIR, "README.md"), encoding="utf-8") as f:
        readme = f.read()
    check("README: the same steps", base + "Greenfields.zip" in readme and "_forever_/Interface/AddOns" in readme)
    check("README: lists the command", "`/gf install`" in readme)

    # --- words that have to stay true ---------------------------------------------------
    unnamed = spencer.eval_json("(function() local out = {} for kind, list in pairs(Greenfields.Flavor.deaths) do for _, l in ipairs(list) do "
                                "if not l:find('{name}', 1, true) then out[#out + 1] = kind .. ': ' .. l end end end return out end)()") or []
    check("roasts: every death line has a {name}, or /gf roast never shows it", not unnamed, unnamed)
    signs = spencer.eval_json("(function() local out = {} for kind, m in pairs(Greenfields.Feed.KINDS) do if m.toast then out[#out + 1] = kind end end "
                              "table.sort(out) return out end)()")
    check("toasts: the setting's list of what pops a sign is still the true one", signs == ["badge", "bounty", "join", "kill", "level", "prof"], signs)

    # --- the books: dings -------------------------------------------------------------
    def dings(c):
        return c.eval_json("(function() local out = {} for l, t in pairs(Greenfields.cdb.books.dings) do out[tostring(l)] = t end return out end)()")

    def now(c):
        return c.eval_json("Greenfields.API.ServerTime()")

    floor_row = bazza.eval_json("Greenfields.cdb.books.floor")
    check("books: login notes the level we started watching from", floor_row.get("l") == 14 and floor_row.get("t", 0) > 0, floor_row)
    check("books: no invented history", dings(bazza) == {}, dings(bazza))
    t = now(bazza)
    prints = len(bazza.jsonv(bazza.MOCK.printLog))
    bazza.Game.SetLevel(15)
    sim.advance(5)
    check("books: a ding is stamped", dings(bazza).get("15") == t, dings(bazza))
    printed = [str(l) for l in bazza.jsonv(bazza.MOCK.printLog)[prints:]]
    check("books: and nothing's said about it", not printed, printed)
    bazza.fire("PLAYER_LEVEL_UP", 15)
    sim.advance(1)
    check("books: the first time stays", dings(bazza).get("15") == t, dings(bazza))
    t = now(bazza)
    bazza.Game.SetLevel(16, True)
    check("books: a secret level waits for the client to say", "16" not in dings(bazza), dings(bazza))
    sim.advance(5)
    check("books: a secret level's stamped with the moment it happened", dings(bazza).get("16") == t, dings(bazza))
    for odd in (500, 0, 1, -3, 20.5):
        bazza.fire("PLAYER_LEVEL_UP", odd)
    sim.advance(1)
    check("books: nonsense levels aren't rows", sorted(dings(bazza)) == ["15", "16"], dings(bazza))
    check("books: floor doesn't move", bazza.eval_json("Greenfields.cdb.books.floor.l") == 14)
    for lvl in range(2, 110):
        bazza.fire("PLAYER_LEVEL_UP", lvl)
    sim.advance(1)
    check("books: rows are capped", len(dings(bazza)) <= 100 and len(dings(bazza)) >= 59, len(dings(bazza)))
    size = len(bazza.rt.eval("function(M) local s = M.SerializeSV('books', Greenfields.cdb.books) return s end")(bazza.MOCK))
    check("books: a full set of dings stays small", size < 4000, size)
    # a shut gate keeps counting, since dings from before the charter go in are the ones you can't get back
    t = now(kev)
    kev.Game.SetLevel(61)
    sim.advance(1)
    check("books: a ding counts with the gate shut", dings(kev).get("61") == t, dings(kev))
    # junk saved data
    shazza.lua("Greenfields.cdb.books = 'junk'")
    shazza.Game.SetLevel(61)
    sim.advance(1)
    check("books: junk saved data starts over", "61" in dings(shazza), shazza.eval_json("Greenfields.cdb.books"))
    shazza.lua("Greenfields.cdb.books = { dings = 7 }")
    shazza.fire("PLAYER_LEVEL_UP", 62)
    sim.advance(1)
    check("books: junk rows too", "62" in dings(shazza), shazza.eval_json("Greenfields.cdb.books"))

    # --- the books: first seen --------------------------------------------------------
    def seen(c):
        return c.eval_json("(Greenfields.gdb['local'].books or {}).seen or {}")

    def all_seen(c):
        return c.eval_json("(function() local n = 0 for k, g in pairs(GreenfieldsDB.guilds) do "
                           "if type(g['local']) == 'table' and g['local'].books then n = n + 1 end end return n end)()")

    def roster_names(c):
        return [str(n) for n in c.eval_json("(function() local out = {} for _, m in pairs(Greenfields.Roster:All()) do out[#out + 1] = m.name end return out end)()")]

    names = roster_names(spencer)
    got = seen(spencer)
    check("seen: everyone on the roster's noted", names and all(n in got for n in names), [n for n in names if n not in got])
    check("seen: by full name", "Spencer Greenfield" in got, sorted(got)[:3])
    stamped = got.get("Davo Greenfield")
    sim.advance(100)
    rescan(spencer)
    check("seen: the first time stays", seen(spencer).get("Davo Greenfield") == stamped, seen(spencer).get("Davo Greenfield"))
    check("seen: says when the note started", spencer.eval_json("Greenfields.gdb['local'].books.since") == stamped)
    check("seen: another guild's roster isn't written down", all_seen(kev) == 0, kev.eval_json("GreenfieldsDB.guilds"))
    # a name we can't read yet: the gate's open, but it isn't known to be our roster
    check("seen: the slow name really has the gate open", trish.eval_json("Greenfields.gateShut") in (False, None), trish.eval_json("Greenfields.gateShut"))
    rescan(trish)
    check("seen: nothing noted till the guild's name is known", all_seen(trish) == 0, trish.eval_json("GreenfieldsDB.guilds"))
    trish.Game.SetGuild("Greenfields")
    trish.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(35)
    rescan(trish)
    check("seen: noted once it is", "Spencer Greenfield" in seen(trish) and all_seen(trish) == 1, all_seen(trish))
    # mid guild change: the partition in use is still the last guild's, so its note can't take this roster
    trish.lua("Greenfields.DB:UseGuild('Stale|Alliance') Greenfields:Fire('GF_ROSTER_UPDATED')")
    check("seen: never into another guild's partition",
          not trish.eval_json("GreenfieldsDB.guilds['Stale|Alliance']['local'].books"), trish.eval_json("GreenfieldsDB.guilds['Stale|Alliance']['local']"))
    trish.lua("Greenfields.DB:UseGuild(Greenfields.DB:GuildKey())")
    # no join events: five at once is a swing the roster won't call joins
    joined = spencer.eval_json("(function() local n = 0 Greenfields:On('GF_MEMBER_JOINED', function() n = n + 1 end) "
                               "Greenfields.harnessJoins = function() return n end return n end)()")
    for i in range(5):
        spencer.Game.AddMember("Recruit%d" % i, "Greenfield", 4, True)
    rescan(spencer)
    check("seen: the roster called none of those joins", spencer.eval_json("Greenfields.harnessJoins()") == joined)
    check("seen: a big swing's still noted", all("Recruit%d Greenfield" % i in seen(spencer) for i in range(5)), len(seen(spencer)))
    # namesakes share a row, and each still gets noted
    spencer.Game.AddMember("Davo", "Larrikin", 4, True)
    rescan(spencer)
    got = seen(spencer)
    check("seen: a namesake gets their own note", "Davo Larrikin" in got and "Davo Greenfield" in got, sorted(got)[:6])
    check("seen: and the first one's time stays", got.get("Davo Greenfield") == stamped, got.get("Davo Greenfield"))
    spencer.lua("local l = Greenfields.gdb['local'].books l.seen, l.count = {}, 0")
    rescan(spencer)
    got = seen(spencer)
    check("seen: a roster that already has both notes both", "Davo Larrikin" in got and "Davo Greenfield" in got, sorted(got)[:6])
    spencer.Game.RemoveMember("Davo", "Larrikin")
    rescan(spencer)
    # the lock: a test gate writes nothing, and it catches up when it opens
    slash(spencer, "gate test")
    spencer.Game.AddMember("Lockedout", "Greenfield", 4, True)
    rescan(spencer)
    check("seen: nothing while the gate's shut", "Lockedout Greenfield" not in seen(spencer))
    slash(spencer, "gate test")
    rescan(spencer)
    check("seen: caught up when it opens", "Lockedout Greenfield" in seen(spencer))
    # the cap
    spencer.lua("Greenfields.gdb['local'].books.count = 1000")
    spencer.Game.AddMember("Overflow", "Greenfield", 4, True)
    rescan(spencer)
    check("seen: capped", "Overflow Greenfield" not in seen(spencer))
    spencer.lua("Greenfields.gdb['local'].books.count = 'junk'; Greenfields.gdb['local'].books.seen = 'junk'")
    rescan(spencer)
    check("seen: junk saved data starts over", "Overflow Greenfield" in seen(spencer), len(seen(spencer)))
    # someone leaves a guild we don't write down and joins ours: the note starts then, under ours
    kev.Game.SetGuild("Greenfields")
    kev.fire("PLAYER_GUILD_UPDATE", "player")
    sim.advance(40)
    rescan(kev)
    check("seen: joining the guild opens the gate", kev.eval_json("Greenfields.gateShut") is False)
    check("seen: starts in our partition", "Spencer Greenfield" in seen(kev) and str(kev.eval_json("Greenfields.gdbKey")).startswith("Greenfields|"),
          kev.eval_json("Greenfields.gdbKey"))
    check("seen: and only there", all_seen(kev) == 1, all_seen(kev))
    # nobody else hears about any of it
    src = open(os.path.join(ADDON_DIR, "Core", "Books.lua"), encoding="utf-8").read()
    code = re.sub(r"--\[\[.*?\]\]|--[^\n]*", "", src, flags=re.S)
    for word in ("Comm", "Store", "Feed", "Print", "Toast", "UI", "SendAddon", "SendChat"):
        check("books: no %s in the code, so nothing's sent or shown" % word, not re.search(r"\b%s\b" % word, code))
    # it all comes back after a reload
    before_dings, before_seen = dings(bazza), seen(spencer)
    back = reload_client(sim, res, bazza, report=False)
    bazza = sim.by_name[back["client"]]
    sim.advance(10)
    check("books: dings survive a reload", dings(bazza) == before_dings, dings(bazza))
    check("books: the floor too", bazza.eval_json("Greenfields.cdb.books.floor.l") == 14)
    back = reload_client(sim, res, spencer, report=False)
    spencer = sim.by_name[back["client"]]
    sim.advance(10)
    got = seen(spencer)
    check("seen: survives a reload", got.get("Davo Greenfield") == before_seen.get("Davo Greenfield") and len(got) >= len(before_seen) - 8, len(got))
    sim.advance(60)

    # --- Your Mob ---------------------------------------------------------------------
    home = "Greenfields.UI.pages.home.frame"

    def who(c):
        c.fire("GUILD_ROSTER_UPDATE", False)
        sim.advance(1)
        c.lua("Greenfields.UI:OpenMain('home')")
        c.lua("Greenfields.UI:ShowPage('home')")
        sim.advance(0.5)
        return [str(k) for k in c.eval_json("(function() local out = {} for _, p in ipairs(%s.people.cells) do if p:IsShown() and p.key then out[#out + 1] = p.key end end return out end)()" % home)]

    m = spencer
    m.Game.SetLevel(14)
    m.Game.SetZone("Elwynn Forest")
    field = m.Game.SetMemberField
    for name, level, zone in (("Tazza", 16, "Elwynn Forest"), ("Jono", 12, "Duskwood"), ("Noddy", 10, "Dun Morogh"),
                              ("Davo", 60, "Elwynn Forest"), ("Jacko", 52, "Feralas"), ("Macca", 19, "Tanaris"),
                              ("Stevo", 15, "Elwynn Forest")):
        field(name, "level", level)
        field(name, "zone", zone)
    field("Stevo", "onApp", True)      # at your level and in your zone on paper, but on the phone
    order = who(m)
    # the sim's other clients and the rest of the 60s are behind these
    want = ["Tazza", "Jono", "Noddy", "Macca", "Davo", "Jacko"]
    check("mob: near your level, then your zone, then closest", order[:6] == want, order)
    check("mob: covers mates without the addon", "Noddy" in order[:3] and not m.eval_json("Greenfields.Comm and Greenfields.Comm.Peers and Greenfields.Comm:Peers()['Noddy'] and true or false"), order[:3])
    check("mob: someone on the app goes last", order[-1] == "Stevo" or "Stevo" not in order, order)
    check("mob: you're not on your own list", "Spencer" not in order, order)
    # a bare-handed fight: levels and zones go secret, and the list holds still
    m.Game.SetSecret("rosterfields", True)
    held = who(m)
    check("mob: secret levels and zones don't reshuffle it", held == order, held)
    check("mob: and they really were secret", m.eval_json("Greenfields.Roster:Get('Tazza').level") == 0, m.eval_json("Greenfields.Roster:Get('Tazza').level"))
    tip = m.eval_json("(function() local p = %s.people.cells[1] p:GetScript('OnEnter')(p) p:GetScript('OnLeave')(p) return 1 end)()" % home)
    check("mob: the tooltip copes", tip == 1, tip)
    m.Game.SetSecret("rosterfields", False)
    # someone who's never seen a level or a zone: no errors, and a sensible order
    sh = shazza
    sh.Game.SetSecret("rosterfields", True)
    sh.lua("Greenfields.UI:OpenMain('home')")
    blind = who(sh)
    check("mob: nothing known still lists people", len(blind) > 3, blind)
    sh.Game.SetSecret("rosterfields", False)
    # your own level hidden: your zone still sorts it
    k = kev
    field2 = k.Game.SetMemberField
    k.Game.SetZone("Wetlands")
    field2("Gazza", "zone", "Wetlands")
    k.rt.eval("function(M) local real = UnitLevel UnitLevel = function(u) if u == 'player' then return M.Secret(14) end return real(u) end end")(k.MOCK)
    hidden = who(k)
    check("mob: your own level hidden, your zone still counts", hidden[:1] == ["Gazza"], hidden[:3])
    # the menu
    cell = "(function() for _, p in ipairs(%s.people.cells) do if p.key == 'Noddy' then return p end end end)()" % home
    m.lua("local p = %s p:GetScript('OnClick')(p, 'RightButton')" % cell)
    sim.advance(0.1)
    items = [str(i) for i in m.eval_json("(function() local out = {} for _, it in ipairs(GreenfieldsMenu.items) do out[#out + 1] = it.text end return out end)()")]
    check("mob: right-click opens the menu", m.eval_json("GreenfieldsMenu:IsShown() and true or false"))
    check("mob: with the whole lot on it", any("Invite" in i for i in items) and any("Whisper" == i for i in items) and any("profile" in i for i in items), items)
    before = len(sim.invites)
    m.lua_hw("for _, it in ipairs(GreenfieldsMenu.items) do if it.text == 'Invite to group' then it.func(it) end end")
    sim.advance(0.5)
    check("mob: invite reaches a mate without the addon, by full name",
          [i["target"] for i in sim.invites[before:]] == ["Noddy Greenfield"], sim.invites[before:])
    m.lua("Greenfields.UI:CloseMenu()")
    m.lua("local p = %s p:GetScript('OnClick')(p, 'LeftButton')" % cell)
    sim.advance(0.1)
    check("mob: left-click still goes to the file, no menu", not m.eval_json("GreenfieldsMenu:IsShown() and true or false"))
    m.lua("Greenfields.UI:ShowPage('home')")
    sim.advance(0.1)

    # --- no repeat jokes --------------------------------------------------------------
    j = bazza
    pick = j.rt.eval("function(list, seed) return Greenfields.Util.Pick(list, seed) end")
    table = j.rt.eval("function(...) return { ... } end")
    lines = ["Joke number %d, which goes on a bit." % i for i in range(1, 8)]
    pile = table(*lines)
    picks = [pick(pile) for _ in range(7 * 40)]
    rounds = [picks[i:i + 7] for i in range(0, len(picks), 7)]
    check("jokes: the whole pile before a repeat", all(sorted(r) == sorted(lines) for r in rounds), rounds[0])
    check("jokes: no same line twice over the join", all(a != b for a, b in zip(picks, picks[1:])))
    check("jokes: each round's in a different order", len({tuple(r) for r in rounds}) > 30, len({tuple(r) for r in rounds}))
    check("jokes: not always the same one first", len({r[0] for r in rounds}) >= 4, len({r[0] for r in rounds}))
    two = table("One of two, mate.", "Two of two, mate.")
    got = [pick(two) for _ in range(40)]
    check("jokes: a pile of two just takes turns", all(a != b for a, b in zip(got, got[1:])), got[:6])
    check("jokes: a pile of one", pick(table("Only joke in town.")) == "Only joke in town.")
    check("jokes: an empty pile's nil", pick(table()) is None and pick(None) is None)
    # the seeded form is arithmetic, and leaves the piles alone
    size = j.eval_json("Greenfields.Util.Count(GreenfieldsDB.piles)")
    place = [j.eval_json("(function() local v = 0 for k, p in pairs(GreenfieldsDB.piles) do v = v + (p.at or 0) + (p.seed or 0) end return v end)()")]
    ok = True
    for seed in list(range(0, 50)) + [3.7, 1000000, 20261104]:
        want = lines[int(seed) % 7]
        ok = ok and pick(pile, seed) == want and pick(pile, seed) == want
    check("jokes: seeded stays predictable", ok)
    fresh_seeded = pick(table("Seeded one.", "Seeded two.", "Seeded three."), 1)
    check("jokes: seeded from a list it's never seen", fresh_seeded == "Seeded two.", fresh_seeded)
    check("jokes: seeded leaves no pile behind", j.eval_json("Greenfields.Util.Count(GreenfieldsDB.piles)") == size)
    place.append(j.eval_json("(function() local v = 0 for k, p in pairs(GreenfieldsDB.piles) do v = v + (p.at or 0) + (p.seed or 0) end return v end)()"))
    check("jokes: seeded doesn't move anyone's place", place[0] == place[1], place)
    # the same lines in a new table are the same pile
    a = [pick(table(*lines)) for _ in range(7)]
    check("jokes: a rebuilt list keeps its place", sorted(a) == sorted(lines), a)
    # lists of tables get through their pile, for the session
    verdicts = j.rt.eval("function() return { {1, 'a'}, {2, 'b'}, {3, 'c'}, {4, 'd'} } end")()
    got = [pick(verdicts)[1] for _ in range(4)]
    check("jokes: a list of tables too", sorted(got) == [1, 2, 3, 4], got)
    # across a reload, which is where the login greeting lives
    r = table(*["Reload joke %d." % i for i in range(1, 8)])
    first = [pick(r) for _ in range(3)]
    back = reload_client(sim, res, j, report=False)
    j = sim.by_name[back["client"]]
    sim.advance(5)
    pick = j.rt.eval("function(list, seed) return Greenfields.Util.Pick(list, seed) end")
    table = j.rt.eval("function(...) return { ... } end")
    rest = [pick(table(*["Reload joke %d." % i for i in range(1, 8)])) for _ in range(4)]
    check("jokes: a reload doesn't start the pile again", sorted(first + rest) == sorted("Reload joke %d." % i for i in range(1, 8)), (first, rest))
    # before the saved data's up, and with junk in it
    j.lua("local db = Greenfields.db Greenfields.db = nil Greenfields.harnessDb = db")
    early = table("Early one.", "Early two.", "Early three.")
    got = [pick(early) for _ in range(3)]
    j.lua("Greenfields.db = Greenfields.harnessDb Greenfields.harnessDb = nil")
    check("jokes: works before the saved data's up", sorted(got) == ["Early one.", "Early three.", "Early two."], got)
    for junk in ("'junk'", "{ ['3:Junk one.'] = 'junk' }"):
        j.lua("GreenfieldsDB.piles = %s" % junk)
        got = pick(table("Junk one.", "Junk two.", "Junk three."))
        check("jokes: junk saved piles: " + junk, got in ("Junk one.", "Junk two.", "Junk three."), got)
    for junk in ("seed = 1.5, at = 1", "seed = 77, at = 0.5"):
        j.lua("GreenfieldsDB.piles = { ['3:Bad one.'] = { %s } }" % junk)
        got = [pick(table("Bad one.", "Bad two.", "Bad three.")) or "nil" for _ in range(3)]
        check("jokes: junk numbers in a pile: " + junk, sorted(got) == ["Bad one.", "Bad three.", "Bad two."], got)
    j.lua("GreenfieldsDB.piles = { ['3:Far one.'] = { seed = 77, at = 900 } }")
    check("jokes: a place past the end starts over", pick(table("Far one.", "Far two.", "Far three.")) is not None)
    # old piles don't pile up
    for i in range(100):
        pick(table("Old pile %d." % i, "Other line."))
    check("jokes: saved piles are capped", j.eval_json("Greenfields.Util.Count(GreenfieldsDB.piles)") <= 64, j.eval_json("Greenfields.Util.Count(GreenfieldsDB.piles)"))

    # the Watch's single-line reports each have a few, and they go through the same pile
    def feed(c, kind):
        return [str(e["text"]) for e in c.eval_json("Greenfields.Feed:Recent(200)") if e["kind"] == kind]

    def lootline(c, item, quality):
        c.MOCK.AddItem(item, "Hot Thing %d" % item, quality, 60, 60, "Armor", "Cloth", 1, "INVTYPE_CLOAK", 133762, 9000, 4, 1, 2, None)
        link = c.MOCK.ItemLink(item)
        c.Game.DeliverChat("CHAT_MSG_LOOT", "You receive loot: %s." % link, c.name)
        sim.advance(1)

    def strip(line):
        return re.sub(r"\|c\w{8}|\|r|\|H[^|]*\|h|\|h", "", line)

    for i in range(4):
        lootline(j, 299100 + i, 4)
    sim.advance(10)
    lines_seen = feed(j, "loot")
    check("watch: epics come in variants", len(lines_seen) == 4 and len({re.sub(r"\[.*?\]", "", strip(l)) for l in lines_seen}) == 4, lines_seen)
    for i in range(3):
        lootline(j, 299200 + i, 5)
    sim.advance(10)
    legends = [l for l in feed(j, "loot") if "LEGENDARY" in l]
    check("watch: legendaries come in variants", len(legends) == 3 and len({re.sub(r"\[.*?\]", "", strip(l)) for l in legends}) == 3, legends)
    # joins and leaves, from whoever's announcing them (the first officer by name, here)
    g = j
    feed_start = {kind: len(feed(g, kind)) for kind in ("join", "leave")}
    for i in range(3):
        g.Game.AddMember("Newbie%d" % i, "Greenfield", 4, True)
        rescan(g)
        sim.advance(60)
    joins = feed(g, "join")
    check("watch: joins come in variants", len(joins) - feed_start["join"] == 3 and len({re.sub(r"Newbie\d", "", strip(l)) for l in joins[:3]}) == 3, joins[:3])
    for i in range(3):
        g.Game.RemoveMember("Newbie%d" % i, "Greenfield")
        rescan(g)
        sim.advance(60)
    leaves = feed(g, "leave")
    check("watch: leaves too", len(leaves) - feed_start["leave"] == 3 and len({re.sub(r"Newbie\d", "", strip(l)) for l in leaves[:3]}) == 3, leaves[:3])
    src = open(os.path.join(ADDON_DIR, "Modules", "Feed.lua"), encoding="utf-8").read()
    for name, mention in (("EPIC_LINES", "{item}"), ("LEGENDARY_LINES", "{item}"), ("JOIN_LINES", "{name}"), ("LEAVE_LINES", "{name}")):
        block = re.search(r"local %s = \{(.*?)\n\}" % name, src, re.S)
        rows = re.findall(r'^\s*"(.*)",\s*$', block.group(1), re.M) if block else []
        check("watch: %s has a few" % name, len(rows) >= 3, len(rows))
        check("watch: %s all name the thing" % name, all(mention in r and "{name}" in r for r in rows), rows)
        check("watch: %s is short" % name, all(len(r) <= 110 for r in rows), [len(r) for r in rows])
        check("watch: %s leaves the old gags out" % name, not re.search(r"(?i)bin chicken|snag|bunnings|drop bear", " ".join(rows)), rows)
    for c in sim.clients:
        check("no Lua errors on " + c.name, not errors(c), errors(c))
        taint = collect_client_report(c)["taint"]
        check("no secret value misused on " + c.name, not taint, taint)
    sc["time"] = round(time.time() - t0, 1)
    return sim


def scenario_misc(sim, res):
    sc = res.scenario("misc")
    t0 = time.time()
    clients = sim.online_clients()
    a = clients[0]
    b = clients[1] if len(clients) > 1 else clients[0]
    for c in clients:
        c.set_scenario("misc")
    # duel
    a.fire("DUEL_REQUESTED", b.name)
    sim.advance(2)
    for c in (a, b):
        c.Game.SystemMessage("%s has defeated %s in a duel" % (a.name, b.name))
        c.fire("DUEL_FINISHED")
    sim.advance(2)
    # AFK flag, falling, swimming, mirror timers, honor, party kill
    a.Game.SetFlag("afk", True)
    a.Game.SystemMessage("You are now AFK: Away from Keyboard")
    sim.advance(5)
    a.Game.SetFlag("afk", False)
    a.Game.SystemMessage("You are no longer AFK.")
    b.fire("MIRROR_TIMER_START", "BREATH", 30000, 60000, -1, False, "Breath")
    sim.advance(2)
    b.fire("MIRROR_TIMER_STOP", "BREATH")
    a.Game.DeliverChat("CHAT_MSG_COMBAT_HONOR_GAIN", "Gazrog dies, honorable kill Rank: Grunt (Estimated Honor Points: 42)", "")
    a.fire("PLAYER_PVP_KILLS_CHANGED")
    a.fire("PARTY_KILL", a.MOCK.world.byName[a.name].guid, "Creature-0-4170-0-12-1748-0000ABCDEF")
    sim.advance(1)
    # fishing loot
    b.Game.OpenLoot(b.rt.execute("return " + to_lua([{"kind": "item", "id": 2589, "count": 2}])),
                    b.rt.execute("return " + to_lua({"fishing": True})))
    sim.advance(1)
    b.lua("LootSlot(1)")
    sim.advance(1)
    b.Game.CloseLoot()
    # falling death
    a.Game.SetFlag("falling", True)
    sim.advance(1)
    a.Game.Die()
    a.Game.SetFlag("falling", False)
    sim.advance(2)
    a.Game.Release()
    sim.advance(1)
    a.Game.Resurrect()
    sim.advance(2)
    # drunk / emote / jump hooks
    a.Game.SystemMessage("You feel tipsy.  Whee!")
    a.MOCK.HardwareCall("DoEmote", a.G.DoEmote, "DANCE")
    a.MOCK.HardwareCall("JumpOrAscendStart", a.G.JumpOrAscendStart)
    sim.advance(1)
    # slash commands
    gf = a.GF
    slash = gf.slash if gf is not None else None
    cmds = []
    if slash is not None:
        cmds = sorted(u8(k) for k in slash.keys())
    handler = a.G.SlashCmdList.GREENFIELDS if a.G.SlashCmdList is not None else None
    ran = []
    # every registered /gf command bare, plus a few with arguments (typed in chat = hardware event)
    extra = ["show loot", "show tradies", "main Spencer", "main", "sr 12345", "help", "bogus-command"]
    for cmd in [""] + cmds + extra:
        if handler is not None:
            a.MOCK.HardwareCall("/gf " + cmd, handler, cmd, a.G.DEFAULT_CHAT_FRAME.editBox)
            ran.append(cmd)
            sim.advance(0.2)
            a.MOCK.HideSpecials(None)
    sc["slash"] = ran
    # compartment + minimap + settings
    for fname, args in (("Greenfields_OnCompartmentClick", (ADDON, "LeftButton")),
                        ("Greenfields_OnCompartmentEnter", (ADDON, a.G.Minimap)),
                        ("Greenfields_OnCompartmentLeave", (ADDON,)),
                        ("Greenfields_OnCompartmentClick", (ADDON, "RightButton"))):
        fn = a.G[fname]
        if fn is None:
            sc["notes"].append("TOC names %s but the global is missing" % fname)
            continue
        a.MOCK.HardwareCall(fname, fn, *args)
        sim.advance(0.3)
    a.MOCK.HideSpecials(None)
    mb = a.G.GreenfieldsMinimapButton
    if mb is not None:
        a.Game.CursorTo(mb)
        a.MOCK.UserEnter(mb)
        a.MOCK.UserLeave(mb)
        a.MOCK.UserClick(mb, "LeftButton")
        sim.advance(0.3)
        a.MOCK.UserClick(mb, "RightButton")
        sim.advance(0.3)
        a.MOCK.HideSpecials(None)
        # drag around the minimap
        a.MOCK.RunScript(mb, "OnDragStart", "LeftButton")
        for (x, y) in ((1800, 900), (1700, 1000), (1650, 950)):
            a.Game.SetCursor(x, y)
            sim.tick()
        a.MOCK.RunScript(mb, "OnDragStop")
    else:
        sc["notes"].append("no GreenfieldsMinimapButton")
    cats = a.MOCK.settingsCategories
    if len(cats) > 0:
        cat = cats[1]
        a.MOCK.HardwareCall("Settings.OpenToCategory", a.G.Settings.OpenToCategory, cat.GetID(cat))
        sim.advance(0.5)
        sp = a.G.SettingsPanel
        if sp is not None:
            boxes = a.MOCK.CollectVisible(sp, "Button,CheckButton")
            for i in range(1, len(boxes) + 1):
                if a.MOCK.IsVisible(boxes[i]):
                    a.MOCK.UserClick(boxes[i], "LeftButton")
                    sim.tick()
                    a.MOCK.HideSpecials(MAIN_FRAME)
            sp.Hide(sp)
    else:
        sc["notes"].append("no Settings category registered")
    # item tooltips (TooltipDataProcessor post-calls) and unit tooltips
    tt = a.G.GameTooltip
    for item in (281001, 279981, 14342):
        tt.SetOwner(tt, a.G.UIParent, "ANCHOR_CURSOR")
        a.MOCK.HarnessCall("SetItemByID", tt.SetItemByID, tt, item)
        tt.Show(tt)
        sim.tick()
        tt.Hide(tt)
    tt.SetOwner(tt, a.G.UIParent, "ANCHOR_CURSOR")
    a.MOCK.HarnessCall("SetUnit", tt.SetUnit, tt, "player")
    tt.Show(tt)
    tt.Hide(tt)
    # combat lockdown while the window is open, then a chat lockdown period
    ui = a.UI
    a.call("OpenMain", ui.OpenMain, ui, "home")
    a.Game.SetCombat(True)
    sim.advance(2)
    a.call("ToggleMain", ui.ToggleMain, ui)
    a.call("ToggleMain", ui.ToggleMain, ui)
    a.Game.SetCombat(False)
    a.Game.SetChatLockdown(True)
    sim.advance(5)
    a.Game.SetChatLockdown(False)
    a.call("ToggleMain", ui.ToggleMain, ui)
    sim.advance(5)
    # a client logs out and back in (SavedVariables round trip)
    sc["reload"] = reload_client(sim, res, clients[-1])
    sc["time"] = round(time.time() - t0, 1)


SELFTEST_SRC = r'''
local ADDON, GF = ...
local f = CreateFrame("Button", nil, UIParent)
f:SetSize(40, 20)
f:SetPoint("CENTER")
f:SetScript("OnClick", function() local t = nil; return t.boom end)              -- handler error
GF:Safe("selftest", function() error("selftest boom") end)                       -- GF:Safe-captured error
local _ = UndefinedSelfTestGlobal                                                -- undefined global read
SelfTestLeak = 1                                                                 -- global leak
pcall(f.RegisterEvent, f, "NOT_A_REAL_EVENT")                                    -- unknown event
pcall(f.RegisterEvent, f, "COMBAT_LOG_EVENT_UNFILTERED")                         -- restricted event
local ok1 = pcall(UnitName)                                                      -- C API type check
local ok2 = pcall(function() f:SetBackdrop({}) end)                             -- method absent without BackdropTemplate
local fs = f:CreateFontString(nil, "OVERLAY")
local ok3 = pcall(fs.SetText, fs, "no font")                                     -- SetText before SetFont
local tex = f:CreateTexture()
tex:SetTexture("Interface\\AddOns\\Greenfields\\Media\\does_not_exist")          -- missing addon media
local label = f:CreateFontString(nil, "OVERLAY")
label:SetFont("Fonts\\FRIZQT__.TTF", 12)
label:SetPoint("TOPLEFT", f, "BOTTOMLEFT", 0, -4)
label:SetPoint("RIGHT", f, "RIGHT")                                              -- inverted rect
label:SetText("x")
GF._selftest = { ok1 = ok1, ok2 = ok2, ok3 = ok3, button = f }
'''


def scenario_selftest(res):
    """Proves the detectors work: loads deliberately broken addon code into a fresh client
    and checks that every problem category is reported."""
    sc = res.scenario("selftest")
    sim = Sim(1, "selftest")
    c = sim.clients[0]
    sim.boot(stagger=0, settle=5)
    c.set_scenario("selftest")
    secret_probe = ("local s = MOCK_SECRET; local ok = pcall(function() return s .. 'x' end); "
                    "local ok2 = pcall(string.find, s, 'a'); return ok, ok2")
    c.MOCK.LoadAddonFile(SELFTEST_SRC, "@Greenfields/__selftest__.lua", ADDON, c.ns)
    st = c.G.Greenfields._selftest
    c.MOCK.UserClick(st.button, "LeftButton")
    c.MOCK.CheckLayout()
    c.G.MOCK_SECRET = c.MOCK.Secret("Bazza")
    taint_before = len(c.MOCK.taint)
    c.MOCK.LoadAddonFile(secret_probe.replace("return ok, ok2", "GF_SECRET_RESULT = { ok, ok2 }"),
                         "@Greenfields/__selftest_secret__.lua", ADDON, c.ns)
    sim.advance(1)
    rep = collect_client_report(c)
    checks = {
        "handler error caught with traceback": any("selftest" in (e.get("label") or "") or "__selftest__" in (e.get("msg") or "") for e in rep["errors"]),
        "GF:Safe error captured": any("selftest boom" in (e.get("err") or "") for e in rep["addonErrors"]),
        "undefined global read": any(g["name"] == "UndefinedSelfTestGlobal" for g in rep["globalReads"]),
        "global leak": any(g["name"] == "SelfTestLeak" for g in rep["leaks"]),
        "unknown event": any(g["name"] == "NOT_A_REAL_EVENT" for g in rep["unknownEvents"]),
        "restricted event": any("COMBAT_LOG_EVENT_UNFILTERED" in (f.get("what") or "") for f in rep["forbidden"]),
        "C API argument check raises": st.ok1 is False,
        "absent widget method raises": st.ok2 is False,
        "SetText before SetFont raises": st.ok3 is False,
        "missing addon texture warned": any("does_not_exist" in (w.get("msg") or "") for w in rep["warnings"]),
        "inverted rect flagged": any("__selftest__" in (l.get("anchoredAt") or "") for l in rep["layoutIssues"]),
        "secret misuse logged": len(c.MOCK.taint) > taint_before,
    }
    sc["checks"] = [{"check": k, "ok": bool(v)} for k, v in checks.items()]
    failed = [k for k, v in checks.items() if not v]
    if failed:
        sc["status"] = "FAILED"
        sc["notes"].append("detectors that did not fire: " + ", ".join(failed))
        res.harness_failures.append("selftest: " + ", ".join(failed))
    return sim


def reload_client(sim, res, c, report=True, ui_reload=False):
    """Serializes the client's SavedVariables, logs it out (PLAYER_LOGOUT), builds a fresh
    runtime for the same character, restores the SV and logs back in (a relog: PLAYER_ENTERING_WORLD
    (true, false)). ui_reload=True makes it a /reload: (false, true)."""
    c.fire("PLAYER_LOGOUT")
    sv = {}
    for n in ("GreenfieldsDB", "GreenfieldsCharDB"):
        s = c.rt.eval("function(M, n) local s, p = M.SerializeSV(n, rawget(_G, n)) return s end")(c.MOCK, n)
        sv[n] = s
    if report:
        res.clients["%s/%s(before reload)" % (sim.label, c.name)] = collect_client_report(c)
    idx = sim.clients.index(c)
    toc_files, toc_meta = read_toc()
    spells, items = scan_buff_data()
    defs, world, members = build_world(len(sim.clients))
    nc = Client(sim, c.d, world, members, toc_files, toc_meta, load_font_metrics(), spells, items,
                (zlib.crc32(c.name.encode()) & 0x7fffffff) or 1)
    nc.MOCK.SetClock(int(sim.epoch), sim.uptime)
    for n, s in sv.items():
        nc.lua(s)          # the client runs the SavedVariables file before ADDON_LOADED
    sim.clients[idx] = nc
    sim.by_name[nc.name] = nc
    for o in sim.online_clients():
        o.Game.SetMemberOnline(nc.name, True, nc.d["zone"])
    if ui_reload:
        sim.login(nc, ui_reload=True)
    else:
        sim.login(nc)
    sim.advance(30)
    restored = nc.eval_json("{ guilds = (function() local n = 0 for _ in pairs(GreenfieldsDB.guilds or {}) do n = n + 1 end return n end)(),"
                            " lastPage = GreenfieldsDB.ui and GreenfieldsDB.ui.lastPage }")
    return {"client": nc.name, "svBytes": {k: len(v) for k, v in sv.items()}, "restored": restored}


# ---------------------------------------------------------------------------
# Report building
# ---------------------------------------------------------------------------
KNOWN_ABSENT = {  # real WoW globals that Forever does not have (FACTS R1 & friends): probing them is expected
    "GetItemInfo", "GetItemInfoInstant", "GetItemCount", "GetItemCooldown", "GetItemSpell", "GetSpellInfo",
    "GetSpellTexture", "GetSpellCooldown", "GetSpellLink", "UnitAura", "UnitBuff", "UnitDebuff", "GetTalentInfo",
    "GetNumTalentTabs", "GetTalentTabInfo", "GetNumSkillLines", "GetSkillLineInfo", "SendChatMessage",
    "SendAddonMessage", "RegisterAddonMessagePrefix", "GetAddOnMetadata", "InviteUnit", "ConvertToRaid",
    "GuildRoster", "CombatLogGetCurrentEventInfo", "GetLootMethod", "GiveMasterLoot", "GetMasterLootCandidate",
    "ChatFrame_SendTell", "ChatFrame_OpenChat", "ChatFrame_AddMessageEventFilter", "GetCoinTextureString",
    "UIDropDownMenu_Initialize", "EasyMenu", "GetGuildRosterMOTD", "CanEditOfficerNote", "IsEveryoneAssistant",
    "GetSavedInstanceInfo", "GetNumSavedInstances", "RequestRaidInfo", "UnitHonor", "GetPVPRankInfo",
    "UnitPVPRank", "GetHonorInfo", "SetLootMethod", "IsAddOnLoaded", "LoadAddOn", "GetClassColor", "GetMouseFocus",
    "InterfaceOptions_AddCategory", "GetNumTradeSkills", "GetTradeSkillInfo", "GetTradeSkillCooldown",
    "GetNumCrafts", "GetCraftInfo", "UnitIsTapDenied", "ProfessionsFrame", "TradeSkillFrame", "RaidWarningFrame",
}
NOT_DEFINED_BY_CLIENT = {"GetMinimapShape"}
KNOWN_WOW = {  # real retail-shaped globals the mock may lack (a hit means: extend the mock)
    "C_Map", "C_PvP", "C_Club", "C_Calendar", "C_TooltipInfo", "C_LootHistory", "C_ClassTalents", "C_Traits",
    "C_SpecializationInfo", "C_SkillInfo", "C_CurrencyInfo", "C_Housing", "C_DamageMeter", "MenuUtil",
    "CreateDataProvider", "ScrollUtil", "CreateScrollBoxListLinearView", "EventRegistry", "UIFrameFadeIn",
    "UIFrameFadeOut", "GetMouseFoci", "C_KeyBindings", "GetCVar", "SetCVar", "C_CVar", "UnitPosition",
    "C_Minimap", "GetPlayerFacing", "UnitThreatSituation", "GetTotemInfo", "C_StableInfo", "GetCompanionInfo",
    "C_MountJournal", "C_Reputation", "GetFactionInfo", "GetQuestLogTitle", "C_QuestLog", "C_GossipInfo",
    "C_FriendList", "BNGetInfo", "C_BattleNet", "C_PlayerInfo", "C_LFGList", "PlaySoundKitID",
}


SAVED_VARIABLES = {"GreenfieldsDB", "GreenfieldsCharDB"}
LOAD_ON_DEMAND = {"ProfessionsFrame", "TradeSkillFrame", "RaidWarningFrame"}


def classify_global(name):
    if name in SAVED_VARIABLES:
        return "SavedVariables (nil until first saved; expected)"
    if name in LOAD_ON_DEMAND:
        return "load-on-demand Blizzard frame (nil until loaded; expected)"
    if name in NOT_DEFINED_BY_CLIENT:
        return "not defined by the client (expected nil)"
    if name in KNOWN_ABSENT:
        return "absent on Forever (expected; probe is fine)"
    if name in KNOWN_WOW:
        return "real WoW API missing from the mock"
    if name.startswith("C_") or re.match(r"^(Get|Set|Is|Can|Has|Unit|Create|Enable|Disable)[A-Z]", name):
        return "WoW-API-shaped, not in mock (check)"
    if re.match(r"^[a-z_]", name):
        return "probable addon typo / missing local"
    return "unknown global (probable typo)"


def collect_client_report(c):
    rep = c.jsonv(c.MOCK.Report())
    rep["harnessErrors"] = list(getattr(c, "harness_errors", []))
    for g in rep.get("globalReads", []):
        g["class"] = classify_global(g["name"])
    for g in rep.get("rawgetMisses", []):
        g["class"] = classify_global(g["name"])
    rep["leaks"] = [w for w in rep.get("globalWrites", []) if not w.get("allowed")]
    rep["namedLeaks"] = [w for w in rep.get("namedGlobals", []) if not w.get("allowed")]
    return rep


def first_line(s):
    return (s or "").split("\n", 1)[0]


def dedupe_problems(results):
    probs = {}
    for key, rep in results.clients.items():
        cname = key
        for e in rep.get("errors", []):
            k = ("harness-caught", first_line(e.get("msg")))
            p = probs.setdefault(k, {"kind": "harness-caught handler error", "msg": first_line(e.get("msg")),
                                     "label": e.get("label"), "origin": e.get("origin"), "count": 0, "clients": [],
                                     "scenarios": [], "trace": e.get("trace")})
            p["count"] += e.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
            sc = e.get("scenario")
            if sc and sc not in p["scenarios"]:
                p["scenarios"].append(sc)
        for e in rep.get("addonErrors", []):
            msg = first_line(e.get("err"))
            k = ("addon-captured", msg)
            p = probs.setdefault(k, {"kind": "addon-captured (GF:Safe)", "msg": msg, "label": e.get("label"),
                                     "count": 0, "clients": [], "trace": "\n".join((e.get("err") or "").split("\n")[1:8])})
            p["count"] += 1
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for t in rep.get("taint", []):
            k = ("taint", t.get("op"), t.get("where"))
            p = probs.setdefault(k, {"kind": "secret-value misuse", "msg": "%s at %s" % (t.get("op"), t.get("where")),
                                     "severity": t.get("severity"), "count": 0, "clients": [], "trace": t.get("trace")})
            p["count"] += t.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for w in rep.get("warnings", []):
            k = ("warning", w.get("kind"), w.get("msg"), w.get("where"))
            p = probs.setdefault(k, {"kind": "mock warning (%s)" % w.get("kind"), "msg": "%s at %s" % (w.get("msg"), w.get("where")),
                                     "count": 0, "clients": []})
            p["count"] += w.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for f in rep.get("forbidden", []):
            k = ("forbidden", f.get("what"), f.get("where"))
            p = probs.setdefault(k, {"kind": "forbidden/protected action", "msg": "%s at %s" % (f.get("what"), f.get("where")),
                                     "count": 0, "clients": []})
            p["count"] += 1
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for src, kindname in (("globalReads", "undefined global read"), ("rawgetMisses", "rawget(_G) probe miss")):
            for g in rep.get(src, []):
                if "expected" in (g.get("class") or ""):
                    continue
                k = ("global", g["name"])
                p = probs.setdefault(k, {"kind": kindname, "msg": "%s at %s [%s]" % (g["name"], g.get("where"), g.get("class")),
                                         "count": 0, "clients": []})
                p["count"] += g.get("count", 1)
                if cname not in p["clients"]:
                    p["clients"].append(cname)
        for li in rep.get("layoutIssues", []):
            k = ("layout", li.get("anchoredAt") or li.get("where"), li.get("anchors"))
            if li.get("overflow") is not None:
                kindname = "layout: text overflow"
                msg = "text spills %spx past its %spx parent: anchored at %s (created %s) text=%r" % (
                    li.get("overflow"), li.get("parentW"), li.get("anchoredAt"), li.get("where"), li.get("text"))
            else:
                kindname = "layout: inverted rect"
                msg = "%s anchored at %s (created %s), anchors %s -> size %sx%s%s" % (
                    li.get("otype"), li.get("anchoredAt"), li.get("where"), li.get("anchors"), li.get("w"), li.get("h"),
                    (" text=%r" % li["text"]) if li.get("text") else "")
            p = probs.setdefault(k, {"kind": kindname, "msg": msg,
                "count": 0, "clients": [], "scenarios": [li.get("scenario")]})
            p["count"] += li.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for g in rep.get("leaks", []):
            k = ("leak", g["name"])
            p = probs.setdefault(k, {"kind": "global leak", "msg": "%s written at %s" % (g["name"], g.get("where")),
                                     "count": 0, "clients": []})
            p["count"] += g.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for g in rep.get("namedLeaks", []):
            k = ("namedleak", g["name"])
            p = probs.setdefault(k, {"kind": "named frame outside the Greenfields prefix", "msg": "%s (%s) at %s" % (g["name"], g.get("type"), g.get("where")),
                                     "count": 0, "clients": []})
            p["count"] += 1
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for g in rep.get("unknownEvents", []):
            k = ("event", g["name"])
            p = probs.setdefault(k, {"kind": "unknown event registered", "msg": "%s at %s" % (g["name"], g.get("where")),
                                     "count": 0, "clients": []})
            p["count"] += g.get("count", 1)
            if cname not in p["clients"]:
                p["clients"].append(cname)
        tm = rep.get("timers") or {}
        if (tm.get("max") or 0) > 50:
            top = ", ".join("%s x%d" % (t["where"], t["live"]) for t in (tm.get("peakBy") or [])[:6])
            k = ("timers",)
            p = probs.setdefault(k, {"kind": "timer budget (FACTS G18: <= 50 live C_Timer handles)",
                                     "msg": "peak %d live timers (%s); at peak: %s" % (tm.get("max"), tm.get("peakAt"), top),
                                     "count": 0, "clients": []})
            p["count"] += 1
            if cname not in p["clients"]:
                p["clients"].append(cname)
        for n, sv in (rep.get("sv") or {}).items():
            for pr in sv.get("problems", []):
                k = ("sv", n, pr)
                p = probs.setdefault(k, {"kind": "SavedVariables problem", "msg": "%s: %s" % (n, pr), "count": 0, "clients": []})
                p["count"] += 1
                if cname not in p["clients"]:
                    p["clients"].append(cname)
    order = {"harness-caught handler error": 0, "addon-captured (GF:Safe)": 1, "secret-value misuse": 2,
             "forbidden/protected action": 3, "undefined global read": 4, "rawget(_G) probe miss": 5, "global leak": 6,
             "named frame outside the Greenfields prefix": 7, "unknown event registered": 8, "SavedVariables problem": 9,
             "layout: inverted rect": 10}
    return sorted(probs.values(), key=lambda p: (order.get(p["kind"], 20), -p["count"], p["msg"]))


def run_renders(res, out_dir):
    if not res.renders:
        return []
    manifest = os.path.join(out_dir, "render_jobs.json")
    with open(manifest, "w", encoding="utf-8") as fh:
        json.dump({"jobs": res.renders, "media": os.path.join(ADDON_DIR, "Media"), "ss": 2}, fh, indent=1)
    py = SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else "python"
    t0 = time.time()
    proc = subprocess.run([py, "-I", os.path.join(HERE, "render.py"), "--batch", manifest],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    log("  render.py: %d jobs in %.1fs (exit %d)" % (len(res.renders), time.time() - t0, proc.returncode))
    out = (proc.stdout or "").strip().splitlines()
    for line in out[-5:]:
        vlog(line)
    if proc.returncode != 0:
        log(proc.stderr[-3000:])
        res.harness_failures.append("render.py failed (exit %d)" % proc.returncode)
    return out


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv):
    global VERBOSE
    ap = argparse.ArgumentParser(description="Greenfields multi-client headless harness")
    ap.add_argument("--scenario", default="all", help="all | selftest,boot,pages,raid,secrets,misc,gate,whispers,clash,forever,doctor,rules,release,upgrades")
    ap.add_argument("--clients", type=int, default=3)
    ap.add_argument("--render", metavar="OUTDIR", default=None)
    ap.add_argument("--json", metavar="REPORT", default=None)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--no-sizes", action="store_true", help="skip the min/max window size passes")
    ap.add_argument("--addon", metavar="DIR", default=None, help="addon folder to load (default: <workspace>/Greenfields)")
    args = ap.parse_args(argv)
    VERBOSE = args.verbose
    if args.addon:
        global ADDON_DIR
        ADDON_DIR = os.path.abspath(args.addon)
    wanted = [s.strip() for s in args.scenario.split(",") if s.strip()]
    if "all" in wanted:
        wanted = ["selftest", "boot", "pages", "raid", "misc", "secrets", "gate", "whispers", "clash", "forever", "muster", "doctor", "rules", "release", "upgrades", "wanted", "sixty", "nearby", "pugs"]
    valid = {"selftest", "boot", "pages", "raid", "secrets", "misc", "gate", "whispers", "clash", "forever", "muster", "doctor", "rules", "release", "upgrades", "wanted", "sixty", "nearby", "pugs"}
    bad = [s for s in wanted if s not in valid]
    if bad:
        ap.error("unknown scenario(s): %s" % ", ".join(bad))
    if args.render:
        os.makedirs(args.render, exist_ok=True)
    n = max(1, args.clients)
    res = Results()
    t_start = time.time()
    sims = []
    try:
        if "selftest" in wanted:
            log("== selftest (detectors)")
            scenario_selftest(res)       # its deliberate errors stay out of the client reports
        main_needed = any(s in wanted for s in ("boot", "pages", "raid", "misc"))
        if main_needed:
            log("== building %d clients" % n)
            sim = Sim(n, "main")
            sims.append(sim)
            log("== boot")
            scenario_boot(sim, res, verify="boot" in wanted)
            if "boot" not in wanted:
                res.scenarios.pop("boot", None)
            if "pages" in wanted:
                log("== pages")
                scenario_pages(sim, res, args.render, sizes=not args.no_sizes)
            if "raid" in wanted:
                log("== raid")
                scenario_raid(sim, res)
                if "pages" in wanted:
                    log("== pages again, with raid data (host renders as <client>-<page>-data.png)")
                    scenario_pages(sim, res, args.render, sizes=False, name="pages-after-raid",
                                   render_clients=[sim.clients[0].name], suffix="-data")
            if "misc" in wanted:
                log("== misc")
                scenario_misc(sim, res)
        if "secrets" in wanted:
            log("== secrets (fresh clients, secret values on)")
            sims.append(scenario_secrets(res, n))
        if "gate" in wanted:
            log("== gate (the guild lock)")
            sims.append(scenario_gate(res, args.render))
        if "whispers" in wanted:
            log("== whispers")
            scenario_whispers(res)
        if "clash" in wanted:
            log("== clash (two people, one first name)")
            scenario_clash(res)
        if "forever" in wanted:
            log("== forever (telling the client apart)")
            scenario_forever(res)
        if "muster" in wanted:
            log("== muster (the roster for the raid sign-up site)")
            scenario_muster(res)
        if "doctor" in wanted:
            log("== doctor (Black Box, /gf report, /gf doctor, /gf mic)")
            scenario_doctor(res)
        if "rules" in wanted:
            log("== rules (emotes, deaths, the week, crowns, parties, wealth, first login)")
            scenario_rules(res)
        if "release" in wanted:
            log("== release (tools/release.py, with git and the network faked)")
            scenario_release(res)
        if "upgrades" in wanted:
            log("== upgrades (/gf install, the books, Your Mob, no repeat jokes)")
            scenario_upgrades(res)
        if "wanted" in wanted:
            log("== wanted (Most Wanted: posters, bounties, collecting)")
            sims.extend(scenario_wanted(res, args.render))     # and wanted-putup's clients
        if "sixty" in wanted:
            log("== sixty (level 60: the ceremony, the street's fireworks, the Sixty Club)")
            sims.append(scenario_sixty(res, args.render))
        if "nearby" in wanted:
            log("== nearby (Most Wanted's list of who's about: click to target and mark)")
            sims.append(scenario_nearby(res, args.render))
        if "pugs" in wanted:
            log("== pugs (kudos, pleb, stars, the Pug finder)")
            sims.append(scenario_pugs(res, args.render))
    except Exception:
        tb = traceback.format_exc()
        res.harness_failures.append(tb)
        log(tb)
    for sim in sims:
        for c in sim.clients:
            try:
                res.clients["%s/%s" % (sim.label, c.name)] = collect_client_report(c)
            except Exception:
                res.harness_failures.append("report %s/%s: %s" % (sim.label, c.name, traceback.format_exc()))
    # A whisper to a bare first name never arrives on the real client, so the addon must never send one.
    # Nobody's proven the same of invites, but bare ones have reached the wrong person. This goes over every
    # Sim any scenario built, not just the ones in the client reports.
    for sim in Sim.made:
        for b in sim.bounced:
            if b["bare"] and not b["onPurpose"]:
                res.harness_failures.append("%s: %s whispered a bare name: %r" % (sim.label, b["from"], b))
        for inv in sim.invites:
            if " " not in inv["target"] and not inv.get("onPurpose"):
                res.harness_failures.append("%s: %s invited a bare name: %r" % (sim.label, inv["from"], inv))
    # secrets: any Lua error there fails the scenario
    if "secrets" in res.scenarios:
        n_err = sum(len(r.get("errors", [])) + len(r.get("addonErrors", [])) for k, r in res.clients.items() if k.startswith("secrets/"))
        sc = res.scenarios["secrets"]
        sc["luaErrors"] = n_err
        if n_err:
            sc["status"] = "errors"
    if args.render and res.renders:
        log("== render (%d images)" % len(res.renders))
        run_renders(res, args.render)
    problems = dedupe_problems(res)
    comm = {}
    for sim in sims:
        comm[sim.label] = {"total": sim.comm, "byClient": sim.comm_by_client, "invites": sim.invites,
                           "whispered": sim.whispered, "bounced": sim.bounced}
    total_errors = sum(len(r.get("errors", [])) + len(r.get("addonErrors", [])) for r in res.clients.values())
    harness_errs = sum(len(r.get("harnessErrors", [])) for r in res.clients.values())
    mock_bugs = sum(1 for r in res.clients.values() for e in r.get("errors", []) if e.get("origin") == "mock")
    report = {
        "meta": {"clients": n, "scenarios": wanted, "seconds": round(time.time() - t_start, 1),
                 "luaErrors": total_errors, "harnessErrors": harness_errs, "mockOriginErrors": mock_bugs,
                 "coordinateSystem": "scene JSON: screen px, origin top-left, y down"},
        "scenarios": res.scenarios, "problems": problems, "comm": comm, "clients": res.clients,
        "renders": res.renders, "harnessFailures": res.harness_failures,
    }
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1, sort_keys=False, default=str)
    # console summary
    log("")
    log("== summary (%.1fs)" % report["meta"]["seconds"])
    for name, sc in res.scenarios.items():
        notes = "; ".join(sc.get("notes", [])[:3])
        log("  %-8s %-10s %s" % (name, sc.get("status"), notes))
    for key, rep in res.clients.items():
        cs = rep.get("commStats") or {}
        log("  %-28s errors=%d addonErrors=%d taint=%d leaks=%d chat=%d sv=%dB/%dB sent=%s" % (
            key, len(rep.get("errors", [])), len(rep.get("addonErrors", [])), len(rep.get("taint", [])),
            len(rep.get("leaks", [])), len(rep.get("chatLog", [])),
            (rep.get("sv") or {}).get("GreenfieldsDB", {}).get("bytes", 0),
            (rep.get("sv") or {}).get("GreenfieldsCharDB", {}).get("bytes", 0), cs.get("sent")))
    log("  problems (deduplicated): %d" % len(problems))
    for p in problems[:40]:
        log("   - [%s] x%d %s" % (p["kind"], p["count"], p["msg"][:220]))
    if res.harness_failures:
        log("  HARNESS FAILURES: %d" % len(res.harness_failures))
    failed = total_errors > 0 or bool(res.harness_failures) or harness_errs > 0
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
