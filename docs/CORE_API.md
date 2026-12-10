# Greenfields — Core API & Module Contract

Greenfields is a guild addon for **World of Warcraft: Forever** (client 1.60.1, TOC Interface 16001, a Classic-content game on a Midnight-era API).
The guild is *Greenfields*, named after a rough suburb of Mandurah, WA 6210, where the members met.
The voice is rough-suburb gallows humour, dry and fond, about where the guild came from and the lives it got out of: the servo at 4am, the pipe, foil windows, burnt-out Commodores, the pawn shop, Centrelink, "yeah nah". Less of the Australia meme page (bin chickens, snags). The guild is adults only, mostly in their mid-thirties to mid-forties, and what's too far is the guild lead's call, not the code's: write the joke and let them cut it. It's never hateful: nobody's race or culture is the punchline.

**Required reading before writing code:**
- this file
- `docs/FOREVER_FACTS.md`: the authoritative client API fact sheet. Its §0.4 rulings are binding.
- the core sources in `Greenfields/Core`, `Greenfields/UI` and `Greenfields/Data`. They are short and commented, and they are the API.

---

## 0. Hard rules (violations are bugs)

1. **Lua 5.1 only.** No `goto`, `//`, bitwise operators or `<const>`. `unpack` is a global.
   - `#t` on a table with holes is undefined, so use explicit counts.
   - Run `tools\.venv\Scripts\python.exe tools\syntax_check.py` until it reports 0 problems.
2. **No combat log.** Never register `COMBAT_LOG_EVENT_UNFILTERED` and never call `CombatLogGetCurrentEventInfo` or `C_CombatLog*`; both are restricted on Forever. Use the event map in FOREVER_FACTS §B.2.
3. **Secret values.** Any value that comes from the client (event payloads, unit names, GUIDs, aura fields, chat text, roster fields) can be "secret" in combat, instances or encounters.
   - Run it through `GF.API.Readable(v)` / `GF.API.Clean(v)` / `GF.API.CleanString(v)` / `GF.API.CleanNumber(v)` before you compare it, concatenate it, use it as a key, store it or send it.
   - If it's secret, skip it.
4. **Never call a client API directly when `GF.API` wraps it.**
   - When you need something `GF.API` lacks, write a local helper in your own file.
   - That helper must use `rawget(_G, "Name")`, type-check its arguments (C APIs throw on nil or wrong types), use `pcall`, and Clean the results.
   - Missing classic globals (GetItemInfo, GetSpellInfo, UnitAura, GetTalentInfo, GetNumSkillLines...) are ABSENT on Forever.
5. **Register events only via `GF:RegisterEvent` / `GF:RegisterUnitEvent`.** These are pcall'd, because unknown events raise on Forever.
6. **No global leaks.** Everything is `local`. The only allowed globals are named frames prefixed `Greenfields` (only when a name is truly needed, e.g. for `UISpecialFrames`) and the ones core already defines.
7. **Never pass a filter argument** (e.g. `"TRILINEAR"`) to `SetTexture`/`SetAtlas`; it crashes the client.
8. **Chat sends:**
   - Automatic sends go only to GUILD, PARTY, RAID or WHISPER, and only through `GF.API.SendChat`, which checks the lockdown.
   - Never auto-send SAY, YELL or CHANNEL.
   - Anything posted to raid or guild chat must be opt-in via a setting or a button click.
9. **Work with an empty DB.** SavedVariables may not restore on the beta, so everything must still work from empty.
10. **File ownership:** you may only create or modify the files assigned to you under `Greenfields/Modules/`.
    - Do **not** edit Core, UI, Data or the TOC.
    - Put the TOC lines you need (in load order) and any requested core changes in your final report.
11. **Performance:**
    - No per-frame OnUpdate work except short-lived drags and animations.
    - Throttle scans, debounce refreshes with `GF:Debounce`, and build pages lazily (the `build` callback).
    - Lists over ~30 rows must use `UI:List` (virtual).
12. **Errors:** wrap callbacks you hand to Blizzard (hooks, tooltip post-calls) in `GF:Safe`. Core already wraps events, timers, comm handlers, page builds and button clicks.
13. **No emoji or exotic Unicode in UI text.** WoW's fonts lack those glyphs and draw empty boxes. Use the media icons instead. Plain ASCII plus common Latin punctuation is safe.
14. **Only one client announces.** When every client could see the same thing (a boss kill, a title changing hands, a member joining), only one client posts to the feed or chat:
    - for title changes, the new holder's client;
    - for kills and joins, the raid leader's or an officer's client;
    - always with a dedupe `key`.

---

## 1. Module skeleton

```lua
--[[ Greenfields - Modules/Example.lua
     One-paragraph description of what this file does and why. ]]
local _, GF = ...
local API, U, UI, T = GF.API, GF.Util, GF.UI, GF.Theme
local C = T.c

local Example = GF:NewModule("Example")   -- optional lifecycle: OnInit / OnLogin / OnEnterWorld
GF.Example = Example                       -- public API table (see §7 for required names)

function Example:OnLogin() ... end
GF:RegisterEvent("ENCOUNTER_END", function(event, encounterID, encounterName, difficultyID, groupSize, success) ... end)
GF:On("GF_GUILD_READY", function(guildKey) ... end)
```

The load order is the TOC order. Core, Data and UI load before every module. Modules must not depend on each other at load time; touch other modules only at runtime, behind a guard: `if GF.SR and GF.SR.ReservesFor then ... end`.

---

## 2. Core reference

### 2.1 GF (Core/Init.lua)

| Call | What it does |
|---|---|
| `GF:Print(fmt, ...)` / `GF:Debug(fmt, ...)` | Chat output. Debug output only appears with `/gf debug`. |
| `GF:Safe(label, fn, ...)` → `ok, ...` | Protected call. Errors are recorded and listed by `/gf errors`. |
| `GF:Wrap(label, fn)` → fn | Returns a protected wrapper around `fn`. |
| `GF:RegisterEvent(event, fn(event, ...), owner)` → bool | Several handlers per event are fine. Returns false if the event doesn't exist. |
| `GF:UnregisterEvent(event, owner)` | |
| `GF:RegisterUnitEvent(event, unit, fn)` | |
| `GF:On(msg, fn)` → token, `GF:Off(msg, token)`, `GF:Fire(msg, ...)` | Internal messages. |
| `GF:After(sec, fn)`, `GF:Ticker(sec, fn)` → handle with `:Cancel()`, `GF:Debounce(key, sec, fn)` | Timers. |
| `GF:NewModule(name)`, `GF:GetModule(name)` | |
| `GF:RegisterSlash(cmd, fn(args), help [, open])` | Adds `/gf <cmd>`. Work is already deferred a tick. `open` keeps it working with the guild lock shut (`Core/Gate.lua`); that's only for commands that help work out what's wrong. `now` (fifth argument) skips the deferral for anything that needs the keypress behind it, like posting in chat; it must leave the chat box's focus alone. |
| `GF:BlackBox()` → list of `{label, err, t, v, n}` | Errors kept across sessions in `GreenfieldsDB.blackBox`, oldest first. `GF.failedEvents` holds events the client wouldn't register. Both show in `/gf report`. |
| `GF.VERSION`, `GF.PROTOCOL` | |

`GF.db`, `GF.gdb` and `GF.cdb` are the SavedVariables partitions; see §2.4.

**Built-in messages**

| Message | Payload |
|---|---|
| `GF_INIT` | |
| `GF_LOGIN` | |
| `GF_ENTER_WORLD` | `(isInitialLogin, isReload)` |
| `GF_GUILD_CHANGED` | `(guildKey)` |
| `GF_GUILD_READY` | `(guildKey)`: fires once the real guild partition is active. Publish your own docs only after this. |
| `GF_STORE_CHANGED` | `(datasetName, id, data, record, isRemote)` |
| `GF_ROSTER_UPDATED` | |
| `GF_GROUP_UPDATED` | |
| `GF_MEMBER_JOINED` | `(key)` |
| `GF_MEMBER_LEFT` | `(key)` |
| `GF_PEER_SEEN` | `(key, peer)` |

### 2.2 GF.Util (U) — pure helpers

**Strings:** `Trim`, `Split(s, sep)`, `StartsWith`, `Truncate(s, n)`, `Capitalize`, `Matches(haystack, needle)` (plain, case-insensitive), `StripCodes`, `ChatSafe`.

**Numbers:** `Round`, `Clamp`, `Commas`, `Short` (1.2k, 34k), `Pct(part, whole)`.

**Tables:** `Copy`, `Defaults(dst, src)`, `Count`, `Keys(t, cmp)`, `Values`, `Contains`, `Filter`, `Map`, `Wipe`, `CapList(list, n)`, `SortBy(list, keyFn, desc)`, `Pick(list[, seed])` (no seed: the whole pile before a repeat, remembered across logins for lines of text; seed: plain arithmetic, touches nothing).

**Time** (server epoch seconds):

| Function | Output |
|---|---|
| `U.Now()` | |
| `U.Ago(ts)` | "5m ago" |
| `U.Duration(sec)` | "2h 05m" |
| `U.DateTime(ts)` | "Wed 13 Nov, 7:30pm" |
| `U.DateShort(ts)` | |
| `U.WeekKey(ts)` | YYYYMMDD of the Wednesday (Mandurah date) the week starts on, the same on every client. Use it for all "this week" buckets. |
| `U.WeekStart(ts)` | Server time this week started: Tuesday 16:00 UTC. |

**Colour:** `U.Hex(r, g, b)`, `U.Color(text, hexOrRGB)`, `U.ClassColorHex(class)`, `U.ClassName(key, classFile)` (class-coloured short name), `U.Plural`.

**Names:** `U.ShortName(key)` (display form).

### 2.3 GF.API — the only door to the client (Core/Compat.lua)

Read the file; every function is documented there. The most used:

| Group | Functions |
|---|---|
| Secret-value checks | `Readable`, `Clean`, `CleanString`, `CleanNumber` |
| Clocks | `ServerTime()`, `Time()` (GetTime), `InCombat()` |
| Identity | `Key(rawName)`, `MyKey()`, `UnitKey(unit)`, `UniqueNames()`, `IsForever()` |
| Units | `UnitName`, `UnitClassFile`, `UnitLevel`, `UnitRace`, `UnitFaction`, `UnitGUID`, `UnitIsConnected`, `UnitIsDead`, `UnitIsAFK`, `UnitExists`, `IsFalling`, `IsGroupLeader`, `IsGroupAssistant` |
| Classes | `CLASSES`, `ClassColor(class)`, `ClassName(class)`, `SetClassIcon(tex, class)` |
| Items | `ItemInfo`, `ItemInfoInstant`, `ItemName`, `ItemIcon`, `ItemQuality`, `ItemLink`, `ItemID(linkOrId)`, `RequestItem(id)`, `QualityColor(q)`, `ItemCount(id)`, `ItemCooldownLeft(id)`, `ItemSpell(item)` |
| Spells | `SpellName(id)`, `SpellIcon(id)`, `Knows(spellId)` (IsPlayerSpell chain; works for recipe spells with the window shut) |
| Auras | `AurasSecret()`, `ForEachBuff(unit, fn(spellId, name, aura) -> stop?)`, `PlayerHasAura(id)` |
| Group and instance | `InstanceInfo()` → `{name, type, difficulty, maxPlayers, id}`, `InRaidInstance()`, `InRaid()`, `InGroup()`, `GroupChannel()`, `NumGroupMembers()`, `GroupMembers()` (list of `{unit, name, key, class, level, subgroup, rank, online, dead, isML, role}`), `CanLeadGroup()`, `LootMethodNow()`, `RestrictionActive(kind)` (true, false, or nil when the client won't say), `Invite(key)` (goes to the full name; false, "clash" on a shared first name), `ConvertToRaid()`, `SetRaidSubgroup(i, g)`, `SwapRaidSubgroup(a, b)` |
| Guild | `InGuild()`, `GuildInfo()` → `name, rankName, rankIndex`, `RequestGuildRoster()`, `GuildMembers()` |
| Other | `Professions()` → `{skillLine, name, rank, max, icon}`, `Money()`, `ChatLockdown()`, `SendChat(text, chatType, target)`, `PlaySound(kit)`, `TooltipPostCall("Item" or "Unit", fn(tooltip, data))`, `IsShiftKeyDown()`, `IsControlKeyDown()` |

**Player keys.** A player is always identified by a **key**: a bare name on Forever (names are region-unique), or Ambiguate's "Name-Realm" for foreign realms elsewhere.
- Get one with `API.Key(rawName)`, `API.UnitKey(unit)` or `API.MyKey()`.
- Never key data by GUID or by "Name-Realm" yourself.

### 2.4 SavedVariables (Core/DB.lua)

- **`GF.db.settings`:** account-wide toggles. Existing keys: `toasts`, `toastSounds`, `feedToasts`, `welcome`, `minimap`, `shareWealth`, `wipeRoastsLocal`, `wipeRoastsRaid`, `srAutoAnnounce`, `srPopups`, `campPings`, `tooltipSR`, `tooltipCrafters`, `tooltipTitles`, `wantedPosters`, `wantedSightings`, `wantedMarks`, `tooltipWanted`, `pugAsk`, `tooltipPugs`, `pugMenu` (default off), `scale`, `debug`.
  - Read them with `GF.db.settings.X ~= false` for default-on toggles.
  - If you need a new toggle, keep it inside your own table: `GF.db.settings.myModule = GF.db.settings.myModule or {}`.
- **`GF.gdb`:** per-guild partition. Holds `store` (replicated), `feed`, and `local`. Use `GF.DB:Local("ModuleName")` for a per-guild, non-replicated scratch table.
- **`GF.cdb`:** per-character. Holds `stats` and `weekly` (reserved for the Stats module), `track` (tracker scratch), and `main`. Other modules use `GF.cdb.<moduleName> = GF.cdb.<moduleName> or {}`.

### 2.5 GF.Comm — addon messages (Core/Comm.lua)

| Call | Notes |
|---|---|
| `Comm:Register(op, fn(payload, senderKey, channel), {self = bool})` | Your own echoes are ignored unless `self = true`. |
| `Comm:Send(op, payload, channel, target, prio)` | channel: `GUILD`, `GROUP` (auto RAID/PARTY/INSTANCE_CHAT), `RAID`, `PARTY` or `WHISPER`. prio: `ALERT`, `NORMAL` or `BULK`. |
| `Comm:Guild(op, payload, prio)`, `Comm:Group(op, payload, prio)`, `Comm:Whisper(targetKey, op, payload, prio)` | Shortcuts. `Whisper` returns false without sending when it can't name the player in full yet, since a bare name bounces on Forever, or when two guildies share that first name. It also won't whisper someone the roster says is offline, unless we've heard from them in the last 60 s. |
| `Comm:HasAddon(key)` → version or nil | |
| `Comm:OnlineUsers()` → number | Online roster rows we know run the addon, us included. |
| `Comm:OnlinePeers()` → number | |

- Payloads can be any Lua table, string, number or boolean; they are serialized, deflated when worth it, chunked and throttled for you.
- Keep them compact: short keys, IDs not names.
- Throughput is about 2 messages/s at ~250 bytes. Design for that: never broadcast per-jump or per-tick.
- **Reserved ops:**

| Owner | Ops |
|---|---|
| Core | `HI`, `SU`, `SD`, `SQ`, `SX`, `SG` |
| Feed | `FD` |
| Stats | `DW` |
| SR / Loot | `SR`, `LR`, `LW`, `LX` |
| Buffs | `CP`, `CA`, `BQ` |
| Raids | `RQ` |
| Attendance | `AQ` |
| Most Wanted | `WS` (a wanted enemy sighted) |
| Level 60 | `S6` (I just hit 60: `{t, p, n}`) |
| Pugs | `PR` (the Pug finder's shared stamps, guild only, from guildies: `{i = {ids}, k = "r"}` whispered, `k = "n"` Don't whisper, `k = "s"` said no (a week off), `k = "c"` Allow whispers (clears n and s; heard from officers only)) |

  Use only your own ops. Ask in your report if you need another.

### 2.6 GF.Store — replicated datasets (Core/Store.lua)

Prefer the Store over raw comms for anything that should persist and sync.

```lua
GF.Store:Define({ name = "events", code = "ev", owner = "shared",
                  canWrite = function(authorKey, id, newData, oldData) return GF.Roster:IsOfficer(authorKey) end,
                  lazy = nil,           -- seconds: batch & broadcast local changes at most this often (high-churn data)
                  mirrorGroup = false,  -- also broadcast updates to the current group (non-guild raiders)
                  keepDays = 120,       -- prune docs older than this
                  keep = function(id, rec) return true end,   -- optional veto on pruning
                  validate = function(id, data) return type(data) == "table" end,
                  onChange = function(id, data, rec, isRemote) end })
GF.Store:Get(name, id)  GF.Store:All(name)  GF.Store:Put(name, id, data)  GF.Store:Delete(name, id)
GF.Store:Mine(name)  GF.Store:PutMine(name, data)  GF.Store:CanWrite(name, id, data)  GF.Store:Count(name)
```

- `owner = "player"` datasets are keyed by player key, and only that player may write their doc.
- **Treat data as immutable:** to change a doc, copy it (`U.Copy`), edit the copy and `Put` it.
- Docs must be plain serializable tables: no functions, no secret values, no frames.
- Keep docs small (under ~2 KB each when serialized). Split big things across several docs.
- **Reserved dataset names and codes** (define your own in your module file; never re-define someone else's):

| Owner | Datasets |
|---|---|
| Core | `config`/`cf`, `profile`/`pl` |
| Raids | `events`/`ev`, `signups`/`su` |
| SR / Loot | `srsessions`/`ss`, `reserves`/`sr`, `loot`/`lt`, `catalog`/`ct` |
| Attendance | `attendance`/`at` |
| Stats | `stats`/`st` |
| Professions | `recipes`/`rc`, `crafts`/`cr` |
| Buffs | `camp`/`cm` |
| Most Wanted | `wanted`/`wn` (a doc per death, put-up by hand or claim) |
| Pugs | `pugs`/`pg` (votes in up to 10 bucket docs per voter, each up to about 5 KB, so `batch = 3`; plus officers' `!clear:<pugId>:<authorKey>` and `!voter:<voterFullId>:<authorKey>` markers, each writable only by the author its id names, which the Book honours only from an officer; never mirrored to the group) |
| Feed | none (ephemeral) |

### 2.7 GF.Roster (Core/Roster.lua)

| Call | Notes |
|---|---|
| `Get(key)` | Member table: `{name, key, rankName, rankIndex, level, class, zone, note, officerNote, online, guid, mobile}` |
| `All()`, `List(filterFn, sortKey)`, `Count()`, `OnlineCount()` | sortKey: name, rank, level, online or class. The counts are people, so namesakes count as two though they're one key. |
| `Clash(key)`, `Clashes()` | The full names sharing a first name, or nil; `Clashes()` is all of them by key. A clashing key has no rank, no `CanManage`, and `API.WhisperName` gives nil for it. |
| `IsMember(key)`, `InGroup(key)`, `Group()` | `Group()` is the `API.GroupMembers()` list |
| `GroupEntry(key)`, `IsOnline(key)`, `Class(key)`, `Level(key)` | |
| `RankIndex(key)`, `IsGM(key)`, `IsOfficer(key)` | |
| `CanManage(key)` | Officer, or leader/assist of the current group. Use it to gate raid-time tools. |
| `MainOf(key)`, `IsAlt(key)`, `AltsOf(mainKey)` | Roll alt data up to mains for attendance and leaderboards. |
| `Colored(key)` | Class-coloured short name. |
| `Config()` | `{officerRank, srLimit, raidDays, motd}` |
| `Refresh()` | Asks the server for a roster update. |

### 2.8 GF.Profile (Core/Profile.lua)

- Everyone publishes a small `profile` doc: `{class, level, race, faction, v, main, profs = {[skillLine] = rank}, t, ...}`.
- Modules add fields with `GF.Profile:Contribute("field", fn() -> value)` and call `GF.Profile:Touch()` when the value changes. Contributions are debounced and published lazily.
- Keep contributed fields tiny.
- `GF.Profile:Get(key)` returns anyone's profile.
- Reserved fields:

| Owner | Fields |
|---|---|
| Buffs | `caps`, `camp` |
| Stats | `wealth` |
| Professions | `pv` (recipe digest) |
| Sixty | `sixty` = `{t, p, f, s, n}`: when you hit 60, /played, the level and time Greenfields started watching you, which 60 in the guild you were. Numbers only; Core/Profile.lua turns away anything else. |

### 2.9 Data

- `GF.Titles`, `GF.TitlesByKey`, `GF.WealthScore(copper)`: Data/Titles.lua, the Hall of Fame catalogue. The wealth score is a doubling band times 6, so it gives gold away to within about double.
- `GF.BuffData` (Data/Buffs.lua):
  - `categories` / `byKey`: buff categories with spell IDs, class providers, camp substitutes and `who`.
  - `camp` / `campByKey` / `campByBuff`: camp objects with profession, recipe spells, kit items and hidden aura.
  - `campfires`, `professions`, `professionOrder`, `childSkillLines`.
  - `CAMP_BENEFITS` and the other constants.
  - `BuildNameSets()`, `CategoryOf(spellId, name)`.
- `GF.Flavor` (Data/Flavor.lua): `taglines`, `greetings`, `wipes`, `kills`, `deaths.{fire, falling, drowning, pvp, generic}`, `campPing`, `emptyStates`, `Fill(line, vars)`, `Random(list, vars)`.

---

## 3. UI kit (UI/Widgets.lua, UI/Theme.lua, UI/MainFrame.lua, UI/Toast.lua)

The window is a dark charcoal panel under a green Australian road sign. Pages live in the content area, which is about 800×560 at the default size and resizable, so **anchor to both edges and fill the height**.

### 3.1 Pages

```lua
UI:RegisterPage({ key = "softres", title = "Soft Res", subtitle = "Call dibs. Leave a bag to hold your spot.",
                  icon = "dice", group = "raid", order = 20,
                  build = function(page) ... end,     -- once, lazily
                  onShow = function(page, arg) ... end,
                  onHide = function(page) end,
                  badge = function() return nil end, -- sidebar bubble (number or short string)
                  hidden = function() return false end })
UI:ShowPage(key, arg)  UI:OpenMain(key, arg)  UI:ToggleMain()  UI:RefreshPage(key)  UI:RefreshNav()  UI:CurrentPage()
```

- **Nav groups:** `street` (The Street), `raid` (Raid Nights), `community` (The Locals), `tools`.
- `UI:RefreshPage(key)` re-runs `onShow` only if that page is visible. Call it from your data-change handlers, and debounce.

### 3.2 Widgets

Read the header of UI/Widgets.lua. Summary:
- **Structure:** `UI:Panel`, `UI:Card(parent, {title, icon, accent, subtitle})` (use `card.body` and `card.right`), `UI:PageHeader(page, title, subtitle)` (`header:AddAction(btn)`).
- **Light:** each page's banner throws its colours down the window as soft pools (UI/MainFrame.lua, colours in `GF.ArtFx.spills`, measured from the banner by tools/pixel_art.py). A `UI:Card` built inside the main window is slightly see-through so it catches that light; one built anywhere else stays solid. A panel you skin yourself with `UI:Nine(f, "card", ...)` on a page should call `UI:Glass(skin, parent)` to match. Text straight on the page, not on a card, sits in that light: keep it to the `text` and `dim` colours.
- **Text and icons:** `UI:Text(parent, size, color, kind, flags)`, `UI:Icon`, `UI:SetIcon`.
- **Buttons:** `UI:Button(parent, text, {style = primary|secondary|ghost|danger|warn|sign, icon, width, height, onClick, tooltip})`, `UI:IconButton`.
- **Inputs:** `UI:Input`, `UI:Search`, `UI:Toggle`, `UI:Dropdown`, `UI:OpenMenu`.
- **Lists:** `UI:List(parent, {rowHeight, createRow, updateRow, onClick, isSelected})` (virtual), `UI:Scroll(parent)` → `scroll, content` (call `scroll:SetContentHeight(h)`).
- **Small parts:** `UI:Pill(parent, text, color, {icon})`, `UI:Bar(parent, {height, color, text})`, `UI:ItemButton(parent, size)` (`:SetItem(idOrLink)`; tooltip and shift-link built in), `UI:ClassIcon`, `UI:Avatar(parent, size)` (`:SetClass`), `UI:Tabs(parent, items, onSelect)`, `UI:Empty(parent, text, icon)`, `UI:Divider`.
- **Chat:** `UI:Whisper(name)` opens a whisper to that player, ready to type.
- **People:** `UI:ResidentMenu(e)` opens the right-click menu for a roster member (profile, whisper, invite, copy name).
- **Modals:** `UI:Modal`, `UI:Confirm(title, text, onYes, yesText, style)`, `UI:Prompt(title, text, default, onAccept)`, `UI:CopyBox(title, text[, onImport])`.
- **Feedback:** `UI:Toast{title, text, icon, style = green|yellow|red|blue, duration, onClick, key}`, `UI:Tip(owner, title, lines)`, `UI:FadeIn`, `UI:Pulse`, `UI:Shadow`, `UI:EnableLinks(frame)`, `UI:InsertLink(link)`.

### 3.3 Theme (GF.Theme)

| Item | Values |
|---|---|
| Colours `T.c` | `bg0` (window), `bg1` (sidebar and header), `bg2` (cards), `bg3` (hover and inputs), `bg4`, `line`, `lineSoft`, `text`, `dim`, `faint`, `green` (neon accent), `greenDim`, `sign` (road-sign green), `yellow`, `yellowDim`, `red`, `redDim`, `pink`, `blue`, `blueDim`, `gold`, `purple` |
| Hex `T.hex` | `T:Wrap(colorName, s)` |
| Fonts `T.fonts` | `body` (FRIZQT), `head` (ARIALN; use it for headers, labels and numbers), `num`, `fancy`. Set them via `T:Font(fs, kind, size, flags)` or `UI:Text`. **Never SetText a FontString with no font** (it raises on Forever). |
| Textures `T.tex` | `white`, `glow`, `shadow`, `noise`, `hazard` (tileable yellow/black stripes), `bar`, `round6`, `round10`, `circle`, `pill`, `logo`, `welcome` (512×256 "Welcome to Greenfields" sign), `minimap`, `signGreen`, `signYellow`, `signRed`, `signBlue` (512×128 blank signs) |
| Icons `T.Icon(name)` | White 32px line icons, tinted with SetVertexColor. Pass the bare name to `UI:Icon` / `UI:SetIcon`. Available: `roster calendar dice check clipboard trophy hammer flame campfire eye gear close search chevron_down chevron_right chevron_left plus minus star star_fill crown skull coin sync bubble bell warning shield cross sword bow home filter trash megaphone clock lock export import heart bolt dot ring bag pin` |
| Game icons | Pass a full path (`"Interface\\Icons\\INV_Misc_Bag_10"`) or a fileID; they are trimmed automatically. |
| Roles `T.roles[role]` | `{label, icon, color}` for `tank`, `healer`, `melee`, `ranged`; order in `T.roleOrder` |
| Signup status `T.status[s]` | `{label, long, color, icon}` for `yes`, `late`, `maybe`, `bench`, `no`; order in `T.statusOrder` |

### 3.4 Visual quality bar ("it should look amazing")

**Layout and spacing**
- Every page starts with `UI:PageHeader`, puts its actions in the header via `header:AddAction`, and content goes in Cards.
- 16px gutters between cards; cards pad 12px.
- Use a two- or three-column layout where it reads well. Anchor columns to both edges so the page survives resizing.
- Row height: lists 28–36px, people rows 32–40px.

**Text**
- Section titles: uppercase `head` font.
- Body: sentence case.
- Names are always class-coloured.
- Numbers use the `head`/`num` font.

**Colour and icons**
- Use colour sparingly: green = good or primary, yellow = attention, red = bad.
- Icons are the media line icons. Game icons only for items, spells and professions.

**States and polish**
- Every list has an empty state with personality (`GF.Flavor.emptyStates` or your own line).
- Hover states on every interactive row. Tooltips explain anything non-obvious.
- No raw IDs or debug text on screen. Don't show anything the user can't act on.
- Keep the humour in subtitles, empty states, toasts and titles. Functional labels stay clear.

---

## 4. Testing

- **Syntax:** `tools\.venv\Scripts\python.exe tools\syntax_check.py`. It must report 0 problems for your files.
- **Harness:** a headless WoW-API mock harness is being built at `tools/harness/` (in parallel with the modules). Once it exists, `tools\.venv\Scripts\python.exe tools\harness\run.py` loads the whole addon into 3 simulated clients. Write code that a strict mock can run: real widget method names, real event names.

---

## 5. Cross-module public APIs (MUST implement exactly; other modules call these)

Every function must return safe defaults (an empty table, nil or 0) when there is no data, and must never error. Callers guard with `if GF.X and GF.X.Fn then`.

### GF.Raids (Modules/Raids*.lua)
- `GF.Raids:Upcoming(n)` → array of event docs, each with `.id`, sorted by `time` ascending. Includes events where `time > now - 3h`.
  - Fields: `{id, title, instance, size, time, duration, notes, leader, srLimit, created, lineup}`.
- `GF.Raids:Get(id)` → event doc (with `.id`) or nil.
- `GF.Raids:SignupsFor(id)` → array of `{player, char, class, role, status, note, t}`.
- `GF.Raids:MySignup(id)` → signup or nil.
- `GF.Raids:Lineup(id)` → `{groups = {[1] = {keys...}, ...}, bench = {keys...}}` or nil.
- `GF.Raids:Current()` → the event happening now (start − 30m to start + duration), or nil.
- `GF.Raids:SetSignup(eventId, status, role, note)` → ok, err. Signs the current player (or their main) up; `status` is one of `T.statusOrder`. Used by the Home dashboard's quick buttons.

### GF.SR (Modules/SoftRes*.lua)
- `GF.SR:ActiveSession()` → session doc (with `.id`) or nil.
- `GF.SR:ReservesFor(itemID)` → array of `{player, class, plus}` for the active session.
- `GF.SR:MyReserves()` → array of itemIDs in the active session.

### GF.Loot (Modules/Loot.lua)
- `GF.Loot:History(n)` → array, newest first: `{itemID, link, winner, t, instance, boss, how}`. `how` is `SR`, `MS`, `OS`, `ROLL` or `FREE`.
- `GF.Loot:CountFor(key)` → number of items awarded to that player (alts roll up to their main).
- `GF.Loot:SRWins(key)` → number of SR rolls won.

### GF.Attendance (Modules/Attendance.lua)
- `GF.Attendance:Percent(key, weeks)` → 0–100, or nil when there is no data. Alts roll up to their main.
- `GF.Attendance:Summary(key)` → `{attended, total, pct, streak, late, flakes, lastSeen}` or nil.
- `GF.Attendance:Raids(n)` → recent raid records, newest first.

### GF.Stats (Modules/Stats.lua, Modules/HallOfFame.lua)
- `GF.Stats:Value(key, statKey, scope)` → number. scope is `"all"` (default) or `"week"`.
- `GF.Stats:Leader(statKey, scope)` → `key, value` of whoever wears the crown, or nil until the leader clears its minimum (`CROWN_MIN` in Stats.lua). For `rank` stats, the value is nil (amounts are never exposed).
- `GF.Stats:Crown(statKey, scope)` → the board row wearing the crown, or nil. `Board` still lists everyone, so its first row may not have a crown yet.
- `GF.Stats:TitlesOf(key)` → array of title defs from GF.Titles that `key` currently holds (all-time), in catalogue order.
- `GF.Stats:Badges(key)` → array of `{stat, n, name}` milestone badges earned.

### GF.Profs (Modules/Professions.lua)
- `GF.Profs:CraftersOf(itemID)` → array of player keys that can craft an item with that output itemID.
- `GF.Profs:Skill(key, skillLine)` → rank, or 0.
- `GF.Profs:Recipes(key, skillLine)` → array of recipe spell IDs.

### GF.Buffs (Modules/Buffs*.lua)
- `GF.Buffs:Analyze(members)` → report.
  - `members` is an array of `{key, class, level}`.
  - Report: `{ cats = { [catKey] = { status = "class"|"camp"|"missing"|"na", providers = {keys}, camp = {keys} } }, plan = { fire = campfireKey, cook = key, assignments = { {player=, object=, buff=} } }, score = 0..100, missing = {catKeys}, notes = {strings} }`.
- `GF.Buffs:Providers(key)` → array of category keys that player can provide.

### GF.Feed (Modules/Feed.lua)
- `GF.Feed:Post(kind, text, opts)` broadcasts to the guild and records the post locally.
  - `kind` is one of: `level`, `loot`, `kill`, `wipe`, `title`, `badge`, `join`, `leave`, `death`, `camp`, `sr`, `raid`, `prof`, `wanted`, `bounty`, `misc`.
  - `opts`: `{icon, toast = bool, localOnly = bool, key = dedupeKey}`.
  - The text is plain and may contain item links and colour codes.
- `GF.Feed:Recent(n)` → array, newest first: `{kind, text, t, from, icon}`.

### GF.Nemesis (Modules/Nemesis*.lua)
- `GF.Nemesis:Board()` → `{ wanted = {entries}, dealt = {entries}, byName = {}, hunters = {rows}, hunterOf = {} }`. An entry is one enemy: `{name, race, raceName, class, sex, level, guild, status = "wanted"|"dealt"|"cold", bounty, open, spread, dogs, priors, victims, history, lastClaim, seen}`.
  Entries also carry `bodies` (open real deaths), `putUps = { {by, t, w, id}, ... }` (the open put-ups by hand, newest first), `byHand` (true when everything open was put up by hand) and `lastActive` (the latest death or put-up; the wanted list sorts by bounty, then this, then name). `priors`, `victims`, `lastDeath` and the "seen" fallback count real deaths only.
- Docs in `wanted`: a death `"<victim>:<time>"` `{k="d", v, e, r, rn, c, s, l, vl, g, z, t}` (`a=1` and `":<enemy>"` on the id for a killer's mate), a claim `"<hunter>:c:<time>"` `{k="c", by, e, kb, z, t}`, and a put-up by hand `"<adder>:m:<time>:<enemy>"` `{k="d", m=1, v=adder, e, t, w="wanted for" (plain, ≤80 bytes) or nil, r, rn, c, s, l, g all optional}`, never `vl`, `a` or `z`. A put-up is death-shaped so v1.4.1 accepts it and shows the poster. Until it updates, v1.4.1 counts it as if the adder had been killed: "Done over: <adder>" in the tooltip, maybe a spread point more on the bounty, "Last seen: <when it went up> (<adder>)", the enemy as the adder's nemesis (profile card, level 60 ceremony), and revenge (+1) if the adder collects. Nothing errors and nothing collects wrongly. New clients count it as 1 point with no spread, no dog act, no revenge, not a victim or a prior; a killing blow collects it with everything else open.
- `GF.Nemesis:PutUp(info)` → ok, reason, entry. `info = {name (required), race, raceName, class, sex, level, guild, why}`. The name goes through `:CleanName`; race is kept only if the mugshots have it, class only if they have it for that race (any class they have when there's no race), sex 2/3, `why` trimmed, `|` taken out, cut to 60 letters (and 80 bytes) on a UTF-8 boundary, a trailing `.`, `,`, `;` or `:` dropped (the sentences it goes in add their own; `!` and `?` stay). Reasons: `"noname"`, `"guildie"`, `"self"`, `"already"` (your put-up on them, or one of your alts', is open), `"daily"` (you or your alts put them up in the last 24 h, collected or taken down; taken down within 15 minutes of going up doesn't count), `"cap"` (ten open for you and your alts, or twenty put up on this WoW account in the last 24 h), `"notready"` (no identity, store, guild or roster yet), `"write"`. Snooze and battlegrounds don't stop it. Posts to the Watch (kind `wanted`, no toast; a "charge sheet" line instead of a "new face" one when they were already wanted) and fires `GF_WANTED_PUTUP(entry, id)`. `:PutUpCheck(name)` → nil, or the reason a put-up on them would be refused right now.
- `GF.Nemesis:TakeDown(name)` → how many of your own open put-ups on them came down. Down within 15 minutes of going up (`:CanRedo(name)`), they can go straight back up. `:TearDown(name)` (officers) takes everything open, put-ups included.
- `GF.Nemesis:TargetInfo(unit?)` → `{name, race, raceName, class, sex, level, guild}` for your target (or `unit`) when it's an enemy player, or nil and `"none"` | `"notenemy"` | `"hidden"`. Every value is Cleaned.
- `GF.Nemesis:CleanName(text)` → `"Randy"` from `"randy mcgee"` or `"Randy-Realm"`: first word, trailing punctuation dropped, letters only (no digits, punctuation or emoji), 2 to 12 letters and at most 36 bytes, a capital then lower case (ASCII, accented Latin-1 and Cyrillic letters), spelt the way the board or the street already knows them. nil when it isn't a name.
- `GF.Nemesis:PutUpRaces()` → race keys there are mugshots for; `:PutUpClasses(race)` → class files there are faces for with that race (every one there's any face for when race is nil); `:RaceName(key)` → "Night Elf".
- `GF.Nemesis:OpenPutUp(name?)` opens the "Put someone up" form (`GreenfieldsWantedPutUp`), filled from `name` or your enemy target.
- A look at someone you put up with no face (no race or class), or a wrong one, fills it in: your doc is rewritten once a session with what the client read, same id and time. Never in the first two minutes after a login or /reload unless this session put it up: the rewrite is newer than any tear-down, and a copy that missed one would put the poster back up for everyone.
- `GF.Nemesis.Sentence(text)` → the text with a full stop, unless it already ends in `.`, `!` or `?`.
- `GF.Nemesis:Get(name)` → entry or nil. `GF.Nemesis:NemesisOf(key)` → the entry that's killed that guildie (and their alts) the most, and how many times.
- `GF.Nemesis:HunterOf(key)` → `{key, points, claims, assists, revenge, best}` or nil (alts roll up to their main).
- `GF.Nemesis:Mug(entry)` → texture, left, right, top, bottom: the mugshot. `:Describe(entry)` → "Night Elf Rogue, level 34". `:PointsText(n)`.
- Fires `GF_WANTED_CHANGED` when the board moves, `GF_WANTED_ASK(report)` when a death wants an answer, `GF_WANTED_REPORTS` when the waiting list changes, `GF_WANTED_SNOOZE`, `GF_WANTED_DEATH(entry, docIds, why, crew, filed)` for your own death once it's up (crew = the killer's mates, entries; filed = put up from the question), `GF_WANTED_CLAIMED(entry, points, revenge)` when you collect, `GF_WANTED_SEEN(entry)` on a sighting, `GF_WANTED_PUTUP(entry, id)` when you put someone up by hand.
- `GF.Nemesis:Nearby()` → who's on the nearby list right now, the ones you can see first: `{ {name, p = entry, here, first, t, mark, by, zone}, ... }`. `here` = seen with your own eyes in the last 20 s; otherwise a guildie spotted them in your zone in the last minute (`by`, `zone`). `mark` is the raid mark a click puts on them (8 skull, 7 cross, ...), handed out in the order they turned up. Fires `GF_WANTED_NEAR(e)` when someone joins it. `:Rescan()` looks round again (the list does every second it's up).
- `GF.Nemesis:PopupShowing()` → true while a poster's up, so other popups (the Pugs rating card) wait their turn.
- Raid marks: `SetRaidTarget` is protected on this client (Midnight's changes) and `GetRaidTargetIndex` answers in secret, so Greenfields never calls either. Modules/NemesisNearby.lua puts a `SecureActionButtonTemplate` button over each row, set out of fights to `/targetexact <name>` and `/tm [@target,harm,nodead] !<mark>`. Those buttons are top-level and placed by hand, never anchored to the list, so the list itself stays an ordinary frame that can show and hide in a fight.

### GF.Sixty (Modules/Sixty*.lua)
- `GF.Sixty:Climb()` → `{ {l, t}, ... }` this character's levels from Core/Books.lua, oldest first, only ever up.
- `GF.Sixty:Of(key)` → `{t, p, f, s, n}` or nil: someone's 60 from their profile (yours from your own books).
- `GF.Sixty:Club()` → everyone on the roster at 60, dated first: `{key, t, p, f, s, n, place, me}`. `place` is the `n` they counted on the day, or the order here when every date is known. `:Next(n)` → the closest under 60, `{key, level}`. `:Count()` → at 60, on the roster.
- `GF.Sixty:Recap()` → everything the ceremony shows; `:Preview()` → the same with made-up numbers. `:Play()` plays yours; `:Queue(delay)` plays it once you're out of a fight and alive.
- `GF.Sixty:Heard(key, info)` → true when a guildie's 60 gets fireworks (Modules/Feed.lua calls it for the Watch's level-60 line and keeps its own sign when it says no).
- Fires `GF_SIXTY_CEREMONY(recap)`, `GF_SIXTY_HEARD(key, info, fresh)` and `GF_SIXTY_CHANGED`. Modules/SixtyUI.lua draws them and the Hall of Fame's Sixty Club tab (`GF.SixtyUI:BuildClub(parent)`, `:RenderClub(view)`).

### GF.Pugs (Modules/Pugs.lua, drawn by Modules/PugsUI.lua)
Pugs: players from outside the guild we've grouped with, rated Kudos (+1) or Pleb (-1) with up to 3 tags, and whispered on raid night (the Pug finder). A pug is their full name ("Randy McGee"; first names repeat on Forever), id = `IdOf(full)` (lower case, spaces to `_`). Anywhere below, `x` is a full name, an id or a Book entry. Pugs.lua only fires events; PugsUI.lua owns every toast, the rating card, the Pug finder panel and the Pugs tab.
- `:Book()` → `{ list = {entry}, byId = {} }`, stars order. An entry: `{id, name, first, guid, class, race, level, guild, where, last, seen, met, metOnly, kudos, pleb, n, stars, half, tier, oneWord, role, roleGuess, guessed, tags = {[bit] = n}, top = {bits}, kudosBy, plebBy, votes = {{by, key, voter, v, tg, t}}, mine = {v, tg, t, by}, newFace, ninja, warn, rang = {t, by}, bounced, replied = {t, text, yes}, noRing, saidNo}`. `noRing` is when they were marked Don't whisper (a timestamp; truthy means don't whisper). `saidNo` is when they said a plain no, there only while it's under `T.SAID_NO_DAYS` old. Unrated: `n = 0`, `stars`/`half` nil. `stars = 1 + 4 * (kudos + 0.5) / (n + 1)`, `half` rounds it to half stars; tier, filters and the Pug finder all go by `half`. One vote a family (a voter's main only when their profile's main claim is on the roster now; the main's own vote beats an alt's). What the Book trusts, worked out the same on every client:
  - A vote counts only while its voter is on the roster now: the bucket's key (`R:IsMember`) and, when the roster gives that first name a surname, the voter's full name too, so a namesake joining doesn't bring a leaver's votes back. A pug who's joined the guild drops out.
  - A vote older than 180 days (the dataset's `keepDays`) never counts.
  - Markers are `!clear:<pugId>:<authorKey>` (votes on that pug up to its `t` stop counting) and `!voter:<voterFullId>:<authorKey>` (that local's votes up to `t` stop counting), each `{ t }`. The id names its author, and the dataset's `canWrite` only lets that author write it (structural, so every client's digest agrees); the old two-part ids are invalid. Anyone can store their own, but the Book honours one only while its author (`Store:Rec("pugs", id).a`, which must match the id) is an officer, and goes by the newest officer marker per pug or voter.
- `:Get(x)`, `:IdOf(full)`, `:Tags()` → `{{bit, key, text, kind = "role"|"good"|"bad"}}` (bits never change), `:TagMask(bitsOrKeys...)`, `:TagInfo(x)`, `:TierOf(half, n)` → `{key = "superpleb"|"pleb"|"ok"|"good"|"great"|"none", text = "SuperPleb"|"Pleb"|"OK"|"Good"|"Great"|"Unrated", color}` (half 1.5 or less is SuperPleb, which takes at least two families' plebs and next to no kudos, so it's kept for the ones to avoid; 2 to 2.5 Pleb; 3 OK; 3.5 to 4 Good; 4.5 and up Great; none when unrated), `:StarsText(half)`, `:CountsText(e)`, `:Why(reason)` (a line for any reason below), `:Sort(list, "stars"|"seen"|"recent"|"name"|"most")`, `:Passes(e, {stars = "any"|"3"|"4"|"unrated"|"plebs", min, role, lvl60, search, class, mine})`.
- `:Settling()` → true for `T.SETTLE` seconds (120) after a real login (`PLAYER_ENTERING_WORLD` with isInitialLogin; `:OnEnterWorld(isInitialLogin)` starts it). A /reload keeps its SavedVariables, so it doesn't settle. Till then nothing rewrites my buckets, so a stale local copy (a crash that lost the SavedVariables, a second PC) can't go over the guild's newer one: Rate, Retract and Answer say `"settling"`, and the login's take-back of votes on people who've since joined the guild waits. The rating card waits too.
- `:CanRate(x[, v])` → ok, reason: `"noname"`, `"self"`, `"guildie"`, `"notmet"` (10 minutes together in the last 30 days, or now), `"clash"`, `"invalid"`, `"plebcap"` (15 new plebs a day). `:Rate(x, v, mask[, source])` → ok, reason: CanRate's reasons first, then `"settling"`, then `"invalid"` (a bad vote or mask, or the write didn't pass). `:Retract(x)` → true, or false with `"noname"`, `"none"`, `"other", byKey` (the family's vote is on another of your characters), `"settling"` or `"invalid"`. Officers: `:Clear(x)`, `:ClearVoter(voterFullId)` → ok, or false with `"notofficer"` or `"invalid"` (they write `!clear:<id>:<myKey>` and `!voter:<voterFullId>:<myKey>`).
- `:Met(days)` → my met records with `.id`, newest first. `:InMyGroup(x)`.
- Asks: `:Asks()` → `{ {id, t, z, secs, pugs = {ids}, people = {[id] = {n, c, l, r, secs}}, later} }`; `:Answer(askId, {[id] = {v, tg}}[, keepIds])` → ok, rated, refused (`{[id] = reason}`); false, 0, `{}` when there's no such ask. Anyone left out is skipped, bar `keepIds` (`{ids}` or `{[id] = true}`: the ones the card had no room for), who stay waiting on the Pugs tab (the ask's kept with just them, still muted, as after Later; with none left the ask goes); false, 0, `{[id] = "settling"}` while settling, and the ask keeps waiting. `:Later(askId)`, `:Drop(askId)`, `:Quiet(sec)` (no asks; a day by default, 0 undoes), `:Quieted()`, `:TestAsk()` (made up, `test = true`, nothing kept; Answer/Later/Drop ignore it).
- The Pug finder:
  - `:RingCandidates({min = 3|3.5|4.5, lvl60 = true, role, search, class, includeRung})` → entries, seen lately first (anyone with `.ninja` goes in unticked, `.warn` says why). Never anyone with `noRing` or `saidNo`, or in my group; `includeRung` keeps the ones whispered or bounced lately. An `"unsure"` one (Unconfirmed: no echo came back) is a candidate.
  - `:RingMessage({role})` → one line with `{first}` in it, from the next listed raid: its day and server time, or "..., on now." once it's started.
  - `:CanRing()` → ok, reason. `:Ring(ids, text)` → sent, reason (`"none"|"lockdown"|"gate"|"blocked"|"combat"|"cap"|"notmanager"`), leftIds, skippedIds. From a click only: up to `T.RING_BATCH` whispers to the full names, all inside the click. Each id is checked again at the send: anyone with a whisper status now (bar `"unsure"`: the officer's ticked them again on purpose), Don't whisper, a no this week, offline lately or in my group is skipped (in skippedIds, never in leftIds). Callers that read three values still work.
  - A whisper is stamped as whispered here at the send (status `"sent"`), but the guild only hears it (PR `r`) once it's known to have got there: a reply, a bounce or the server's echo (`CHAT_MSG_WHISPER_INFORM`, matched on its arg-12 GUID first). 3 s after the send, short of every answer, `T.RING_BATCH` drops to 1 for the session. `T.RING_ECHO` (8 s) after the send, whatever's still `"sent"` never echoed back: it's taken back here (no stamp, its place in the 6-hour cap given back, never shared), `ring.live[id] = {s = "unsure", t}`, `GF_PUG_RING(id, "unsure")` for each, then `GF_PUG_RING(nil, "undone", ids, "quiet")`. Unsure ones are never ticked again by themselves; an officer can tick them on purpose. When the game knocks the batch back (`ADDON_ACTION_BLOCKED`) it's taken back straight away: `GF_PUG_RING(id, "undone")` for each, then `GF_PUG_RING(nil, "undone", ids, "blocked")`. A late echo or answer to a taken-back whisper stamps it again and shares it.
  - `:RingStatus(x)` → `"sent"|"got"|"bounced"|"replied"|"keen"|"unsure"|nil` (shown as Sent, Delivered, Offline, Replied, Yes, Unconfirmed), `{t, by, text}` (this session's word lasts `T.RING_GAP`, a bounce `T.BOUNCE_GAP`). `"unsure"`: I whispered them and no echo came back, so it's taken back; it's the last word (someone else's whisper or a reply goes first). `:MarkKeen(x)` (Mark as yes) → ok.
  - Replies: `GF.Pugs.ReplyKind(text)` → `"stop"|"no"|"yes"|nil`; `GF.Pugs.Classify(text)` → yes, no (yes: `"yes"`; no: `"no"` or `"stop"`). The text's lower-cased, apostrophes dropped, `+` spaced out and anything else that isn't a letter or digit made a space; phrases match whole words. In order: a hard no (stop, not interested, leave me alone, dont whisper, go away, piss off, f off, get stuffed, rack off and the like) is `"stop"`; "yeah nah" anywhere is `"no"`; a go-word (keen, inv, invite, omw, on my way, `+`, `1`, nah yeah, send it, sign me up, im in, count me in) is `"yes"`; a not-now (next time, next week, another time, maybe later, not tonight, not today, cant tonight, cant make, cant do, rain check, busy, not this time, some other time, no thanks, nah thanks) is `"no"`; a reply that opens with nah, nope, nup or no is `"no"` unless it opens with a yes phrase ("no worries", "no dramas" and the like); then any yes word (yes, yeah, yep, y, sure, ok, np, sweet, defs, inbound and the like) or yes phrase (no worries, no dramas, no probs, no rush, sounds good, lets go, for sure and the like) is `"yes"`; then any no, nah, nope or nup is `"no"`; else nil. `"no"` stamps `saidNo` and the guild hears it (PR `s`): off the Pug finder for `T.SAID_NO_DAYS` (7). `"stop"` is Don't whisper (PR `n`, 180 days). `"yes"` marks them as a yes (status `"keen"`); nil is just a reply.
  - Officers: `:NoRing(x)` (Don't whisper) → ok, or false with `"invalid"` or `"notofficer"` (the guild's told, PR `n`). `:RingAgain(x)` (Allow whispers) → ok, or false with `"invalid"` or `"notofficer"`: back on the Pug finder now. Clears Don't whisper, the said-no, their reply, the whispered stamp and this session's word on them here, and tells the guild (PR `c`, heard from officers only), who clear the same four stamps and their own session's word.
  - `:InviteKeen(ids)` (Invite who said yes) → sent, reason, needRaid. As many as there's room for, less the invites still out (sent in the last 2 minutes and not in the group yet). Reasons: `"none"`, `"notlead"`, `"gate"`, `"full"` (a party that can't take the rest: needRaid true), `"raidfull"` (a raid with no room: needRaid false), `"solofull"` (solo with more than 4 who said yes: needRaid false, there's no group to make a raid of yet). A raid's room is the next listed raid's size, or 40. `:Invite(x)` → ok, reason (`"gate"`, `"noname"`, `"here"`, `"notlead"`, or the client's own).
- Plumbing for tests: `:Scan()`, `:EndSession(reason)` → ask or nil, `:Prune()` (also drops said-no stamps past `T.SAID_NO_DAYS`), `GF.Pugs.T` (tunables: MIN_SECS, OUT_GRACE, INST_GRACE, VOTE_GAP, ASK_TTL, MET_DAYS, SCAN, RING_GAP, BOUNCE_GAP, RING_BATCH, RING_CAP, PLEB_DAY, BUCKETS, BUCKET_MAX, SAID_NO_DAYS, SETTLE, RING_ECHO), `GF.Pugs.session` (`{started, inInstance, z, members = {[id] = {secs, lastSeen, joined}}}`), `GF.Pugs.ring` (this session's whisper word: `live = {[id] = {s, t, text, b}}` (s `"unsure"` once no echo came back), `undone`, `batches`, `blocked`), `GF.Pugs.diag`, `GF.Pugs.ValidDoc(id, data)`, `GF.Pugs.MatchRung(name, guid, onlyLive)`.
- The run survives a /reload or a crash: back in a group with someone from the saved run still in it (by GUID with `C_PartyInfo.IsGUIDInGroup`, else by full name), the run's picked up however long the gap. Grouped and back within `T.OUT_GRACE`, it's picked up too. Otherwise a run left behind gets its ask now.
- Saved: `GF.db.pugs = {rang, bounced, replied, noRing, saidNo, seen, log, pleb}` (account-wide), `GF.cdb.pugs = {met, asks, live, quietUntil}` (character).
- The dataset: `pugs`/`pg`, `batch = 3` (a full bucket doc can reach about 5 KB on the wire, so three to an update keeps a sync from holding up every other message).
- Timers: everything Pugs waits on (both files) shares one live C_Timer: `GF.Pugs.Soon(key, sec, fn)` (a debounce, like `GF:Debounce`) and `GF.Pugs.After(sec, fn)` (like `GF:After`).
- Fires `GF_PUGS_CHANGED` (debounced), `GF_PUG_ASK(ask)` when a run ends with someone to ask about, `GF_PUG_RATED(entry, v, source)` (source `"menu"`, `"ask"` or whatever the caller passed), `GF_PUG_REFUSED(id, reason, source)` (the unit menu), `GF_PUG_REPLIED(entry, yes)`, `GF_PUG_RING(id, status, detail)` per pug with status `"sent"|"got"|"bounced"|"replied"|"keen"|"undone"|"unsure"`, and `GF_PUG_RING(nil, kind, detail[, cause])` for `"sent"` (detail: the batch's ids), `"undone"` (detail: the ids taken back; cause `"blocked"` or `"quiet"`), `"batch"` (RING_BATCH dropped), `"blocked"`, `"stamps"` (a PR came in), `"state"` (the chat restriction changed).
- Settings: `pugAsk`, `tooltipPugs`, `pugMenu` (the Kudos/Pleb entries on Blizzard's party and raid menus; off until tried in game). Slash: `/gf pugs` (the tab: `UI:OpenMain("roster", "pugs")`), `/gf pugs test` (`GF.PugsUI:ShowTest()` or `:Present(Pugs:TestAsk())`), `/gf pugs find` (the Pug finder: `GF.PugsUI:OpenRing()`), `/gf pugs quiet`.

### GF.PugsUI (Modules/PugsUI.lua)
- `GF.PugsUI:BuildView(parent)` → the Pugs tab's view, a frame filling `parent` (Modules/Residents.lua builds it the first time the tab's picked and keeps it as `page.views.pugs`). The view's contract: `v:Render(reset)` redraws it (`reset` scrolls back to the top), `v:Subtitle()` → the page header's line, `v:OnShow()` and `v:OnHide()` (it shuts its menu and tooltip) as the tab comes and goes, and `v.onSubtitle(text)`, set by the page, which the view calls after a render so the header keeps up.
- `GF.PugsUI:Waiting()` → how many asks are waiting (the tab's count and the sidebar badge).
- `GF.PugsUI:Present(ask[, {force = true}])` → shown. Puts the rating card up for an ask. It waits out a fight, a chat lockdown, the login settle, the 60 ceremony, a Most Wanted poster and another card, and looks again every 5 s; a card held back only comes up if its ask is still waiting, Not today isn't on and `pugAsk` is. `force` (a click asked for it) skips the wait. A fight starting takes an open card down (not a Later), and it comes back after with its picks.
- `GF.PugsUI:ShowTest()`: the card with made-up pugs; nothing's saved.
- `GF.PugsUI:OpenRing()` → the Pug finder panel, filtered the way the Pugs tab is. Already up, it comes to the front as it is (message, ticks, the last result).

### GF.Muster (Modules/Muster.lua)
The roster as text for the guild's raid sign-up site, which can't be reached from the game: an officer copies it here and pastes it there. The format is in the file's header and the site's reader has to change with it.
- `GF.Muster:RosterText()` → text, read, total: every roster row the client let us read (namesakes each get a line), and how many the client says the guild has, so `total > read` means a short copy. nil, `"noguild"` or `"empty"` when there's nothing to write. No notes, zones or online flags.
- `GF.Muster:ShowRoster()` → shown: the copy box (it says so when the copy's short), or a toast saying why not. `/gf muster` and the officers' export button on Residents call it.

### GF.UI (Modules/Residents.lua)
- `GF.UI:OpenProfile(key)` opens the profile view for a player.
- The Residents page (`roster`) takes an arg: `UI:ShowPage("roster", "pugs")` or `UI:OpenMain("roster", "pugs")` goes straight to the Pugs tab, `"residents"` to Residents. With none, a fresh open lands on Residents and a refresh stays on the tab that's up.
- The Residents agent implements it by registering a hidden page `profile` and calling `UI:ShowPage("profile", key)`.
