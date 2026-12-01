--[[ Greenfields - Modules/Nemesis.lua
     Most Wanted. When an enemy player kills a guildie their mugshot goes up on every pole in
     Greenfields with a price on it, and the guildie who drops them collects. The page, the posters
     and the popups are Modules/NemesisUI.lua.

     There's no combat log on Forever, so nobody's told who killed them. This file keeps a short
     memory of the enemy players it can see (nameplates, your target, mouseover, and who's got you
     targeted), looks again just after you die (your killer's usually still standing over you), and
     asks the death recap when the client has one. It only names someone it has good reason to, and
     the victim can take a poster down ("Wasn't them").

     It asks before anything goes up (the setting wantedAsk, on by default): the poster drops as a
     question, "Put them up?", because if you started it, it was a fair fight. Unanswered, the report
     waits a day on the Most Wanted page. Snooze (N:Snooze) quiets it for a while: your deaths and
     sightings are left alone, though a kill on someone wanted still collects. In battlegrounds and
     arenas it sits out entirely: no posters, no collecting, no sightings.

     Jumped by a pack: everyone clearly in on it (had you targeted, was your target, or shows up hitting
     you in the death recap) gets a poster and a point for the body, not just whoever landed the blow.

     Points: 1 a body, +1 for every different guildie they've done, +1 for each dog act (10 or more
     levels under them). A killing blow collects every point since the last one; revenge is worth 1
     more, and a hand in the kill (the honour) is worth 1.

     Put up by hand (N:PutUp): no death needed, a guildie just says so ("we've got mates on Alliance").
     It's one point on their head, the same as a body but never a different guildie or a dog act; it
     isn't a body (not a victim, not a prior, no revenge, not a sighting), but it makes them wanted and
     a killing blow collects it along with anything else open. Ten up at once and twenty a day for each
     person (alts count as their main; the day's count is per WoW account), one per enemy a day. Taken
     down within 15 minutes (a wrong pick) it can go straight back up. Snooze and battlegrounds don't
     stop it: it's on purpose. Names are cleaned the way the game writes them (one word, letters only,
     a capital then small, accented and Cyrillic letters too). The adder's own look at them fills in a
     face that's missing or wrong, once a session, and never in the first two minutes after a login or
     /reload (a copy that missed an officer's tear-down could otherwise put the poster back up).

     Data: the replicated dataset "wanted" (code "wn"), one doc per thing that happened:
       death  "<victim>:<time>"     { k = "d", v = victim, e = enemy, r = race key, rn = race name,
                                      c = class file, s = sex (2 male, 3 female), l = level,
                                      vl = victim's level, g = guild, z = zone, t = time }
              "<victim>:<time>:<enemy>"   the same, a = 1, for each of the killer's mates
       put-up "<adder>:m:<time>:<enemy>"  { k = "d", m = 1, v = adder, e = enemy, t = time,
                                      w = "wanted for" (plain, 80 bytes at most) or nil,
                                      r, rn, c, s, l, g as a death has them, all optional; never vl, a, z }
              Death-shaped on purpose: v1.4.1 takes it and shows the poster, but until it updates it
              counts it as if the adder had been killed: "Done over: <adder>" in the tooltip, maybe a
              spread point more on the bounty, "Last seen: <when it went up> (<adder>)" as if the adder
              had seen them, the enemy as the adder's nemesis (profile card, level 60 ceremony), and
              revenge (+1) if the adder collects. Nothing errors and nothing collects wrongly.
       claim  "<hunter>:c:<time>"   { k = "c", by = hunter, e = enemy, kb = 1 for the killing blow
                                      (nil for a hand in it), z = zone, t = time }
     Only the victim (or adder) writes a death and only the hunter a claim; an officer can tear a
     poster down, put-ups included. Every client works the same board out of the same docs.

     Op "WS" { e = enemy, z = zone }: a wanted enemy's been spotted (guild, throttled per enemy).

     Public:
       N:Board() -> { wanted = {entries}, dealt = {entries}, byName = {}, hunters = {rows} }
       N:Get(name) -> entry      N:NemesisOf(key) -> entry, times      N:HunterOf(key) -> row
       N:Mug(entry) -> texture, left, right, top, bottom
       N:Describe(entry) -> "Night Elf Rogue, level 34"     N:PointsText(n) -> "5 points"
       N:LastSeen(entry) -> { t, z, by } or nil             N:Retract(id), N:TearDown(name)
       N:Reports() -> the reports waiting on you            N:File(id, leaveOff), N:Drop(id)
       N:Preview(report[, who]) -> the poster as it'd be     N:Snooze(sec), N:Snoozed() -> seconds left
       N:TargetInfo(unit?) -> { name, race, raceName, class, sex, level, guild } or nil, "none" |
           "notenemy" | "hidden"                          (your target, when it's an enemy player)
       N:CleanName(text) -> "Randy" from "randy mcgee" / "Randy-Realm", spelt the way the board knows them
       N:PutUp(info) -> ok, reason, entry     info = { name, race, raceName, class, sex, level, guild, why }
           reasons: "noname" | "guildie" | "self" | "already" | "daily" | "cap" | "notready" | "write"
       N:TakeDown(name) -> how many of my own put-ups on them came down
       N:CanRedo(name) -> my put-up on them is under 15 minutes old (down now, it can go back up)
       N:PutUpRaces() -> { race keys the mugshots have }   N:PutUpClasses(race) -> { class files }
       N:RaceName(key) -> "Night Elf"
       N:PutUpCheck(name) -> nil, or the reason a PutUp on them would be refused right now
       N.Sentence(text) -> text with a full stop, unless it already ends in . ! or ?
     An entry on the board also has bodies (open real deaths), putUps = { {by, t, w, id} } (the open
     put-ups, newest first), byHand (everything open was put up by hand) and lastActive.
     Fires GF_WANTED_CHANGED when the board moves, GF_WANTED_ASK(report) when a death wants an
     answer, GF_WANTED_REPORTS when the waiting list changes, GF_WANTED_SNOOZE, and
     GF_WANTED_PUTUP(entry, id) when I put someone up. ]]

local _, GF = ...
local API, U = GF.API, GF.Util
local CleanString, CleanNumber, Readable = API.CleanString, API.CleanNumber, API.Readable
local type, pairs, ipairs, tostring, tonumber = type, pairs, ipairs, tostring, tonumber
local max, floor = math.max, math.floor
local tsort, concat = table.sort, table.concat

local N = GF:NewModule("Nemesis")
GF.Nemesis = N

local DATA = "wanted"
local KEEP_DAYS = 120
local WITNESS = 30          -- an enemy seen this long before a death can still be the one
local AIMED = 12            -- someone with you targeted this long before you dropped was in it
local LOOKS = { 0.3, 1.2, 2.6 }   -- look round again this long after dying
local DECIDE = 3.2
local DEALT_DAYS = 7        -- a dealt-with poster stays on the wall this long
local SIGHT_GAP = 300       -- per enemy: one sighting alert, and one broadcast, every 5 minutes
local CLAIM_GAP = 8         -- a killing blow and its honour line this close together are one kill
local DOG_LEVELS = 10       -- picking on someone this many levels under you is a dog act
local REVENGE, ASSIST = 1, 1
local CREW_MAX = 4          -- a pack bigger than the killer and four mates is a raid, not a gank

local function G(name) return rawget(_G, name) end

--- pcalls a client global; the results are raw, so Clean whatever's used.
local function call(fname, ...)
    local f = G(fname)
    if type(f) ~= "function" then return nil end
    local ok, a, b, c, d, e, f2, g = pcall(f, ...)
    if not ok then return nil end
    return a, b, c, d, e, f2, g
end

local function settings() return GF.db and GF.db.settings or {} end

--- In a battleground or an arena, Most Wanted sits it out.
local function inBattle()
    local t = API.InstanceInfo().type
    return t == "pvp" or t == "arena"
end
N.InBattle = inBattle

--- Snoozed until a server time, account-wide, so it lasts through a reload or a switch to an alt.
function N:Snooze(sec)
    if type(GF.db) ~= "table" then return end
    sec = tonumber(sec)
    GF.db.wantedSnooze = (sec and sec > 0) and (API.ServerTime() + floor(sec)) or nil
    GF:Fire("GF_WANTED_SNOOZE")
end

--- Seconds of snooze left, or nil.
function N:Snoozed()
    local u = type(GF.db) == "table" and tonumber(GF.db.wantedSnooze)
    if not u then return nil end
    local left = u - API.ServerTime()
    if left <= 0 then
        GF.db.wantedSnooze = nil
        return nil
    end
    return left
end

local function plainField(v, n)
    return v == nil or (type(v) == "string" and Readable(v) and #v <= n and not v:find("|", 1, true))
end

--- "Being Alliance" -> "Being Alliance.", but "Ganked me!" stays as it is.
local function sentence(s)
    s = tostring(s or "")
    if s == "" or s:find("[%.!%?]$") then return s end
    return s .. "."
end
N.Sentence = sentence

-- what the client says it saw, kept for /gf doctor
local diag = { deaths = 0, named = 0, reads = 0, hidden = 0, recap = "not asked", why = "none yet", claims = 0, kbHidden = 0,
               clicks = 0, blocked = "nothing" }
N.diag = diag

-------------------------------------------------------------------------------
-- Race and class
-------------------------------------------------------------------------------
--- "NightElf" / "Night Elf" / "SkyborneHighOrder" -> "nightelf" / "skyborne"
local function raceKey(token)
    if type(token) ~= "string" or not Readable(token) then return nil end
    local low = token:lower():gsub("[^a-z]", "")
    if low == "" then return nil end
    if low:find("sky", 1, true) then return "skyborne" end
    return low
end

local RACE_NAMES = { human = "Human", dwarf = "Dwarf", nightelf = "Night Elf", gnome = "Gnome", skyborne = "Skyborne" }

function N:Describe(p)
    if type(p) ~= "table" then return "" end
    local parts = {}
    local race = p.raceName or RACE_NAMES[p.race or ""]
    if race then parts[#parts + 1] = race end
    if p.class then parts[#parts + 1] = API.ClassName(p.class) or U.Capitalize(p.class:lower()) end
    local s = concat(parts, " ")
    if p.level == -1 then
        s = s ~= "" and (s .. ", level ??") or "Level ??"
    elseif type(p.level) == "number" and p.level > 0 then
        s = s ~= "" and (s .. ", level " .. p.level) or ("Level " .. p.level)
    end
    return s ~= "" and s or "Nobody got a good look"
end

function N:PointsText(n)
    n = tonumber(n) or 0
    return n == 1 and "1 point" or (n .. " points")
end

--- The mugshot for an entry: texture, then its texcoords on the sheet.
function N:Mug(p)
    local A = GF.WantedArt
    if not A or type(p) ~= "table" then return nil end
    local sex = p.sex == 3 and "f" or "m"
    local m = p.race and p.class and A.mugs[p.race .. "_" .. p.class:lower() .. "_" .. sex]
    if not m then
        -- nobody got a look (or a face we haven't drawn): one of the hoods, picked by name so it sticks
        local pool = sex == "f" and { "unknown_f", "unknown_mask", "unknown_sack" } or { "unknown_m", "unknown_sack", "unknown_mask" }
        local h = 0
        for i = 1, #(p.name or "") do h = (h * 31 + p.name:byte(i)) % 997 end
        m = A.mugs[pool[(h % #pool) + 1]] or A.mugs.unknown_m
    end
    if not m then return nil end
    local tex = A.sheets[m[1]]
    if not tex then return nil end
    return tex, m[2], m[3], m[4], m[5]
end

-------------------------------------------------------------------------------
-- The board: worked out from the docs, the same on every client
-------------------------------------------------------------------------------
local board

function N:Invalidate()
    board = nil
    GF:Debounce("wanted-changed", 0.3, function() GF:Fire("GF_WANTED_CHANGED") end)
end

local function mainOf(key)
    local R = GF.Roster
    if R and R.MainOf and type(key) == "string" then
        local ok, m = pcall(R.MainOf, R, key)
        if ok and type(m) == "string" then return m end
    end
    return key
end

local function byTime(a, b)
    if a.t ~= b.t then return a.t < b.t end
    return tostring(a.v or a.by) < tostring(b.v or b.by)
end

--- A kill on someone 10 or more levels under them. Classic shows a level that far above you as
-- "??" (stored as -1), which is exactly that.
local function dogAct(d)
    if type(d.vl) ~= "number" or d.vl <= 0 or type(d.l) ~= "number" then return false end
    if d.l == -1 then return true end
    return d.l > 0 and d.l - d.vl >= DOG_LEVELS
end

--- Open deaths -> points, how many different guildies, how many dog acts. A put-up by hand (m) is
-- its point and nothing else: nobody was done over, so it's no guildie and no dog act.
local function pointsFor(deaths)
    local pts, seen, spread, dogs = 0, {}, 0, 0
    for _, d in ipairs(deaths) do
        pts = pts + 1
        if not d.m then
            local v = mainOf(d.v)
            if not seen[v] then seen[v] = true; spread = spread + 1 end
            if dogAct(d) then dogs = dogs + 1 end
        end
    end
    return pts + max(0, spread - 1) + dogs, spread, dogs
end
N.PointsFor = pointsFor

local function localState()
    if not (GF.gdb and GF.gdb["local"]) then return nil end
    local l = GF.DB and GF.DB.Local and GF.DB:Local("Nemesis")
    if type(l) ~= "table" then return nil end
    l.seen = type(l.seen) == "table" and l.seen or {}
    return l
end

local function buildBoard()
    local all = GF.Store and GF.Store:All(DATA) or {}
    local byName, order = {}, {}
    for id, d in pairs(all) do
        if type(d) == "table" and type(d.e) == "string" and type(d.t) == "number" then
            local p = byName[d.e]
            if not p then
                p = { name = d.e, deaths = {}, claims = {}, victims = {} }
                byName[d.e] = p
                order[#order + 1] = p
            end
            -- copies: synced docs are never written to
            if d.k == "d" and type(d.v) == "string" then
                p.deaths[#p.deaths + 1] = { id = id, t = d.t, v = d.v, l = d.l, vl = d.vl, r = d.r, rn = d.rn,
                    c = d.c, s = d.s, g = d.g, z = d.z, a = d.a, m = d.m, w = d.w }
            elseif d.k == "c" and type(d.by) == "string" then
                p.claims[#p.claims + 1] = { id = id, t = d.t, by = d.by, kb = d.kb, z = d.z }
            end
        end
    end

    local hunters = {}
    local function hunter(key)
        local m = mainOf(key)
        local h = hunters[m]
        if not h then
            h = { key = m, points = 0, claims = 0, assists = 0, revenge = 0, best = 0 }
            hunters[m] = h
        end
        return h
    end

    local now = API.ServerTime()
    local seenLocal = localState()
    seenLocal = seenLocal and seenLocal.seen or {}
    local wanted, dealt = {}, {}
    for _, p in ipairs(order) do
        tsort(p.deaths, byTime)
        tsort(p.claims, byTime)
        local real = 0
        for _, d in ipairs(p.deaths) do
            -- the latest look at them wins (a put-up's look counts: someone had them targeted)
            p.race = d.r or p.race
            p.raceName = d.rn or p.raceName
            p.class = d.c or p.class
            p.sex = d.s or p.sex
            p.guild = d.g or p.guild
            if type(d.l) == "number" and d.l ~= 0 then p.level = d.l end
            p.lastActive = d.t
            -- a put-up isn't a body: no victim, no prior, and nobody saw them anywhere
            if not d.m then
                real = real + 1
                p.lastDeath, p.lastZone, p.lastVictim = d.t, d.z or p.lastZone, d.v
                local v = mainOf(d.v)
                p.victims[v] = (p.victims[v] or 0) + 1
            end
        end
        p.priors = real
        -- one kill can bring a killing blow and that same hunter's honour line: it's the kill, not both
        local kbs = {}
        for _, c in ipairs(p.claims) do
            if c.kb then kbs[#kbs + 1] = c end
        end
        local function ownKill(c)
            local m = mainOf(c.by)
            for _, k in ipairs(kbs) do
                if mainOf(k.by) == m and math.abs(k.t - c.t) <= CLAIM_GAP then return true end
            end
            return false
        end
        -- deaths and claims together, oldest first: a killing blow settles everything open
        local open, di = {}, 1
        p.history = {}
        local lastKB
        for _, c in ipairs(p.claims) do
            while di <= #p.deaths and p.deaths[di].t <= c.t do
                open[#open + 1] = p.deaths[di]
                di = di + 1
            end
            if c.kb then
                if #open > 0 then
                    local pts = pointsFor(open)
                    local hm, revenge = mainOf(c.by), false
                    for _, d in ipairs(open) do
                        if not d.m and mainOf(d.v) == hm then revenge = true break end
                    end
                    local h = hunter(c.by)
                    h.points = h.points + pts + (revenge and REVENGE or 0)
                    h.claims = h.claims + 1
                    if revenge then h.revenge = h.revenge + 1 end
                    if pts > h.best then h.best = pts end
                    lastKB = { by = c.by, t = c.t, points = pts, revenge = revenge, z = c.z, helpers = {} }
                    p.history[#p.history + 1] = lastKB
                    open = {}
                end
            elseif not ownKill(c) and (#open > 0 or (lastKB and c.t - lastKB.t <= 20)) then
                -- a hand in it, while there's a price on them (or just as it's paid)
                local h = hunter(c.by)
                h.assists = h.assists + 1
                h.points = h.points + ASSIST
            end
        end
        -- who helped on each collection: anyone else's honour within 20 s either side of it
        for _, k in ipairs(p.history) do
            local km, named = mainOf(k.by), {}
            for _, c in ipairs(p.claims) do
                local m = mainOf(c.by)
                if not c.kb and m ~= km and not named[m] and math.abs(c.t - k.t) <= 20 then
                    named[m] = true
                    k.helpers[#k.helpers + 1] = c.by
                end
            end
        end
        while di <= #p.deaths do
            open[#open + 1] = p.deaths[di]
            di = di + 1
        end
        p.open = open
        p.bounty, p.spread, p.dogs = pointsFor(open)
        p.pack = 0          -- the open bodies they had a hand in rather than the killing blow
        p.bodies = 0        -- the open ones that are bodies, not put-ups
        p.putUps = {}       -- the open put-ups, newest first
        for _, d in ipairs(open) do
            if d.a then p.pack = p.pack + 1 end
            if d.m then
                p.putUps[#p.putUps + 1] = { by = d.v, t = d.t, w = d.w, id = d.id }
            else
                p.bodies = p.bodies + 1
            end
        end
        tsort(p.putUps, function(a, b)
            if a.t ~= b.t then return a.t > b.t end
            return a.by < b.by
        end)
        p.byHand = #open > 0 and p.bodies == 0
        p.lastClaim = p.history[#p.history]
        local spot = seenLocal[p.name]
        if type(spot) == "table" and type(spot.t) == "number" and (not p.lastDeath or spot.t > p.lastDeath) then
            p.seen = { t = spot.t, z = spot.z, by = spot.by }
        elseif p.lastDeath then
            p.seen = { t = p.lastDeath, z = p.lastZone, by = p.lastVictim }
        end
        if #open > 0 then
            p.status = "wanted"
            wanted[#wanted + 1] = p
        elseif p.lastClaim and now - p.lastClaim.t < DEALT_DAYS * 86400 then
            p.status = "dealt"
            dealt[#dealt + 1] = p
        else
            p.status = "cold"
        end
    end
    tsort(wanted, function(a, b)
        if a.bounty ~= b.bounty then return a.bounty > b.bounty end
        -- then whoever's been in the news latest: a body or a put-up
        if (a.lastActive or 0) ~= (b.lastActive or 0) then return (a.lastActive or 0) > (b.lastActive or 0) end
        return a.name < b.name
    end)
    tsort(dealt, function(a, b) return a.lastClaim.t > b.lastClaim.t end)
    local rows = {}
    for _, h in pairs(hunters) do rows[#rows + 1] = h end
    tsort(rows, function(a, b)
        if a.points ~= b.points then return a.points > b.points end
        if a.claims ~= b.claims then return a.claims > b.claims end
        return a.key < b.key
    end)
    return { wanted = wanted, dealt = dealt, byName = byName, hunters = rows, hunterOf = hunters }
end

function N:Board()
    if not board then
        local ok, b = GF:Safe("wanted:board", buildBoard)
        board = ok and b or { wanted = {}, dealt = {}, byName = {}, hunters = {}, hunterOf = {} }
    end
    return board
end

function N:Get(name)
    if type(name) ~= "string" then return nil end
    return self:Board().byName[name]
end

function N:HunterOf(key)
    if type(key) ~= "string" then return nil end
    return self:Board().hunterOf[mainOf(key)]
end

--- The enemy who's had this guildie (and their alts) the most -> entry, times.
function N:NemesisOf(key)
    if type(key) ~= "string" then return nil end
    local m = mainOf(key)
    local best, bestN, bestT = nil, 0, 0
    for _, p in pairs(self:Board().byName) do
        local n = p.victims[m] or 0
        local t = p.lastDeath or 0
        if n > bestN or (n == bestN and n > 0 and (t > bestT or (t == bestT and p.name < best.name))) then
            best, bestN, bestT = p, n, t
        end
    end
    return best, bestN
end

function N:LastSeen(p) return type(p) == "table" and p.seen or nil end

-------------------------------------------------------------------------------
-- Writing
-------------------------------------------------------------------------------
--- "<author>:..." is how every doc id starts.
local function ownsId(author, id)
    return type(author) == "string" and type(id) == "string" and id:sub(1, #author + 1) == author .. ":"
end

--- A field as it may be stored: plain text no longer than n, or nil.
local function fit(v, n)
    if type(v) == "string" and Readable(v) and #v <= n and not v:find("|", 1, true) then return v end
    return nil
end

local NAME_MAX = 36   -- bytes: twelve letters of a name can run to two bytes each

local function validDoc(id, d)
    if type(d) ~= "table" or type(d.t) ~= "number" or type(d.e) ~= "string" then return false end
    if #d.e < 2 or #d.e > NAME_MAX or d.e:find("[|:]") then return false end
    if not plainField(d.z, 64) then return false end
    if d.k == "d" then
        -- a put-up by hand: m = 1, maybe what they're wanted for, and nobody's level or a mate's mark
        if not (d.m == nil or d.m == 1) or not plainField(d.w, 80) then return false end
        if d.m == 1 and (d.a ~= nil or d.vl ~= nil) then return false end
        return type(d.v) == "string" and plainField(d.r, 24) and plainField(d.rn, 32) and plainField(d.c, 16)
            and plainField(d.g, 48) and (d.s == nil or d.s == 2 or d.s == 3)
            and (d.l == nil or type(d.l) == "number") and (d.vl == nil or type(d.vl) == "number")
            and (d.a == nil or d.a == 1)
    end
    if d.k == "c" then return type(d.by) == "string" and (d.kb == nil or d.kb == 1) end
    return false
end

GF.Store:Define({
    name = DATA, code = "wn", owner = "shared", keepDays = KEEP_DAYS,
    canWrite = function(author, id, new, old)
        if type(id) ~= "string" then return false end
        if new then
            if type(new) ~= "table" then return false end
            local who = new.k == "c" and new.by or new.v
            return author == who and ownsId(author, id)
        end
        if old then
            local who = old.k == "c" and old.by or old.v
            return author == who or GF.Roster:IsOfficer(author)
        end
        -- a tombstone for a doc we never held: the id (or an officer) is the proof. Turning it away
        -- would leave the digests mismatched for good, and the street re-syncing it forever.
        return ownsId(author, id) or GF.Roster:IsOfficer(author)
    end,
    validate = validDoc,
    onChange = function() N:Invalidate() end,
})

local function feed(kind, text, opts)
    if GF.Feed and GF.Feed.Post then GF.Feed:Post(kind, text, opts) end
end

local function nameOf(key)
    local R = GF.Roster
    if R and R.Colored then
        local ok, s = pcall(R.Colored, R, key)
        if ok and type(s) == "string" then return s end
    end
    return tostring(key)
end

local function enemyText(p) return "|cffe8473c" .. p.name .. "|r" end

local DEATH_LINES = {
    "{enemy} ({what}) did over {victim}. New face on the poles: {points}.",
    "{enemy} put {victim} in the dirt. Their mugshot's going up on every pole in Greenfields. {points}.",
    "Dog act. {enemy} rolled {victim}. Price on their head: {points}.",
    "{victim} got done over by {enemy}. Nobody's calling the cops. Bounty's {points}.",
}
local CLIMB_LINES = {
    "{enemy} did {victim} too. Bounty's up to {points}. Someone sort them out.",
    "{enemy} again, this time {victim}. That's {points} on their head now.",
    "{victim} is the latest to get rolled by {enemy}. {points} and climbing.",
}
-- someone put up by hand (a mate, a joke) who's now actually done one of us
local HAND_LINES = {
    "{enemy} was only on the poles for a laugh. Then they did over {victim}. Nobody's laughing: {points}.",
    "Turns out {enemy} earned the poster. {victim}'s the proof. {points} on their head now.",
    "{enemy} took being put up personally and rolled {victim}. Bounty's {points}.",
}
local CLAIM_LINES = {
    "{hunter} collected {points} on {enemy}. Paid in full.",
    "Street justice: {hunter} dropped {enemy} and walked off with {points}.",
    "{hunter} dealt with {enemy}. {points}. They'll be back in thirty seconds, but still.",
    "{enemy}'s been sorted by {hunter}. {points} collected, no questions asked.",
}

local function fill(line, vars)
    return (line:gsub("{(%w+)}", function(k) return vars[k] ~= nil and tostring(vars[k]) or "" end))
end

local GANG_LINES = {
    "{enemy} and {mates} ganged up on {victim}. Every one of them's on the poles now.",
    "Took {n} of them to do {victim}: {enemy} and {mates}. Dog act. Faces are going up.",
    "{victim} got jumped by a pack: {enemy}, {mates}. The street's been told about all of them.",
}

local filing = false   -- record() was called by N:File: the question's already on screen

--- The death doc for one of them. a = true for the killer's mates.
local function deathDoc(me, s, ctx, t, a)
    return {
        k = "d", v = me, e = s.name, r = fit(s.race, 24), rn = fit(s.raceName, 32), c = fit(s.class, 16),
        s = (s.sex == 2 or s.sex == 3) and s.sex or nil, l = s.level, vl = ctx.lvl,
        g = fit(s.guild, 48), z = fit(ctx.zone, 64), t = t, a = a and 1 or nil,
    }
end

--- My death, put down to `s` (a sighting) and anyone in `crew` (sightings) who was in on it.
-- ctx = the death: { t (server time it happened), lvl, zone }.
local function record(s, why, ctx, crew)
    local me = API.MyKey()
    if not me or type(s.name) ~= "string" then return end
    local before = N:Get(s.name)
    local wasOpen = before and before.status == "wanted" and before.bounty or 0
    -- their first body is news even when they were already up by hand
    local wasBodies = before and before.status == "wanted" and (before.bodies or #before.open) or 0
    local byHand = wasBodies == 0 and wasOpen > 0
    -- stamped when it happened, not when it was worked out, so a quick revenge still settles it
    local t = ctx.t or API.ServerTime()
    local id = me .. ":" .. t
    if GF.Store:Get(DATA, id) then id = id .. ":2" end
    local d = deathDoc(me, s, ctx, t)
    if not validDoc(id, d) or not GF.Store:Put(DATA, id, d) then
        diag.why = "couldn't write the report"
        return
    end
    local ids = { id }
    -- every mate gets their own poster and a point for the body
    local mates = {}
    for _, m in ipairs(crew or {}) do
        local mid = me .. ":" .. t .. ":" .. m.name
        local md = deathDoc(me, m, ctx, t, true)
        if validDoc(mid, md) and GF.Store:Put(DATA, mid, md) then
            ids[#ids + 1] = mid
            mates[#mates + 1] = m.name
        end
    end
    diag.named = diag.named + #ids
    diag.why = why .. (#mates > 0 and (", and " .. #mates .. " " .. U.Plural(#mates, "mate")) or "")
    local p = N:Get(s.name) or { name = s.name, bounty = 1, priors = 1 }
    local crewEntries, mateText = {}, {}
    for _, n in ipairs(mates) do
        local e = N:Get(n)
        if e then crewEntries[#crewEntries + 1] = e end
        mateText[#mateText + 1] = "|cffe8473c" .. n .. "|r"
    end
    local vars = { enemy = enemyText(p), victim = nameOf(me), what = N:Describe(p), points = N:PointsText(p.bounty),
        mates = concat(mateText, ", "), n = #mates + 1 }
    if #mates > 0 then
        -- a pack always makes the Watch
        feed("wanted", fill(U.Pick(GANG_LINES), vars), { key = "wanted:" .. me .. ":" .. t, icon = "skull", toast = true })
    else
        local fresh = wasBodies == 0
        -- the first body and every jump past a round number make the Watch; the rest just move the poster
        local milestone = fresh or (wasOpen < 5 and p.bounty >= 5) or (wasOpen < 10 and p.bounty >= 10)
            or (wasOpen < 20 and p.bounty >= 20)
        if milestone then
            local lines = (byHand and HAND_LINES) or (fresh and DEATH_LINES) or CLIMB_LINES
            feed("wanted", fill(U.Pick(lines), vars),
                { key = "wanted:" .. s.name .. ":" .. t, icon = "skull", toast = not fresh })
        end
    end
    GF:Fire("GF_WANTED_DEATH", p, ids, why, crewEntries, filing)
end

--- Writes my claim on `name`, made at server time t, if there was a price on them by then.
-- false: no price yet (the death that put it there may still be on its way).
local function settle(name, kb, t, zone)
    local p = N:Get(name)
    local open = {}
    for _, d in ipairs(p and p.open or {}) do
        if d.t <= t then open[#open + 1] = d end
    end
    if #open == 0 then return false end
    local me = API.MyKey()
    if not me then return false end
    local id = me .. ":c:" .. t .. ":" .. name
    if GF.Store:Get(DATA, id) then return true end
    local pts = pointsFor(open)
    local revenge, mm = false, mainOf(me)
    for _, d in ipairs(open) do
        if not d.m and mainOf(d.v) == mm then revenge = true break end
    end
    local d = { k = "c", by = me, e = name, kb = kb and 1 or nil, z = fit(zone, 64), t = t }
    if not validDoc(id, d) or not GF.Store:Put(DATA, id, d) then return true end
    diag.claims = diag.claims + 1
    if not kb then return true end
    local vars = { hunter = nameOf(me), enemy = enemyText(p), points = N:PointsText(pts + (revenge and REVENGE or 0)) }
    local text = fill(U.Pick(CLAIM_LINES), vars)
    if revenge then text = text .. " Revenge, served cold." end
    feed("bounty", text, { key = "bounty:" .. name .. ":" .. t, icon = "coin", toast = true })
    GF:Fire("GF_WANTED_CLAIMED", p, pts, revenge)
    return true
end

--- I dropped (kb) or helped drop someone. If there's no price on them yet it waits a minute for
-- one: a guildie's death is written a few seconds after it happens, and revenge can be quicker.
local lastKB, waiting = {}, {}
local function claim(name, kb)
    if type(name) ~= "string" or inBattle() then return end
    local now = API.Time()
    if kb then
        if lastKB[name] and now - lastKB[name] < CLAIM_GAP then return end
        lastKB[name] = now
    elseif lastKB[name] and now - lastKB[name] < CLAIM_GAP then
        return   -- the honour line for my own killing blow
    end
    local t, zone = API.ServerTime(), API.ZoneName()
    if settle(name, kb, t, zone) then return end
    if #waiting < 20 then
        waiting[#waiting + 1] = { name = name, kb = kb, t = t, zone = zone, deadline = now + 60 }
    end
end
N.Claim = claim   -- for the harness

local function retryWaiting()
    if #waiting == 0 then return end
    local now, keep = API.Time(), {}
    for _, w in ipairs(waiting) do
        if now <= w.deadline and not settle(w.name, w.kb, w.t, w.zone) then keep[#keep + 1] = w end
    end
    waiting = keep
end

-------------------------------------------------------------------------------
-- Asking first: a report waits for "Put them up" or "Fair fight"
-------------------------------------------------------------------------------
local REPORT_DAYS, REPORT_MAX = 1, 10

local function snap(s)
    return { name = s.name, race = s.race, raceName = s.raceName, class = s.class, sex = s.sex, level = s.level, guild = s.guild }
end

--- This character's waiting reports (old ones dropped), or nil before the saved data's in.
local function reports()
    local c = GF.cdb
    if type(c) ~= "table" then return nil end
    c.nemesis = type(c.nemesis) == "table" and c.nemesis or {}
    local now, keep = API.ServerTime(), {}
    for _, r in ipairs(type(c.nemesis.reports) == "table" and c.nemesis.reports or {}) do
        if type(r) == "table" and type(r.id) == "string" and type(r.t) == "number" and type(r.killer) == "table"
            and type(r.killer.name) == "string" and now - r.t < REPORT_DAYS * 86400 then
            keep[#keep + 1] = r
        end
    end
    c.nemesis.reports = keep
    return keep
end

function N:Reports() return reports() or {} end

--- The poster as it would look once it's up: the board's entry for `who` (the killer by default)
-- with this death added to it.
function N:Preview(r, who)
    who = who or r.killer
    local p = self:Get(who.name)
    local e = snap(who)
    local open = {}
    if p and p.status == "wanted" then
        for _, d in ipairs(p.open) do open[#open + 1] = d end
    end
    open[#open + 1] = { v = API.MyKey() or "?", l = who.level, vl = r.lvl, t = r.t, a = who ~= r.killer and 1 or nil }
    e.bounty, e.spread, e.dogs = pointsFor(open)
    e.open, e.status, e.priors = open, "wanted", (p and p.priors or 0) + 1
    e.pack = (p and p.status == "wanted" and p.pack or 0) + (who ~= r.killer and 1 or 0)
    e.bodies = (p and p.status == "wanted" and p.bodies or 0) + 1
    e.putUps = p and p.status == "wanted" and p.putUps or {}
    e.victims, e.history = p and p.victims or {}, p and p.history or {}
    e.seen = { t = r.t, z = r.zone }
    return e
end

--- Holds the death as a question instead of putting anyone up.
function N:Ask(killer, why, ctx, crew)
    local list = reports()
    if not list then return record(killer, why, ctx, crew) end
    local t = ctx.t or API.ServerTime()
    local r = { id = (API.MyKey() or "?") .. ":" .. t, t = t, why = why, lvl = ctx.lvl, zone = ctx.zone,
        killer = snap(killer), crew = {} }
    for _, m in ipairs(crew or {}) do r.crew[#r.crew + 1] = snap(m) end
    list[#list + 1] = r
    while #list > REPORT_MAX do table.remove(list, 1) end
    diag.why = why .. ", waiting on you"
    GF:Fire("GF_WANTED_REPORTS")
    GF:Fire("GF_WANTED_ASK", r)
end

local function takeReport(id)
    local list = reports()
    for i, r in ipairs(list or {}) do
        if r.id == id then
            table.remove(list, i)
            GF:Fire("GF_WANTED_REPORTS")
            return r
        end
    end
    return nil
end

--- "Put them up". leaveOff = { [name] = true } for mates you say weren't in it.
function N:File(id, leaveOff)
    local r = takeReport(id)
    if not r then return false end
    local crew = {}
    for _, m in ipairs(r.crew or {}) do
        if type(m) == "table" and type(m.name) == "string" and not (leaveOff and leaveOff[m.name]) then crew[#crew + 1] = m end
    end
    filing = true
    GF:Safe("wanted:file", record, r.killer, r.why or "you said so", { t = r.t, lvl = r.lvl, zone = r.zone }, crew)
    filing = false
    return true
end

--- "Fair fight": nothing goes up.
function N:Drop(id) return takeReport(id) ~= nil end

--- Takes my own report back off the board ("Wasn't them").
function N:Retract(id)
    if type(id) ~= "string" then return false end
    return GF.Store:Delete(DATA, id)
end

local PUT_REDO = 900        -- a put-up taken down this soon was a wrong pick: it can go straight back up

--- My own open put-ups on `name` come down -> how many. Anything they've done since stays up.
-- Down within PUT_REDO of going up, the day's wait on that name is lifted (fix it and put it back).
function N:TakeDown(name)
    local me, p = API.MyKey(), self:Get(name)
    local n = 0
    if not me then return 0 end
    local now, redo = API.ServerTime(), false
    for _, d in ipairs(p and p.open or {}) do
        if d.m and d.v == me and GF.Store:Delete(DATA, d.id) then
            n = n + 1
            if type(d.t) == "number" and now - d.t < PUT_REDO then redo = true end
        end
    end
    local l = redo and localState()
    if l and type(l.putAt) == "table" then l.putAt[name] = nil end
    return n
end

--- Whether my own put-up on `name` could still come down and go straight back up.
function N:CanRedo(name)
    local me, p = API.MyKey(), self:Get(name)
    local now = API.ServerTime()
    for _, d in ipairs(p and p.status == "wanted" and p.open or {}) do
        if d.m and d.v == me and type(d.t) == "number" and now - d.t < PUT_REDO then return true end
    end
    return false
end

--- Officers: the open reports about `name` come down, put-ups included. Bounties already paid stay paid.
function N:TearDown(name)
    local p = self:Get(name)
    local n = 0
    for _, d in ipairs(p and p.open or {}) do
        if GF.Store:Delete(DATA, d.id) then n = n + 1 end
    end
    return n
end

-------------------------------------------------------------------------------
-- Watching: who's about, who's got you targeted
-------------------------------------------------------------------------------
local seen = {}       -- guid (or "n:Name") -> sighting: { name, guid, race, raceName, class, sex, level, guild,
                      --   t (last seen), mine / mouse (my target, under my mouse), atMe (had me targeted
                      --   while I was up), overMe (had my body targeted), after (about once I'd dropped) }
local byName = {}     -- name -> the same sighting, for reads where the GUID's hidden
local myGUID
local pending         -- the death being worked out
local lastEnemy = 0   -- when any enemy player was last about
local faceUp          -- below: a put-up's face filled in from a look at them

local function me()
    if not myGUID then myGUID = API.UnitGUID("player") end
    return myGUID
end

local function enemyPlayer(unit)
    if not API.UnitExists(unit) then return false end
    local isPlayer = call("UnitIsPlayer", unit)
    if not Readable(isPlayer) or not isPlayer then return false end
    local fac, mine = API.UnitFaction(unit), API.UnitFaction("player")
    if fac and mine then return fac ~= mine and fac ~= "Neutral" end
    local enemy = call("UnitIsEnemy", "player", unit)
    return Readable(enemy) and enemy and true or false
end
N.EnemyPlayer = enemyPlayer

local function aimedAtMe(unit)
    local tu = unit .. "target"
    local g, mine = API.UnitGUID(tu), me()
    if g and mine then return g == mine end
    local S = G("C_Secrets")
    if type(S) == "table" and type(S.CanCompareUnitTokens) == "function" then
        local ok, can = pcall(S.CanCompareUnitTokens)
        if ok and Readable(can) and can then
            local r = call("UnitIsUnit", tu, "player")
            return Readable(r) and r and true or false
        end
    end
    return false
end

--- Fills what a GUID can tell us that the unit couldn't.
local function fromGUID(s)
    if type(s.guid) ~= "string" or (s.name and s.class and s.race and s.sex) then return end
    local _, class, race, raceFile, sex, name = call("GetPlayerInfoByGUID", s.guid)
    class, raceFile, sex, name = CleanString(class), CleanString(raceFile), CleanNumber(sex), CleanString(name)
    race = CleanString(race)
    if name and name ~= "" and not s.name then s.name = API.Key(name) end
    if class and not s.class then s.class = class end
    if raceFile and not s.race then s.race = raceKey(raceFile); s.raceName = s.raceName or race end
    if (sex == 2 or sex == 3) and not s.sex then s.sex = sex end
end

local sighted   -- below

--- The sighting for this GUID and/or name, made if need be: one person, one entry, however they
-- were read (by name while the GUID was hidden, or the other way round).
local function entryFor(guid, name)
    local s = guid and seen[guid]
    if s then return s end
    local named = name and byName[name]
    if named and (not guid or not named.guid or named.guid == guid) then
        if guid and not named.guid then
            for id, v in pairs(seen) do
                if v == named then seen[id] = nil end
            end
            seen[guid] = named
        end
        return named
    end
    s = {}
    seen[guid or ("n:" .. name)] = s
    return s
end

local function readUnit(unit, how)
    if not enemyPlayer(unit) then return nil end
    diag.reads = diag.reads + 1
    local name = API.UnitName(unit)
    name = name and API.Key(name)
    local guid = API.UnitGUID(unit)
    if guid and not guid:match("^Player%-") then guid = nil end
    if not name then diag.hidden = diag.hidden + 1 end
    if not guid and not name then return nil end
    local s = entryFor(guid, name)
    local now = API.Time()
    s.t = now
    lastEnemy = now
    s.guid = guid or s.guid
    if name then s.name = name end
    local raceFile, raceLoc = API.UnitRace(unit)
    if raceFile then
        s.race = raceKey(raceFile) or s.race
        s.raceName = CleanString(raceLoc) or s.raceName
    end
    s.class = API.UnitClassFile(unit) or s.class
    local sex = CleanNumber(call("UnitSex", unit))
    if sex == 2 or sex == 3 then s.sex = sex end
    local lvl = API.UnitLevel(unit)
    if lvl and lvl ~= 0 then s.level = lvl end
    local gname = CleanString(call("GetGuildInfo", unit))
    if gname and gname ~= "" then s.guild = gname end
    -- what happened while you were up is evidence; what happens over your body is a different kind
    if aimedAtMe(unit) then
        if pending then s.overMe = now else s.atMe = now end
    end
    if pending then
        s.after = now
    elseif how == "target" then
        s.mine = now
    elseif how == "mouse" then
        s.mouse = now
    end
    fromGUID(s)
    if s.name then byName[s.name] = s end
    if s.name and not pending then sighted(s) end
    if s.name and not pending and (s.race or s.class) then GF:Safe("wanted:face", faceUp, s) end
    return s
end
N.ReadUnit = readUnit

local function scanAll(how)
    readUnit("target", "target")
    readUnit("mouseover", how)
    readUnit("focus", how)
    for i = 1, 40 do
        local u = "nameplate" .. i
        if API.UnitExists(u) then readUnit(u, how) end
    end
end

-- forget anyone not seen for a few minutes
local function prune()
    local now = API.Time()
    for id, s in pairs(seen) do
        if now - (s.t or 0) > 300 then
            seen[id] = nil
            if s.name and byName[s.name] == s then byName[s.name] = nil end
        end
    end
end

-------------------------------------------------------------------------------
-- Put up by hand: no death needed, a guildie just says so ("we've got mates on Alliance"). One point
-- on their head, and whoever drops them collects it with anything else that's open on them.
-------------------------------------------------------------------------------
local PUT_MAX = 10          -- your own put-ups open at once (a main and their alts together)
local PUT_DAY = 20          -- and this many a day, taken down or not: the Watch hears every one
local PUT_GAP = 86400       -- one put-up per enemy a day, collected or not
local FACE_SETTLE = 120     -- after a login or /reload, no filling faces in till the sync's had its go
local loginAt               -- API.Time() at the last login or /reload
local wroteUp = {}          -- ids of the put-ups this session wrote (fresh: no tear-down can be missing)
local WHY_MAX, WHY_BYTES = 60, 80   -- "wanted for": 60 letters, and never past what a doc may hold
local RACE_ORDER = { "human", "dwarf", "nightelf", "gnome", "skyborne" }
local CLASS_ORDER = { "WARRIOR", "PALADIN", "HUNTER", "ROGUE", "PRIEST", "SHAMAN", "MAGE", "WARLOCK", "DRUID" }

local PUT_LINES = {
    "{adder} put {enemy} on the poles. Wanted for: {why} {points} on their head.",
    "New face on the poles, courtesy of {adder}: {enemy}. The charge: {why} {points} to whoever drops them.",
    "{adder} dobbed in {enemy}. Charge sheet says: {why} Cops weren't interested, so it's {points} on the street instead.",
}
local PUT_QUIET_LINES = {
    "{adder} put {enemy} on the poles. No reason given, none needed. {points} on their head.",
    "Word down the laneway: {adder} wants {enemy} sorted. Didn't say why and nobody asked. {points}.",
    "{enemy}'s mugshot just went up, courtesy of {adder}. Charges pending. {points} to whoever drops them.",
}
-- already on the poles: another name on the charge sheet
local PUT_MORE_LINES = {
    "{adder}'s added their two cents on {enemy}: {why} Up to {points}.",
    "Another one for {enemy}'s charge sheet, from {adder}: {why} That's {points} now.",
    "{adder} reckons {enemy} wasn't wanted enough. Added: {why} {points} on their head.",
}
local PUT_MORE_QUIET_LINES = {
    "{adder}'s signed {enemy}'s poster too. No reason, just vibes. Up to {points}.",
    "{enemy}'s fan club grows: {adder} wants them sorted as well. {points} now.",
    "{adder} put their name to {enemy}'s poster. That's {points}.",
}

--- The races and classes there are mugshots for: { races = {key...}, classes = {[race] = {CLASS...}},
-- any = {[CLASS] = true} }. Worked out from the art itself, so a new face needs no change here.
local cast
local function castOf()
    if cast then return cast end
    local A = GF.WantedArt
    if type(A) ~= "table" or type(A.mugs) ~= "table" then return { races = {}, classes = {}, any = {} } end
    local have, any = {}, {}
    for key in pairs(A.mugs) do
        local r, c = tostring(key):match("^(%a+)_(%a+)_[mf]$")
        if r and r ~= "unknown" then
            have[r] = have[r] or {}
            have[r][c:upper()] = true
            any[c:upper()] = true
        end
    end
    local races, placed = {}, {}
    for _, r in ipairs(RACE_ORDER) do
        if have[r] then races[#races + 1] = r; placed[r] = true end
    end
    local extra = {}
    for r in pairs(have) do if not placed[r] then extra[#extra + 1] = r end end
    tsort(extra)
    for _, r in ipairs(extra) do races[#races + 1] = r end
    local known = {}
    for _, c in ipairs(CLASS_ORDER) do known[c] = true end
    local classes = {}
    for _, r in ipairs(races) do
        local list, more = {}, {}
        for _, c in ipairs(CLASS_ORDER) do
            if have[r][c] then list[#list + 1] = c end
        end
        for c in pairs(have[r]) do if not known[c] then more[#more + 1] = c end end
        tsort(more)
        for _, c in ipairs(more) do list[#list + 1] = c end
        classes[r] = list
    end
    cast = { races = races, classes = classes, any = any }
    return cast
end

function N:PutUpRaces() return castOf().races end

--- The classes there's a face for with this race; every class there's any face for with no race.
function N:PutUpClasses(race)
    local c = castOf()
    if race and c.classes[race] then return c.classes[race] end
    local list = {}
    for _, k in ipairs(CLASS_ORDER) do if c.any[k] then list[#list + 1] = k end end
    return list
end

function N:RaceName(key) return RACE_NAMES[key or ""] end

local function hasClass(list, class)
    for _, c in ipairs(list or {}) do if c == class then return true end end
    return false
end

--- One UTF-8 letter, small or capital. ASCII, the accented Latin ones (Latin-1: é/É, ñ/Ñ, ø/Ø) and
-- Cyrillic; anything else is left as it is.
local function caseChar(ch, up)
    local n = #ch
    if n == 1 then return up and ch:upper() or ch:lower() end
    if n ~= 2 then return ch end
    local a, b = ch:byte(1, 2)
    if a == 0xC3 then
        -- capitals 80-9E (but 97 is ×), smalls A0-BE (but B7 is ÷); ß (9F) and ÿ (BF) have no pair here
        if up and b >= 0xA0 and b <= 0xBE and b ~= 0xB7 then return string.char(a, b - 0x20) end
        if not up and b >= 0x80 and b <= 0x9E and b ~= 0x97 then return string.char(a, b + 0x20) end
    elseif a == 0xD0 then
        if up and b >= 0xB0 and b <= 0xBF then return string.char(0xD0, b - 0x20) end            -- а-п
        if not up and b >= 0x90 and b <= 0x9F then return string.char(0xD0, b + 0x20) end        -- А-П
        if not up and b >= 0xA0 and b <= 0xAF then return string.char(0xD1, b - 0x20) end        -- Р-Я
        if not up and b >= 0x80 and b <= 0x8F then return string.char(0xD1, b + 0x10) end        -- Ѐ-Џ
    elseif a == 0xD1 then
        if up and b >= 0x80 and b <= 0x8F then return string.char(0xD0, b + 0x20) end            -- р-я
        if up and b >= 0x90 and b <= 0x9F then return string.char(0xD0, b - 0x10) end            -- ѐ-џ
    end
    return ch
end

local UTF8_CHAR = "[%z\1-\127\194-\244][\128-\191]*"

--- "éMILE" -> "Émile": a capital, then small, the way the game writes every name.
local function nameCase(s)
    local out, first = {}, true
    for ch in s:gmatch(UTF8_CHAR) do
        out[#out + 1] = caseChar(ch, first)
        first = false
    end
    return concat(out)
end

local function foldCase(s)
    local out = {}
    for ch in s:gmatch(UTF8_CHAR) do out[#out + 1] = caseChar(ch, false) end
    return concat(out)
end

--- "randy mcgee" / "Randy-Realm" / " RANDY " / "randy," -> "Randy", or nil. First word only (Forever's
-- names are the first name), letters only (a game name has no digits, no punctuation and no emoji),
-- 2 to 12 letters, a capital and the rest small, and spelt the way the board or the street already
-- knows them if it does.
function N:CleanName(text)
    if type(text) ~= "string" or not Readable(text) then return nil end
    -- ASCII classes spelt out: %s and %p follow the C locale, which can take the second byte of an
    -- accented letter for a space or a full stop
    local name = text:match("^[ \t\r\n]*([^ \t\r\n%-]+)")
    if not name then return nil end
    -- "Randy," / "Randy." / "Randy!": the punctuation after the name isn't part of it
    name = name:gsub("[\33-\47\58-\64\91-\96\123-\126]+$", "")
    -- anything else that isn't a letter: not a name. 4-byte UTF-8 is emoji and the like.
    if name:find("[%z\1-\64\91-\96\123-\127]") or name:find("[\240-\255]") then return nil end
    local letters = 0
    for _ in name:gmatch(UTF8_CHAR) do letters = letters + 1 end
    if letters < 2 or letters > 12 or #name > NAME_MAX then return nil end
    name = nameCase(name)
    local low = foldCase(name)
    for known in pairs(self:Board().byName) do
        if foldCase(known) == low then return known end
    end
    for known in pairs(byName) do
        if type(known) == "string" and foldCase(known) == low then return known end
    end
    return name
end

--- Your target (or `unit`), when it's an enemy player: { name, race, raceName, class, sex, level,
-- guild } or nil, "none" (nothing targeted) | "notenemy" | "hidden" (the client won't say who).
function N:TargetInfo(unit)
    unit = type(unit) == "string" and unit or "target"
    if not API.UnitExists(unit) then return nil, "none" end
    if not enemyPlayer(unit) then return nil, "notenemy" end
    local name = API.UnitName(unit)
    name = name and API.Key(name)
    if not name then return nil, "hidden" end
    local info = { name = name }
    local raceFile, raceLoc = API.UnitRace(unit)
    info.race = raceKey(raceFile)
    info.raceName = info.race and CleanString(raceLoc) or nil
    info.class = API.UnitClassFile(unit)
    local sex = CleanNumber(call("UnitSex", unit))
    info.sex = (sex == 2 or sex == 3) and sex or nil
    local lvl = API.UnitLevel(unit)
    info.level = lvl ~= 0 and lvl or nil
    local g = CleanString(call("GetGuildInfo", unit))
    info.guild = (g and g ~= "") and g or nil
    return info
end

--- "Wanted for": trimmed, no "|", cut on a letter (not a byte) at 60 letters or 80 bytes, "" -> nil.
local function cutWhy(s)
    if type(s) ~= "string" or not Readable(s) then return nil end
    -- ASCII spelt out: %c and %s follow the C locale, which can take part of an accented letter for one
    s = s:gsub("|", ""):gsub("[%z\1-\31\127]", " ")
    s = s:gsub("^[%.,;: ]+", ""):gsub(" +$", "")
    local n, cut, i = 0, 0, 1
    while i <= #s do
        local b = s:byte(i)
        local len = (b >= 0xF0 and 4) or (b >= 0xE0 and 3) or (b >= 0xC0 and 2) or 1
        if n >= WHY_MAX or i + len - 1 > WHY_BYTES then break end
        n, cut, i = n + 1, i + len - 1, i + len
    end
    -- a trailing full stop or comma doubles up with the sentence it goes in; ! and ? stay
    s = s:sub(1, cut):gsub("[%., ;:]+$", "")
    return s ~= "" and s or nil
end
N.CutWhy = cutWhy   -- for the harness

--- My (and my alts') open put-ups -> how many, and the one on `name` if there is.
local function myPutUps(me, name)
    local n, onName, mm = 0, nil, mainOf(me)
    for _, p in ipairs(N:Board().wanted) do
        for _, d in ipairs(p.open) do
            if d.m and (d.v == me or mainOf(d.v) == mm) then
                n = n + 1
                if p.name == name then onName = d end
            end
        end
    end
    return n, onName
end

--- The put-ups made on this WoW account in the last day: { [name] = time }, and a list of times.
local function putLog(l, now)
    local putAt = type(l and l.putAt) == "table" and l.putAt or {}
    local log = type(l and l.putLog) == "table" and l.putLog or {}
    for k, at in pairs(putAt) do
        if type(at) ~= "number" or now - at >= PUT_GAP or at > now + 60 then putAt[k] = nil end
    end
    local keep = {}
    for _, at in ipairs(log) do
        if type(at) == "number" and now - at < PUT_GAP and at <= now + 60 then keep[#keep + 1] = at end
    end
    if l then l.putAt, l.putLog = putAt, keep end
    return putAt, keep
end

--- Why a put-up on `name` (already cleaned) would be turned away right now, or nil.
local function putBlocked(me, name)
    if not me or not GF.Store or not GF.Store.All then return "notready" end
    -- before the guild's known the doc would land in the wrong place, and before the roster's in a
    -- guildie's name looks like anyone's
    local R = GF.Roster
    if not GF.guildReady or GF.gdbKey == "_noguild" or not (R and R.Count and R:Count() > 0) then return "notready" end
    if name == me then return "self" end
    if (R.IsMember and R:IsMember(name)) or (R.WasMember and R:WasMember(name)) then return "guildie" end
    local open, already = myPutUps(me, name)
    if already then return "already" end
    local now, mm = API.ServerTime(), mainOf(me)
    for _, d in pairs(GF.Store:All(DATA)) do
        if type(d) == "table" and d.m == 1 and d.e == name and type(d.t) == "number" and now - d.t < PUT_GAP
            and (d.v == me or mainOf(d.v) == mm) then
            return "daily"
        end
    end
    -- taken down and put straight back up is the same thing twice, and the street hears it twice
    local putAt, log = putLog(localState(), now)
    if type(putAt[name]) == "number" then return "daily" end
    if open >= PUT_MAX or #log >= PUT_DAY then return "cap" end
    return nil
end

--- Whether a put-up on `name` would go through right now -> nil, or the reason it wouldn't.
function N:PutUpCheck(name)
    local clean = self:CleanName(name)
    if not clean then return "noname" end
    return putBlocked(API.MyKey(), clean)
end

--- Puts someone up on the poles by hand -> ok, reason, entry.
-- info = { name (required), race, raceName, class, sex, level, guild, why }
function N:PutUp(info)
    if type(info) ~= "table" then return false, "noname" end
    local me = API.MyKey()
    if not me or not GF.Store or not GF.Store.All then return false, "notready" end
    local name = self:CleanName(info.name)
    if not name then return false, "noname" end
    local why = putBlocked(me, name)
    if why then return false, why end
    local now = API.ServerTime()
    -- only a face the art has: anything else is the hood
    local A = castOf()
    local named = raceKey(info.race)
    local race = named and A.classes[named] and named or nil
    local class = type(info.class) == "string" and Readable(info.class) and info.class:upper() or nil
    if class and not (race and hasClass(A.classes[race], class) or (not race and A.any[class])) then class = nil end
    local level = CleanNumber(info.level)
    if level and (level ~= floor(level) or level < -1 or level == 0 or level > 255) then level = nil end
    local d = {
        k = "d", m = 1, v = me, e = name, t = now, w = cutWhy(info.why),
        r = race, rn = named and fit(info.raceName, 32) or nil, c = class,
        s = (info.sex == 2 or info.sex == 3) and info.sex or nil, l = level, g = fit(info.guild, 48),
    }
    local id = me .. ":m:" .. now .. ":" .. name
    if GF.Store:Get(DATA, id) then return false, "already" end
    local before = self:Get(name)
    local wasUp = before and before.status == "wanted"
    if not validDoc(id, d) or not GF.Store:Put(DATA, id, d) then return false, "write" end
    wroteUp[id] = true
    local l = localState()
    if l then
        local putAt, log = putLog(l, now)
        putAt[name] = now
        log[#log + 1] = now
    end
    local p = self:Get(name) or { name = name, bounty = 1, status = "wanted" }
    local vars = { adder = nameOf(me), enemy = enemyText(p), why = d.w and sentence(d.w), points = N:PointsText(p.bounty) }
    local lines = wasUp and (d.w and PUT_MORE_LINES or PUT_MORE_QUIET_LINES) or (d.w and PUT_LINES or PUT_QUIET_LINES)
    feed("wanted", fill(U.Pick(lines), vars), { key = "wanted:m:" .. me .. ":" .. now, icon = "skull", toast = false })
    GF:Fire("GF_WANTED_PUTUP", p, id)
    return true, nil, p
end

--- A look at someone I put up with no face (half a one, or a wrong guess): the poster gets theirs.
-- Once a name a session, and only off what the client would read out plainly (readUnit's Cleaned
-- values). A rewrite is newer than anything before it, tear-downs included, so not while this copy
-- may still be missing one: never in the first FACE_SETTLE seconds after a login or /reload, unless
-- this session put the poster up itself.
local faced = {}
faceUp = function(s)
    if faced[s.name] then return end
    local me = API.MyKey()
    local p = me and N:Get(s.name)
    if not p or p.status ~= "wanted" then return end
    local settled = loginAt and API.Time() - loginAt >= FACE_SETTLE
    for _, d in ipairs(p.open) do
        local wrong = (s.race and d.r ~= s.race) or (s.class and d.c ~= s.class) or not d.r or not d.c
        if d.m and d.v == me and wrong and (settled or wroteUp[d.id]) then
            faced[s.name] = true
            local cur = GF.Store:Get(DATA, d.id)
            if type(cur) == "table" then
                local nd = {}
                for k, v in pairs(cur) do nd[k] = v end
                if s.race then nd.r, nd.rn = fit(s.race, 24), fit(s.raceName, 32) end
                nd.c = fit(s.class, 16) or nd.c
                nd.s = (s.sex == 2 or s.sex == 3) and s.sex or nd.s
                if type(s.level) == "number" and s.level ~= 0 then nd.l = s.level end
                nd.g = fit(s.guild, 48) or nd.g
                if validDoc(d.id, nd) then GF.Store:Put(DATA, d.id, nd) end
            end
        end
    end
end

-------------------------------------------------------------------------------
-- Who did it
-------------------------------------------------------------------------------
-- the races of each side, for a death recap that names one of our own (a duel gone wrong, the arena
-- in Stranglethorn, a mind control). Skyborne fight for both, so they're never ruled out by race.
local SIDES = {
    Alliance = { human = true, dwarf = true, nightelf = true, gnome = true },
    Horde = { orc = true, scourge = true, undead = true, tauren = true, troll = true },
}

local function friendly(s)
    local R = GF.Roster
    if s.name and R and R.IsMember and R:IsMember(s.name) then return true end
    local mine = API.UnitFaction("player")
    local side = mine and SIDES[mine]
    return side and s.race and side[s.race] and true or false
end

--- The death recap's killing blow, when the client has one and will say.
-- -> sighting, "player" | nil, "mob" (a creature, the ground or one of ours: no poster) | nil (can't say)
local function recapKiller()
    local DR = G("C_DeathRecap")
    if type(DR) ~= "table" or type(DR.GetRecapEvents) ~= "function" then
        diag.recap = "not on this client"
        return nil
    end
    local ok, events = pcall(DR.GetRecapEvents)
    if not ok or type(events) ~= "table" then
        diag.recap = ok and "nothing back" or "errored"
        return nil
    end
    -- the blow that went over is the killing blow; failing that, the latest
    local blow, latest, latestTs, hidden = nil, nil, -1, 0
    for i = 1, 20 do
        local e = events[i]
        if type(e) ~= "table" then break end
        local raw = e.sourceGUID
        local entry
        if type(raw) == "nil" then
            entry = { env = true }            -- falling, drowning, lava: nobody did it
        else
            local g = CleanString(raw)
            if g then entry = { guid = g, name = CleanString(e.sourceName) } else hidden = hidden + 1 end
        end
        if entry then
            local over = CleanNumber(e.overkill)
            local ts = CleanNumber(e.timestamp) or 0
            if over and over > 0 and not blow then blow = entry end
            if ts > latestTs then latest, latestTs = entry, ts end
            -- any enemy player it shows hitting you was in on it
            if entry.guid and entry.guid:match("^Player%-") then
                local hit = entryFor(entry.guid, entry.name and API.Key(entry.name))
                hit.guid = entry.guid
                if entry.name and not hit.name then hit.name = API.Key(entry.name) end
                hit.t = hit.t or API.Time()
                fromGUID(hit)
                if hit.name then
                    byName[hit.name] = hit
                    if not friendly(hit) then hit.hitAt = API.Time() end
                end
            end
        end
    end
    local kb = blow or latest
    if not kb then
        diag.recap = hidden > 0 and "hidden" or "empty"
        return nil
    end
    if kb.env or not kb.guid:match("^Player%-") then
        -- an enemy hunter's pet: the owner's still about, so it's down to the usual evidence
        if kb.guid and kb.guid:match("^Pet%-") then
            diag.recap = "a pet did it"
            return nil
        end
        diag.recap = "a mob or the ground did it"
        return nil, "mob"
    end
    local s = entryFor(kb.guid, kb.name and API.Key(kb.name))
    s.guid = kb.guid
    if kb.name and not s.name then s.name = API.Key(kb.name) end
    s.t = s.t or API.Time()
    fromGUID(s)
    if not s.name then
        diag.recap = "named nobody"
        return nil
    end
    byName[s.name] = s
    if friendly(s) then
        diag.recap = "one of ours did it"
        return nil, "mob"
    end
    diag.recap = "named the killer"
    return s, "player"
end

local function targetIsMob()
    if not API.UnitExists("target") then return false end
    local isPlayer = call("UnitIsPlayer", "target")
    if not Readable(isPlayer) or isPlayer then return false end
    local can = call("UnitCanAttack", "player", "target")
    return Readable(can) and can and true or false
end

--- Everyone else who was clearly on you when you dropped: had you targeted, was your target, or
-- the recap shows them hitting you. Standing about afterwards isn't enough. Best evidence first.
local function crewOf(killer, p)
    local crew = {}
    for _, s in pairs(seen) do
        if s ~= killer and s.name and s.name ~= killer.name then
            local hit = s.hitAt and s.hitAt >= p.at
            local aimed = s.atMe and s.atMe >= p.at - AIMED
            local mine = s.mine and s.mine >= p.at - 15
            if hit or aimed or mine then
                s.crewScore = (hit and 200 or 0) + (aimed and 100 or 0) + (mine and 60 or 0) + (s.atMe or 0) / 1e6
                crew[#crew + 1] = s
            end
        end
    end
    tsort(crew, function(a, b)
        if a.crewScore ~= b.crewScore then return a.crewScore > b.crewScore end
        return a.name < b.name
    end)
    for i = #crew, CREW_MAX + 1, -1 do crew[i] = nil end
    return crew
end

local function decide()
    local p = pending
    pending = nil
    if not p then return end
    local killer, verdict = recapKiller()
    if not killer and verdict == "mob" then
        diag.why = "the recap says it wasn't an enemy player"
        return
    end
    local why = killer and "death recap"
    if not killer then
        local best, bestScore, about = nil, -1, 0
        for _, s in pairs(seen) do
            if s.name and (s.t or 0) >= p.at - WITNESS then
                about = about + 1
                local engaged, score = false, 0
                if s.atMe and s.atMe >= p.at - AIMED then score, engaged = score + 100, true end
                if s.mine and s.mine >= p.at - 15 then score, engaged = score + 60, true end
                -- standing over the body only counts if no mob was on you and you're still lying there
                if not p.mob and not p.released then
                    if s.overMe and s.overMe >= p.at then score, engaged = score + 50, true end
                    if s.after and s.after >= p.at then score = score + 30 end
                end
                score = score + max(0, WITNESS - (p.at - math.min(s.t, p.at)))
                s.engaged = engaged
                -- a dead heat (two of them on you at once) goes the same way every time
                if score > bestScore or (score == bestScore and best and (s.atMe or 0) > (best.atMe or 0))
                    or (score == bestScore and best and (s.atMe or 0) == (best.atMe or 0) and s.name < best.name) then
                    best, bestScore = s, score
                end
            end
        end
        if best and best.engaged then
            killer = best
            if best.atMe and best.atMe >= p.at - AIMED then why = "had you targeted"
            elseif best.mine and best.mine >= p.at - 15 then why = "was your target"
            else why = "standing over you" end
        elseif best and about == 1 and not p.mob and not p.released and best.after and (best.t or 0) >= p.at - 8 then
            killer, why = best, "only enemy about"
        else
            diag.why = about == 0 and "no enemy players about" or "nobody clearly on you"
        end
    end
    if not killer then return end
    local crew = crewOf(killer, p)
    if settings().wantedAsk == false then return record(killer, why, p, crew) end
    N:Ask(killer, why, p, crew)
end

local function onDead()
    if pending then return end
    if N:Snoozed() then
        diag.why = "snoozed"
        return
    end
    -- the open world only: dungeons and raids have no enemy players, and a battleground would bury the wall
    local inst = API.InstanceInfo().type
    if inst == "party" or inst == "raid" or inst == "pvp" or inst == "arena" then return end
    me()
    diag.deaths = diag.deaths + 1
    pending = { at = API.Time(), t = API.ServerTime(), lvl = API.UnitLevel("player"), zone = API.ZoneName(), mob = targetIsMob() }
    if pending.lvl == 0 then pending.lvl = nil end
    for _, d in ipairs(LOOKS) do
        GF:After(d, function() if pending and not pending.released then scanAll("after") end end)
    end
    GF:After(DECIDE, decide)
end

--- Released or back on your feet: whoever's about now is at the graveyard, not over your body.
local function onUp()
    if pending then pending.released = true end
end

-------------------------------------------------------------------------------
-- Collecting: killing blows and honour
-------------------------------------------------------------------------------
local kbHidden   -- when my killing blow landed on someone the client wouldn't name

local function nameFromGUID(guid)
    local s = seen[guid]
    if s and s.name then return s.name end
    local _, _, _, _, _, name = call("GetPlayerInfoByGUID", guid)
    name = CleanString(name)
    return name and name ~= "" and API.Key(name) or nil
end

local function onPartyKill(_, attackerGUID, targetGUID)
    local a, t = CleanString(attackerGUID), CleanString(targetGUID)
    if not a then return end
    -- my kill, or my pet's
    if a ~= me() and a ~= API.UnitGUID("pet") then return end
    if t then
        if not t:match("^Player%-") then return end
        local name = nameFromGUID(t)
        if name then return claim(name, true) end
    end
    -- hidden or nameless: the honour line that follows names them
    diag.kbHidden = diag.kbHidden + 1
    kbHidden = API.Time()
end

--- Was I on them a moment ago (my target, or under my mouse)?
local function wasOnThem(name)
    local s = byName[name]
    if not s then return false end
    local now = API.Time()
    return (s.mine and now - s.mine <= 6) or (s.mouse and now - s.mouse <= 6) or false
end

local function fmtToPattern(fmt)
    if type(fmt) ~= "string" or fmt == "" then return nil end
    local out, pos, len = {}, 1, #fmt
    local first
    while pos <= len do
        local c = fmt:sub(pos, pos)
        if c == "%" then
            local num, conv, np = fmt:match("^%%(%d)%$([sd])()", pos)
            if not num then conv, np = fmt:match("^%%([sd])()", pos) end
            if conv then
                if conv == "s" and not first then first = #out + 1 end
                out[#out + 1] = conv == "d" and "%d+" or ".+"
                pos = np
            else
                out[#out + 1] = "%%"
                pos = pos + ((fmt:sub(pos + 1, pos + 1) == "%") and 2 or 1)
            end
        elseif c:find("[%^%$%(%)%.%[%]%*%+%-%?]") then
            out[#out + 1] = "%" .. c
            pos = pos + 1
        else
            out[#out + 1] = c
            pos = pos + 1
        end
    end
    if not first then return nil end
    out[first] = "(.-)"
    return "^" .. concat(out) .. "$"
end

local honorPats
local function honorVictim(text)
    if not honorPats then
        honorPats = {}
        for _, g in ipairs({ "COMBATLOG_HONORGAIN", "COMBATLOG_HONORGAIN_NO_RANK" }) do
            local pat = fmtToPattern(CleanString(G(g)))
            if pat then honorPats[#honorPats + 1] = pat end
        end
        honorPats[#honorPats + 1] = "^(.-) dies, honorable kill"
    end
    for _, pat in ipairs(honorPats) do
        local name = text:match(pat)
        if name and name ~= "" then return name end
    end
    return nil
end

local function onHonor(_, text)
    text = CleanString(text)
    if not text then return end
    local victim = honorVictim(text)
    local name = victim and API.Key(victim)
    if not name then return end
    -- a hidden killing blow could have been on a mob: it's only theirs if I was on them
    if kbHidden and API.Time() - kbHidden <= 3 and wasOnThem(name) then
        kbHidden = nil
        return claim(name, true)
    end
    claim(name, false)
end

-------------------------------------------------------------------------------
-- Sightings: who's about right now (the little list, Modules/NemesisNearby.lua), the raid mark each
-- one gets when it's clicked, and the street told once in a while.
-- Raid marks can't be put on by an addon on this client (SetRaidTarget is Blizzard's alone since
-- Midnight's changes, and GetRaidTargetIndex only answers in secret), so a click on the list does
-- it: the list's secure buttons run /targetexact and /tm. Here just hands out which mark is whose.
-------------------------------------------------------------------------------
local sightAt, heardAt = {}, {}
-- name -> { name, first, t, here (I can see them) | by, zone (a guildie's word), mark }
local near = {}
local HERE_FOR = 20         -- seen with my own eyes: on the list this long after they were last about
local HEARD_FOR = 60        -- a guildie's word: this long
local FORGET = 90           -- then gone; back after this and they start again
-- skull for the first, then cross, square, moon, triangle, diamond, circle, star
local MARKS = { 8, 7, 6, 5, 4, 3, 2, 1 }
N.MARKS = MARKS

local function remember(name, z, by)
    local l = localState()
    if not l then return end
    l.seen[name] = { t = API.ServerTime(), z = z, by = by }
    -- the board keeps last-seen in its entries: move it without rebuilding everything
    local p = board and board.byName[name]
    if p then p.seen = l.seen[name] end
end

local function fresh(e, now)
    return not e or now - e.t > (e.here and HERE_FOR or HEARD_FOR)
end

--- The first mark nobody else on the list has: the skull goes to whoever turned up first.
local function freeMark(e, now)
    local used = {}
    for _, o in pairs(near) do
        if o ~= e and o.mark and o.here and not fresh(o, now) then used[o.mark] = true end
    end
    for _, i in ipairs(MARKS) do
        if not used[i] then return i end
    end
end

sighted = function(s)
    local p = N:Get(s.name)
    if not p or p.status ~= "wanted" or API.UnitIsDead("player") or inBattle() or N:Snoozed() then return end
    local now = API.Time()
    local e = near[s.name]
    local new = fresh(e, now) or not e.here
    if not e or now - e.t > FORGET then
        e = { name = s.name, first = now }
        near[s.name] = e
    end
    -- back after a while: the mark they had may be someone else's by now
    if new and e.mark then
        local keep = e.mark
        e.mark = nil
        for _, o in pairs(near) do
            if o ~= e and o.mark == keep and o.here and not fresh(o, now) then keep = nil break end
        end
        e.mark = keep
    end
    e.t, e.here, e.by, e.zone = now, true, nil, nil
    e.mark = e.mark or freeMark(e, now)
    if new then GF:Fire("GF_WANTED_NEAR", e) end
    if sightAt[s.name] and now - sightAt[s.name] < SIGHT_GAP then return end
    sightAt[s.name] = now
    local zone = API.ZoneName()
    remember(s.name, zone, API.MyKey())
    if GF.Comm and GF.Comm.Guild then GF.Comm:Guild("WS", { e = s.name, z = zone }, "NORMAL") end
    GF:Fire("GF_WANTED_SEEN", p)
end

--- Who's on the list right now: the ones I can see first, then the guild's word, longest about first.
-- { e = { name, p, here, t, first, by, zone, mark }, ... }
function N:Nearby()
    local now, out = API.Time(), {}
    local off = settings().wantedSightings == false or inBattle() or N:Snoozed()
    for name, e in pairs(near) do
        local p = N:Get(name)
        if not (p and p.status == "wanted") or now - e.t > FORGET then
            near[name] = nil
        elseif not off and not fresh(e, now) then
            e.p = p
            out[#out + 1] = e
        end
    end
    tsort(out, function(a, b)
        if a.here ~= b.here then return a.here end
        if a.first ~= b.first then return a.first < b.first end
        -- turned up together: skull, cross, square, in that order
        local am, bm = a.mark or 0, b.mark or 0
        if am ~= bm then return am > bm end
        return a.name < b.name
    end)
    return out
end

--- Looks round again (the list does it every second it's up: a nameplate that just sits there
-- fires nothing).
function N:Rescan()
    if pending or API.UnitIsDead("player") then return end
    scanAll("plate")
end

GF.Comm:Register("WS", function(msg, sender)
    if type(msg) ~= "table" or type(msg.e) ~= "string" or type(sender) ~= "string" then return end
    local R = GF.Roster
    if R and R.IsMember and R:Count() > 0 and not R:IsMember(sender) then return end
    if #msg.e > 24 or not plainField(msg.z, 64) then return end
    local p = N:Get(msg.e)
    if not p or p.status ~= "wanted" then return end
    remember(msg.e, msg.z, sender)
    GF:Fire("GF_WANTED_SEEN", p)
    local now = API.Time()
    if heardAt[msg.e] and now - heardAt[msg.e] < SIGHT_GAP then return end
    heardAt[msg.e] = now
    -- only on the list if you're close enough to do something about it, and not if you can see them
    local here = API.ZoneName()
    if msg.z and here and msg.z == here and not inBattle() and not N:Snoozed() then
        local e = near[msg.e]
        if e and e.here and not fresh(e, now) then return end
        if not e or now - e.t > FORGET then
            e = { name = msg.e, first = now }
            near[msg.e] = e
        end
        e.t, e.here, e.by, e.zone = now, false, sender, msg.z
        GF:Fire("GF_WANTED_NEAR", e)
    end
end)

-------------------------------------------------------------------------------
-- Tooltips
-------------------------------------------------------------------------------
local SKULL = "Interface\\AddOns\\Greenfields\\Media\\icon_skull"

local function onUnitTooltip(tooltip)
    if settings().tooltipWanted == false then return end
    if type(tooltip) ~= "table" or type(tooltip.GetUnit) ~= "function" or type(tooltip.AddLine) ~= "function" then return end
    local ok, _, unit = pcall(tooltip.GetUnit, tooltip)
    unit = ok and CleanString(unit) or nil
    if not unit or not enemyPlayer(unit) then return end
    local key = API.UnitKey(unit)
    local p = key and N:Get(key)
    if not p then return end
    if p.status == "wanted" then
        tooltip:AddLine(("|T%s:14:14:0:0|t WANTED: %s on their head"):format(SKULL, N:PointsText(p.bounty)), 1, 0.30, 0.24)
        local bodies = p.bodies or #p.open
        local done
        if bodies == 0 then
            local u = p.putUps and p.putUps[1]
            done = sentence("Put up by " .. (u and U.StripCodes(nameOf(u.by)) or "hand") .. ((u and u.w) and (": " .. u.w) or ""))
        else
            done = p.spread > 1 and ("Done over %d of us, %d different."):format(bodies, p.spread) or ("Done over %d of us."):format(bodies)
            if p.putUps and #p.putUps > 0 then done = done .. " Put up by hand too." end
        end
        if (p.priors or 0) > 0 then done = done .. " Priors: " .. p.priors .. "." end
        tooltip:AddLine(done, 0.85, 0.76, 0.62, true)
    else
        local by = p.lastClaim and (" Last sorted out by " .. U.StripCodes(nameOf(p.lastClaim.by)) .. ".") or ""
        local priors = (p.priors or 0) > 0 and (" Priors: %d."):format(p.priors) or ""
        tooltip:AddLine(("Known to Greenfields.%s%s"):format(priors, by), 0.85, 0.76, 0.62)
    end
    if type(tooltip.Show) == "function" then tooltip:Show() end
end

-------------------------------------------------------------------------------
-- Doctor
-------------------------------------------------------------------------------
function N:DoctorLines(add)
    local function has(path)
        local t = _G
        for part in path:gmatch("[^%.]+") do
            if type(t) ~= "table" then return false end
            t = rawget(t, part)
        end
        return t ~= nil
    end
    add("Most Wanted: %d deaths watched, %d killers named (last: %s); %d claims", diag.deaths, diag.named, diag.why, diag.claims)
    add("Most Wanted: %d enemy reads, %d with the name hidden; %d killing blows on a hidden target; death recap: %s",
        diag.reads, diag.hidden, diag.kbHidden, diag.recap)
    add("Most Wanted APIs: GetPlayerInfoByGUID %s, UnitSex %s, C_DeathRecap %s, honour line %s",
        tostring(has("GetPlayerInfoByGUID")), tostring(has("UnitSex")), tostring(has("C_DeathRecap.GetRecapEvents")),
        tostring(fmtToPattern(CleanString(G("COMBATLOG_HONORGAIN"))) ~= nil))
    add("Most Wanted list: %d clicks to target; last thing the client blocked for Greenfields: %s", diag.clicks, diag.blocked)
    local b = self:Board()
    local byHand = 0
    for _, p in ipairs(b.wanted) do if p.byHand then byHand = byHand + 1 end end
    add("Most Wanted board: %d wanted (%d put up by hand), %d dealt with, %d bounty hunters", #b.wanted, byHand, #b.dealt, #b.hunters)
end

-------------------------------------------------------------------------------
-- Wiring
-------------------------------------------------------------------------------
function N:OnInit()
    local owner = "Nemesis"
    GF:RegisterEvent("PLAYER_DEAD", function() GF:Safe("wanted:dead", onDead) end, owner)
    GF:RegisterEvent("PLAYER_ALIVE", onUp, owner)
    GF:RegisterEvent("PLAYER_UNGHOST", onUp, owner)
    GF:RegisterEvent("NAME_PLATE_UNIT_ADDED", function(_, unit)
        unit = CleanString(unit)
        if unit then readUnit(unit, "plate") end
    end, owner)
    GF:RegisterEvent("PLAYER_TARGET_CHANGED", function() readUnit("target", "target") end, owner)
    GF:RegisterEvent("UPDATE_MOUSEOVER_UNIT", function() readUnit("mouseover", "mouse") end, owner)
    GF:RegisterEvent("UNIT_TARGET", function(_, unit)
        unit = CleanString(unit)
        if unit and (unit:find("^nameplate") or unit == "target" or unit == "mouseover" or unit == "focus") then
            readUnit(unit, unit == "target" and "target" or "plate")
        end
    end, owner)
    GF:RegisterEvent("PARTY_KILL", onPartyKill, owner)
    GF:RegisterEvent("CHAT_MSG_COMBAT_HONOR_GAIN", onHonor, owner)
    GF:RegisterEvent("PLAYER_ENTERING_WORLD", function() myGUID = nil end, owner)
    -- anything the client stops Greenfields doing goes in /gf doctor
    local function stopped(kind)
        return function(_, addon, fn)
            if CleanString(addon) ~= GF.ADDON then return end
            diag.blocked = ("%s (%s)"):format(tostring(CleanString(fn) or "?"), kind)
        end
    end
    GF:RegisterEvent("ADDON_ACTION_BLOCKED", stopped("blocked"), owner)
    GF:RegisterEvent("ADDON_ACTION_FORBIDDEN", stopped("forbidden"), owner)
end

function N:OnLogin()
    loginAt = API.Time()
    API.TooltipPostCall("Unit", onUnitTooltip)
    -- in a fight with enemy players about, keep an eye on the nameplates (who's on you)
    GF:Ticker(1, function()
        if pending or not API.InCombat() then return end
        if API.Time() - lastEnemy > 60 then return end
        scanAll("fight")
    end)
    GF:Ticker(60, prune)
end

GF:On("GF_GUILD_READY", function() N:Invalidate() end)
-- a claim waiting on the death that priced it
GF:On("GF_WANTED_CHANGED", function() GF:Safe("wanted:retry", retryWaiting) end)
-- who's whose alt lives in the profile docs, and the board rolls alts up to their mains
GF:On("GF_STORE_CHANGED", function(name)
    if name == "profile" then GF:Debounce("wanted-profiles", 5, function() N:Invalidate() end) end
end)
GF:On("GF_ROSTER_UPDATED", function() GF:Debounce("wanted-roster", 5, function() N:Invalidate() end) end)
