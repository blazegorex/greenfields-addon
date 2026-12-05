--[[ Greenfields - Modules/Pugs.lua
     Pugs: the strangers we make up the numbers with. Group with one for ten minutes and you get
     asked how they went: Kudos or Pleb, plus a tag or two. Every vote goes in the shared "pugs"
     dataset with your name on it, the guild works the same stars out of the same votes, and come
     raid night an officer can open the Pug finder: one click whispers the top-rated pugs.

     This file is the data side only. It fires events; Modules/PugsUI.lua owns the Pugs tab, the
     rating card, the Pug finder and every toast.

     Who's who: a pug is their full name ("Randy McGee"), never the bare first name (first names
     repeat on Forever). Their id is IdOf(full) = lower case, spaces to "_". The GUID rides along when
     the client shows it. Guildies are anyone whose full name or GUID is on the guild roster (or was,
     this session), or that UnitIsInMyGuild says yes to. Nobody's recorded until the roster's in.

     Local (never synced):
       GF.cdb.pugs = { met = { [id] = { n, g, c, r, l, gu, z, first, last, secs, runs, seen, mute } },
                       asks = { { id, t, z, secs, pugs = { ids }, people = { [id] = {n, c, l, r, secs} }, later } },
                       quietUntil, live (the session, kept for a /reload) }
       GF.db.pugs  = { rang = { [id] = { t, by } }, bounced = { [id] = t }, replied = { [id] = { t, text, yes } },
                       noRing = { [id] = t }, saidNo = { [id] = t }, pleb = { day, n }, log = { send times },
                       seen = { [id] = { t, l, gu, c } } }

     Synced, dataset "pugs" (code "pg"), bucketed so the index stays small whatever the vote count:
       "<voterKey>:<voterFullId>:<b>"  { v = { [pugId] = { p, v, tg, t, c, l, g, gu, z } } }   b = byte sum % BUCKETS
       "!clear:<pugId>:<authorKey>"  { t }   officers: votes on them up to t stop counting
       "!voter:<voterFullId>:<authorKey>" { t }   officers: that voter's votes up to t stop counting
     (a marker's id carries its author, so nobody can write over anyone else's; the Book only honours
     one whose author is an officer, the newest per pug / per voter)
     Op "PR" { i = { ids }, k = "r" (whispered) | "n" (don't whisper: a hard no) | "s" (said no: a week off)
     | "c" (allow whispers: an officer clears the lot) }: shared whisper stamps (guild).

     Public (the contract in docs/CORE_API.md): Book, Get, IdOf, Tags, TagMask, TierOf, CanRate, Rate,
     Retract, Clear, ClearVoter, Met, InMyGroup, Asks, Answer, Later, Drop, Quiet, TestAsk,
     RingCandidates, RingMessage, Ring, RingStatus, MarkKeen, NoRing, RingAgain, InviteKeen, Invite, Scan,
     EndSession, Prune, Settling; P.Soon / P.After (the one clock both files wait on); P.T (tunables), P.session,
     P.diag, P.ring, P.ValidDoc.
     Events: GF_PUGS_CHANGED, GF_PUG_ASK(ask), GF_PUG_RATED(entry, v, source), GF_PUG_REFUSED(id, why, source),
     GF_PUG_REPLIED(entry, yes), GF_PUG_RING(id, status, detail) / GF_PUG_RING(nil, kind[, ids, cause]). ]]

local _, GF = ...
local API, U = GF.API, GF.Util
local CleanString, CleanNumber, Readable = API.CleanString, API.CleanNumber, API.Readable
local type, pairs, ipairs, tostring, tonumber, next, pcall = type, pairs, ipairs, tostring, tonumber, next, pcall
local floor, ceil, max, min = math.floor, math.ceil, math.max, math.min
local tsort, concat, tremove = table.sort, table.concat, table.remove

local P = GF:NewModule("Pugs")
GF.Pugs = P

local DATA = "pugs"
local KEEP_DAYS = 180
local DAY = 86400

-- Tunables. Tests shrink them, so everything reads them live.
local T = {
    MIN_SECS = 600,      -- this long together and they're worth asking about
    OUT_GRACE = 300,     -- missing from full reads this long: they've left
    INST_GRACE = 600,    -- out of the session's instance this long: the run's over
    VOTE_GAP = 43200,    -- asked about or rated: no more asks about them for this long
    ASK_TTL = 86400,     -- an unanswered ask waits this long
    MET_DAYS = 30,       -- met this recently to rate them
    SCAN = 60,           -- seconds between group reads
    RING_GAP = 21600,    -- whispered: not again for this long (anyone in the guild)
    BOUNCE_GAP = 1800,   -- offline: leave them this long
    RING_BATCH = 5,      -- whispers per click (drops to 1 if the client blocks one)
    RING_ECHO = 8,       -- no echo or answer this long after a Send: unsure it went, so it's taken back
    RING_CAP = 25,       -- whispers per 6 hours from this account
    PLEB_DAY = 15,       -- new plebs a day
    BUCKETS = 10,        -- docs per voter
    BUCKET_MAX = 15,     -- votes per doc
    SAID_NO_DAYS = 7,    -- a "nah" keeps them off the Pug finder this long (anyone in the guild)
    SETTLE = 120,        -- after login: no rewriting my buckets till the guild's copy has had time to come in
}
P.T = T

-- the group I'm in now: started (server time), inInstance, z (where), members = { [id] = { secs, lastSeen, joined, ... } }
P.session = { started = nil, inInstance = false, z = nil, members = {}, byGuid = {} }

-- what the client did, for /gf doctor
local diag = {
    scans = 0, complete = 0, incomplete = 0, notReady = 0, skippedNoSurname = 0, skippedSecret = 0,
    lastRead = "none yet", sender = "none yet", sent = 0, informs = 0, bounces = 0, replies = 0,
    replySecret = 0, batchWhy = nil, block = "nothing", menu = "not hooked", asks = 0, noAsk = "none yet",
    undone = 0, unsure = 0,
}
P.diag = diag

local function G(name) return rawget(_G, name) end

--- pcalls a client global; the results are raw, so Clean whatever's used.
local function call(fname, ...)
    local f = G(fname)
    if type(f) ~= "function" then return nil end
    local ok, a, b, c, d = pcall(f, ...)
    if not ok then return nil end
    return a, b, c, d
end

local function settings() return GF.db and GF.db.settings or {} end
local function now() return API.ServerTime() end

-------------------------------------------------------------------------------
-- One clock for all of Pugs (this file and PugsUI.lua): every wait shares one live C_Timer, so
-- a login into a group costs the client one handle, not five (FOREVER_FACTS G18: about 50 all up).
-------------------------------------------------------------------------------
local jobs, jobSeq = {}, 0       -- jobs[key] = { due, fn, n }
local clock, clockAt             -- the live handle and when it goes off (API.Time())
local arm

local function pump()
    clock, clockAt = nil, nil
    local t, due = API.Time(), {}
    for key, j in pairs(jobs) do
        if j.due <= t + 0.01 then due[#due + 1] = { key, j } end
    end
    tsort(due, function(a, b) return a[2].due < b[2].due or (a[2].due == b[2].due and a[2].n < b[2].n) end)
    for _, kj in ipairs(due) do
        -- a job may have been pushed out or replaced by one that ran before it
        if jobs[kj[1]] == kj[2] then
            jobs[kj[1]] = nil
            GF:Safe("pugs:clock", kj[2].fn)
        end
    end
    arm()
end

--- (Re)arms the one live timer for the soonest job.
function arm()
    local soonest
    for _, j in pairs(jobs) do
        if not soonest or j.due < soonest then soonest = j.due end
    end
    if not soonest then return end
    if clock and clockAt <= soonest + 0.001 then return end
    if clock then clock:Cancel() end
    if not (C_Timer and C_Timer.NewTimer) then return end
    local wait = max(0, soonest - API.Time())
    clockAt = API.Time() + wait
    clock = C_Timer.NewTimer(wait, function() GF:Safe("pugs:clock", pump) end)
end

--- Soon(key, sec, fn): fn once, sec after the last Soon(key) (GF:Debounce on the one clock).
function P.Soon(key, sec, fn)
    jobSeq = jobSeq + 1
    jobs[key] = { due = API.Time() + max(0, tonumber(sec) or 0), fn = fn, n = jobSeq }
    arm()
end

--- After(sec, fn): fn once, sec from now (GF:After on the one clock).
function P.After(sec, fn)
    P.Soon({}, sec, fn)
end

local loginAt          -- API.Time() at PLAYER_LOGIN (any login or /reload): the run restore's grace
local settleFrom       -- API.Time() at a real login (PLAYER_ENTERING_WORLD isInitialLogin), never a /reload

--- Settling() -> true for T.SETTLE seconds after a real login. A stale local copy (a crash that lost
-- the SavedVariables, or a second PC) would otherwise rewrite a bucket over the guild's newer one, so
-- no rating or taking a vote back till the sync's had its go. A /reload keeps its SavedVariables, so
-- it doesn't settle.
function P:Settling()
    return settleFrom ~= nil and API.Time() - settleFrom < (tonumber(T.SETTLE) or 0)
end

-------------------------------------------------------------------------------
-- Tags (bits are synced: never renumber; labels can change)
-------------------------------------------------------------------------------
local TAGS = {
    { bit = 1, key = "tank", text = "Tank", kind = "role" },
    { bit = 2, key = "healer", text = "Healer", kind = "role" },
    { bit = 3, key = "melee", text = "Melee", kind = "role" },
    { bit = 4, key = "ranged", text = "Ranged", kind = "role" },
    { bit = 5, key = "tactics", text = "Knows the fights", kind = "good" },
    { bit = 6, key = "pumps", text = "Pumps", kind = "good" },
    { bit = 7, key = "value", text = "Friendly", kind = "good" },
    { bit = 8, key = "snacks", text = "Brings consumes", kind = "good" },
    { bit = 9, key = "rez", text = "Rezzed me", kind = "good" },
    { bit = 10, key = "ninja", text = "Ninja looter", kind = "bad" },
    { bit = 11, key = "puller", text = "Overpulls", kind = "bad" },
    { bit = 12, key = "runner", text = "Left mid-run", kind = "bad" },
    { bit = 13, key = "afk", text = "AFK mid-pull", kind = "bad" },
    { bit = 14, key = "fire", text = "Stood in the fire", kind = "bad" },
    { bit = 15, key = "mouthy", text = "Toxic", kind = "bad" },
}
local TAG_BY_BIT, TAG_BY_KEY = {}, {}
for _, t in ipairs(TAGS) do TAG_BY_BIT[t.bit], TAG_BY_KEY[t.key] = t, t end
local MAX_TAGS, MAX_MASK, NINJA = 3, 32767, 10

local function hasBit(mask, b) return floor(mask / 2 ^ (b - 1)) % 2 == 1 end

--- The bits set in a mask, or nil when it isn't one.
local function maskBits(mask)
    if mask == nil then return {} end
    if type(mask) ~= "number" or mask ~= mask or mask < 0 or mask > MAX_MASK or floor(mask) ~= mask then return nil end
    local bits = {}
    for b = 1, #TAGS do
        if hasBit(mask, b) then bits[#bits + 1] = b end
    end
    return bits
end

--- Three tags at most, good ones only with kudos, bad ones only with a pleb.
local function maskFits(mask, v)
    local bits = maskBits(mask)
    if not bits or #bits > MAX_TAGS then return false end
    for _, b in ipairs(bits) do
        local kind = TAG_BY_BIT[b].kind
        if (kind == "good" and v ~= 1) or (kind == "bad" and v ~= -1) then return false end
    end
    return true
end

function P:Tags()
    local out = {}
    for i, t in ipairs(TAGS) do out[i] = { bit = t.bit, key = t.key, text = t.text, kind = t.kind } end
    return out
end

--- TagMask(1, 5) or TagMask("tank", "tactics") -> the mask (0 for none).
function P:TagMask(...)
    local mask, seen = 0, {}
    for i = 1, select("#", ...) do
        local x = select(i, ...)
        local t = TAG_BY_BIT[x] or TAG_BY_KEY[x]
        if t and not seen[t.bit] then
            seen[t.bit] = true
            mask = mask + 2 ^ (t.bit - 1)
        end
    end
    return mask
end

--- The tag for a bit or a key, or nil.
function P:TagInfo(x)
    local t = TAG_BY_BIT[x] or TAG_BY_KEY[x]
    return t and { bit = t.bit, key = t.key, text = t.text, kind = t.kind } or nil
end

-------------------------------------------------------------------------------
-- Stars and tiers (worked out from the half-star shown, so what you see is what filters). SuperPleb
-- (1.5 stars or less) takes at least two players' plebs with next to no kudos: the ones to avoid.
-------------------------------------------------------------------------------
local TIERS = {
    superpleb = { key = "superpleb", text = "SuperPleb", color = { 1.00, 0.39, 0.36 } },
    pleb = { key = "pleb", text = "Pleb", color = { 1.00, 0.58, 0.25 } },
    ok = { key = "ok", text = "OK", color = { 1.00, 0.84, 0.35 } },
    good = { key = "good", text = "Good", color = { 0.34, 0.86, 0.53 } },
    great = { key = "great", text = "Great", color = { 0.45, 1.00, 0.55 } },
    none = { key = "none", text = "Unrated", color = { 0.57, 0.56, 0.54 } },
}

function P:TierOf(half, n)
    local t
    if type(half) ~= "number" or (type(n) == "number" and n < 1) then t = TIERS.none
    elseif half <= 1.5 then t = TIERS.superpleb
    elseif half <= 2.5 then t = TIERS.pleb
    elseif half < 3.5 then t = TIERS.ok
    elseif half <= 4 then t = TIERS.good
    else t = TIERS.great end
    return { key = t.key, text = t.text, color = { t.color[1], t.color[2], t.color[3] } }
end

--- 3.5 -> "3.5", 4 -> "4"
function P:StarsText(half)
    if type(half) ~= "number" then return "" end
    if half % 1 == 0 then return ("%d"):format(half) end
    return ("%.1f"):format(half)
end

--- "4 kudos, 1 pleb"
function P:CountsText(e)
    if type(e) ~= "table" or (e.n or 0) < 1 then return "No votes yet" end
    local parts = {}
    if e.kudos > 0 then parts[#parts + 1] = e.kudos .. " kudos" end
    if e.pleb > 0 then parts[#parts + 1] = e.pleb .. " " .. U.Plural(e.pleb, "pleb") end
    return concat(parts, ", ")
end

local function score(e)
    e.n = e.kudos + e.pleb
    if e.n > 0 then
        e.stars = 1 + 4 * (e.kudos + 0.5) / (e.n + 1)
        e.half = floor(e.stars * 2 + 0.5) / 2
    else
        e.stars, e.half = nil, nil
    end
    e.tier = P:TierOf(e.half, e.n)
    e.oneWord = e.n == 1
end
P.Score = score   -- for the harness's star vectors

-------------------------------------------------------------------------------
-- Names
-------------------------------------------------------------------------------
local sepCache
--- What goes between a first name and a surname (Blizzard's constant when there is one).
local function sep()
    if sepCache then return sepCache end
    local s
    local ok, v = pcall(function()
        local C = G("Constants")
        local N = type(C) == "table" and C.CharacterNameSeparatorConsts
        return type(N) == "table" and N.CHARACTERNAME_SURNAME_SEPARATOR or nil
    end)
    if ok then s = CleanString(v) end
    sepCache = (s and s ~= "") and s or " "
    return sepCache
end

--- 3-48 bytes, no control bytes, "|" or ":", and exactly one separator between two parts.
local function validFull(s)
    if type(s) ~= "string" or not Readable(s) then return false end
    local n = #s
    if n < 3 or n > 48 or s:find("[%c|:]") then return false end
    local sp = sep()
    local a = s:find(sp, 1, true)
    if not a or a == 1 then return false end
    local rest = a + #sp
    if rest > n or s:find(sp, rest, true) then return false end
    return true
end
P.ValidFull = validFull

local function idOf(full) return (full:lower():gsub(" ", "_")) end

--- IdOf("Randy McGee") -> "randy_mcgee" (also takes an id, or a Book entry). nil for anything else.
function P.IdOf(a, b)
    local s = a
    if a == P then s = b end
    if type(s) == "table" then s = s.id end
    if type(s) ~= "string" or s == "" or not Readable(s) then return nil end
    return idOf(s)
end

local function firstOf(full)
    if type(full) ~= "string" then return nil end
    local a = full:find(sep(), 1, true)
    return a and full:sub(1, a - 1) or full
end

--- "Randy McGee-Arugal" / "Randy-Arugal" -> "Randy McGee" / "Randy"
local function stripRealm(name) return (name:gsub("%-[^%s%-]*$", "")) end

--- A field as it may go in a vote: plain text no longer than n, or nil.
local function fit(v, n)
    if type(v) == "string" and Readable(v) and v ~= "" and #v <= n and not v:find("[%c|]") then return v end
    return nil
end

--- unit -> full name, or nil and "secret" / "nosurname".
local function fullNameOf(unit)
    local NU = G("NameUtil")
    if type(NU) == "table" and type(NU.GetUnmodifiedUnitFullName) == "function" then
        local ok, n = pcall(NU.GetUnmodifiedUnitFullName, unit)
        n = ok and CleanString(n) or nil
        if n and n:find(sep(), 1, true) and validFull(n) then return n end
    end
    local first, surname = API.FullName(unit)
    if not first or first == "" then return nil, "secret" end
    if first:find(sep(), 1, true) then
        if validFull(first) then return first end
        return nil, "nosurname"
    end
    if not surname or surname == "" then return nil, "nosurname" end
    local full = first .. sep() .. surname
    if validFull(full) then return full end
    return nil, "nosurname"
end

--- Everything the client will say about a unit, Clean.
local function readUnit(unit)
    local info = { unit = unit }
    local guid = API.UnitGUID(unit)
    if guid and guid:find("^Player%-") and #guid <= 40 then info.guid = guid end
    info.full, info.why = fullNameOf(unit)
    if info.full then info.id = idOf(info.full) end
    info.class = API.UnitClassFile(unit)
    local race = API.UnitRace(unit)
    info.race = fit(race, 24)
    local lvl = API.UnitLevel(unit)
    if type(lvl) == "number" and lvl >= 1 and lvl <= 60 then info.level = floor(lvl) end
    local gname = CleanString((call("GetGuildInfo", unit)))
    if gname and gname ~= "" and not gname:find("[%c|]") then info.guild = gname end
    return info
end

local myFull, myGuid
local function myFullName()
    if not myFull then myFull = fullNameOf("player") end
    return myFull
end
local function myFullId()
    local f = myFullName()
    return f and idOf(f) or nil
end
local function myGUID()
    if not myGuid then myGuid = API.UnitGUID("player") end
    return myGuid
end

local function isMe(info)
    local g = myGUID()
    if info.guid and g then return info.guid == g end
    local f = myFullName()
    return info.full ~= nil and f ~= nil and idOf(info.full) == idOf(f)
end

-------------------------------------------------------------------------------
-- Who's a guildie: the roster's full names and GUIDs, now and ever this session
-------------------------------------------------------------------------------
local roster = { dirty = true, full = {}, guid = {}, everFull = {}, everGuid = {}, surnamed = {} }

local function rosterIndex()
    if not roster.dirty then return roster end
    roster.dirty = false
    local full, guid, surnamed = {}, {}, {}
    local R = GF.Roster
    local function add(name)
        if type(name) == "string" and Readable(name) and name ~= "" then
            local plain = stripRealm(name)
            local id = idOf(plain)
            full[id] = true
            roster.everFull[id] = true
            -- first names the roster gives with a surname: their voters can be told apart by full name
            if plain:find(sep(), 1, true) then surnamed[(firstOf(plain) or plain):lower()] = true end
        end
    end
    for _, m in pairs(R and R.All and R:All() or {}) do
        if type(m) == "table" then
            add(m.name)
            if type(m.guid) == "string" and Readable(m.guid) then
                guid[m.guid] = true
                roster.everGuid[m.guid] = true
            end
        end
    end
    -- namesakes share one row in All(); their full names are all here
    for _, names in pairs(R and R.Clashes and R:Clashes() or {}) do
        for _, n in ipairs(names) do add(n) end
    end
    roster.full, roster.guid, roster.surnamed = full, guid, surnamed
    return roster
end

--- On the roster now (moved in).
local function onRoster(full, guid)
    local r = rosterIndex()
    if type(full) == "string" and r.full[idOf(full)] then return true end
    return type(guid) == "string" and r.guid[guid] == true
end

--- A guildie, as far as anything can tell. A nil or false from the client proves nothing.
local function isGuildie(full, guid, unit)
    local r = rosterIndex()
    if type(full) == "string" then
        local id = idOf(full)
        if r.full[id] or r.everFull[id] then return true end
    end
    if type(guid) == "string" and (r.guid[guid] or r.everGuid[guid]) then return true end
    if type(unit) == "string" then
        local yes = call("UnitIsInMyGuild", unit)
        if Readable(yes) and yes == true then return true end
    end
    return false
end

local function rosterReady()
    local R = GF.Roster
    if not (R and R.ReadAll and R:ReadAll()) then return false end
    return not (R.HiddenRows and R:HiddenRows() > 0)
end

-------------------------------------------------------------------------------
-- Saved state
-------------------------------------------------------------------------------
local function cdbP()
    local c = GF.cdb
    if type(c) ~= "table" then return nil end
    local p = c.pugs
    if type(p) ~= "table" then p = {}; c.pugs = p end
    if type(p.met) ~= "table" then p.met = {} end
    if type(p.asks) ~= "table" then p.asks = {} end
    return p
end

local function dbP()
    local d = GF.db
    if type(d) ~= "table" then return nil end
    local p = d.pugs
    if type(p) ~= "table" then p = {}; d.pugs = p end
    for _, k in ipairs({ "rang", "bounced", "replied", "noRing", "saidNo", "seen", "log" }) do
        if type(p[k]) ~= "table" then p[k] = {} end
    end
    if type(p.pleb) ~= "table" then p.pleb = { day = "", n = 0 } end
    return p
end

local EMPTY = {}
local function metTable() local c = cdbP() return c and c.met or EMPTY end
local function stamps() return dbP() or { rang = {}, bounced = {}, replied = {}, noRing = {}, saidNo = {}, seen = {}, log = {}, pleb = { day = "", n = 0 } } end

--- A "nah" still keeping them off the Pug finder: its time, or nil.
local function saidNoAt(p, id)
    local t = tonumber(p.saidNo and p.saidNo[id])
    if t and now() - t < (tonumber(T.SAID_NO_DAYS) or 7) * DAY then return t end
    return nil
end

-------------------------------------------------------------------------------
-- The dataset
-------------------------------------------------------------------------------
--- id -> "bucket", voterKey, voterFullId, b | "clear", pugId, authorKey | "voter", voterFullId, authorKey | nil
local function parseId(id)
    if type(id) ~= "string" or #id > 140 then return nil end
    local a, by = id:match("^!clear:([^:|]+):([^:|]+)$")
    if a then return "clear", a, by end
    a, by = id:match("^!voter:([^:|]+):([^:|]+)$")
    if a then return "voter", a, by end
    local key, vfull, b = id:match("^([^:|!][^:|]*):([^:|]+):(%d+)$")
    if key then return "bucket", key, vfull, tonumber(b) end
    return nil
end

local ENTRY_KEYS = { p = true, v = true, tg = true, t = true, c = true, l = true, g = true, gu = true, z = true }

local function plainOK(v, n)
    return v == nil or (type(v) == "string" and #v <= n and not v:find("[%c|]"))
end

local function validEntry(key, e, horizon)
    if type(key) ~= "string" or type(e) ~= "table" then return false end
    for k in pairs(e) do
        if not ENTRY_KEYS[k] then return false end
    end
    if not validFull(e.p) or idOf(e.p) ~= key then return false end
    if e.v ~= 1 and e.v ~= -1 then return false end
    if e.tg ~= nil and not maskFits(e.tg, e.v) then return false end
    if type(e.t) ~= "number" or e.t ~= e.t or e.t <= 0 or e.t > horizon then return false end
    if e.c ~= nil and not (type(e.c) == "string" and #e.c <= 16 and e.c:find("^%u+$")) then return false end
    if e.l ~= nil and not (type(e.l) == "number" and e.l >= 1 and e.l <= 60 and floor(e.l) == e.l) then return false end
    if e.g ~= nil and not (type(e.g) == "string" and #e.g <= 40 and e.g:find("^Player%-") and not e.g:find("[%c|]")) then return false end
    return plainOK(e.gu, 32) and plainOK(e.z, 32)
end

--- ValidDoc(id, data): the dataset's validator (exported for the harness, and run before every Put).
local function validDoc(id, d)
    local kind, a, b, c = parseId(id)
    if not kind or type(d) ~= "table" then return false end
    local horizon = now() + DAY
    if kind ~= "bucket" then
        if #a > 64 or #b > 48 then return false end
        for k in pairs(d) do
            if k ~= "t" then return false end
        end
        return type(d.t) == "number" and d.t == d.t and d.t > 0 and d.t <= horizon
    end
    if #a > 48 or #b > 64 or c >= 64 then return false end
    for k in pairs(d) do
        if k ~= "v" then return false end
    end
    if type(d.v) ~= "table" then return false end
    local n = 0
    for key, e in pairs(d.v) do
        n = n + 1
        if n > T.BUCKET_MAX or not validEntry(key, e, horizon) then return false end
    end
    return true
end
P.ValidDoc = validDoc

local function isOfficer(key)
    local R = GF.Roster
    return R and R.IsOfficer and R:IsOfficer(key) or false
end

GF.Store:Define({
    -- a full bucket is up to ~5 KB: three to an update, so one sync can't hold up every other message
    name = DATA, code = "pg", owner = "shared", keepDays = KEEP_DAYS, batch = 3,
    -- structural only: who's still a guildie (or an officer) is the Book's call, so every client's digest
    -- agrees whatever its roster says
    canWrite = function(author, id, new, old)
        local kind, key, by = parseId(id)
        if not kind or type(author) ~= "string" then return false end
        -- a marker is its author's: the id says whose
        if kind ~= "bucket" then return by == author end
        if new then return type(new) == "table" and key == author end
        if old then return key == author or isOfficer(author) end
        -- a tombstone for a doc we never held: the id (or an officer) is the proof
        return key == author or isOfficer(author)
    end,
    validate = validDoc,
    onChange = function() P:Invalidate() end,
})

-------------------------------------------------------------------------------
-- The Book: every pug anyone's rated, worked out the same on every client
-------------------------------------------------------------------------------
local book

function P:Invalidate()
    book = nil
    P.Soon("pugs-changed", 0.3, function() GF:Fire("GF_PUGS_CHANGED") end)
end

--- A voter's family: their main, only when the profile's claim names someone on the roster now.
local function family(key)
    local prof = GF.Store:Get("profile", key)
    local m = type(prof) == "table" and prof.main
    local R = GF.Roster
    if type(m) == "string" and m ~= "" and m ~= key and #m <= 48 and not m:find("|", 1, true)
        and R and R:IsMember(m) then
        return m
    end
    return key
end

local function newestFirst(a, b)
    if a.t ~= b.t then return a.t > b.t end
    if a.key ~= b.key then return a.key < b.key end
    return a.voter < b.voter
end

local function newEntry(id)
    return { id = id, kudos = 0, pleb = 0, n = 0, tags = {}, top = {}, kudosBy = {}, plebBy = {}, votes = {} }
end

--- Name, class and the rest: my own look and the newest vote, whichever's fresher.
local function identity(e, votes, mr, sight)
    local v = votes[1]
    local mt = mr and (mr.seen or mr.last) or 0
    local fresh = v and v.t > mt
    local function pick(vf, mf)
        if fresh then
            if vf ~= nil then return vf end
            return mf
        end
        if mf ~= nil then return mf end
        return vf
    end
    e.name = pick(v and v.p, mr and validFull(mr.n) and mr.n or nil)
    e.class = pick(v and v.c, mr and mr.c)
    e.level = pick(v and v.l, mr and mr.l)
    e.guild = pick(v and v.gu, mr and mr.gu)
    e.where = pick(v and v.z, mr and mr.z)
    e.guid = pick(v and v.g, mr and mr.g)
    e.race = mr and mr.r or nil
    e.met = mr
    e.seen = mr and mr.seen or nil
    if type(sight) == "table" and type(sight.t) == "number" then
        if not e.seen or sight.t > e.seen then
            e.seen = sight.t
            e.level = sight.l or e.level
            e.guild = sight.gu or e.guild
            e.class = sight.c or e.class
        end
    end
    e.first = firstOf(e.name)
end

local function finish(e, dp)
    score(e)
    -- role: the role tag with the most votes; a tie is no role. None: a guess from their class.
    local best, bestN, tie = nil, 0, false
    for _, key in ipairs({ "tank", "healer", "melee", "ranged" }) do
        local n = e.tags[TAG_BY_KEY[key].bit] or 0
        if n > bestN then best, bestN, tie = key, n, false
        elseif n > 0 and n == bestN then tie = true end
    end
    e.role = (not tie) and best or nil
    if not e.role and e.class and GF.Raids and GF.Raids.DefaultRole then
        local ok, r = pcall(GF.Raids.DefaultRole, e.class)
        if ok and type(r) == "string" then e.roleGuess, e.guessed = r, true end
    end
    -- the two most-voted tags that aren't roles, lowest bit first in a tie
    local top = {}
    for bit, n in pairs(e.tags) do
        if TAG_BY_BIT[bit] and TAG_BY_BIT[bit].kind ~= "role" and n > 0 then top[#top + 1] = bit end
    end
    tsort(top, function(a, b)
        if e.tags[a] ~= e.tags[b] then return e.tags[a] > e.tags[b] end
        return a < b
    end)
    e.top = { top[1], top[2] }
    e.ninja = (e.tags[NINJA] or 0) > 0
    e.warn = e.ninja and TAG_BY_BIT[NINJA].text or nil
    tsort(e.kudosBy)
    tsort(e.plebBy)
    e.metOnly = e.n == 0 and e.met ~= nil
    e.rang = type(dp.rang[e.id]) == "table" and dp.rang[e.id] or nil
    e.bounced = tonumber(dp.bounced[e.id])
    e.replied = type(dp.replied[e.id]) == "table" and dp.replied[e.id] or nil
    e.noRing = tonumber(dp.noRing[e.id])
    e.saidNo = saidNoAt(dp, e.id)
end

local COMPARE = {}

local function byStars(a, b)
    local ar, br = a.n > 0, b.n > 0
    if ar ~= br then return ar end
    if ar then
        if a.half ~= b.half then return a.half > b.half end
        if a.n ~= b.n then return a.n > b.n end
    end
    local al, bl = a.last or 0, b.last or 0
    if al ~= bl then return al > bl end
    return (a.name or a.id) < (b.name or b.id)
end
COMPARE.stars = byStars
COMPARE.seen = function(a, b)
    local as, bs = a.seen or 0, b.seen or 0
    if as ~= bs then return as > bs end
    return byStars(a, b)
end
COMPARE.recent = function(a, b)
    local am = max(a.last or 0, a.met and a.met.last or 0)
    local bm = max(b.last or 0, b.met and b.met.last or 0)
    if am ~= bm then return am > bm end
    return byStars(a, b)
end
COMPARE.name = function(a, b)
    local an, bn = (a.name or a.id):lower(), (b.name or b.id):lower()
    if an ~= bn then return an < bn end
    return a.id < b.id
end
COMPARE.most = function(a, b)
    if a.n ~= b.n then return a.n > b.n end
    return byStars(a, b)
end

--- Sort(list, "stars" | "seen" | "recent" | "name" | "most") in place; ties go the same way everywhere.
function P:Sort(list, mode)
    tsort(list, COMPARE[mode] or byStars)
    return list
end
function P.Compare(mode) return COMPARE[mode] or byStars end

local function buildBook()
    local all = GF.Store:All(DATA)
    local R = GF.Roster
    -- officers' markers first (each one's its author's; only an officer's counts, the newest per pug
    -- or voter)
    local clears, voterMarks = {}, {}
    for id, d in pairs(all) do
        local kind, a, by = parseId(id)
        if (kind == "clear" or kind == "voter") and type(d) == "table" and type(d.t) == "number" then
            local rec = GF.Store:Rec(DATA, id)
            if type(rec) == "table" and type(rec.a) == "string" and rec.a == by and isOfficer(rec.a) then
                local tbl = kind == "clear" and clears or voterMarks
                if not tbl[a] or d.t > tbl[a] then tbl[a] = d.t end
            end
        end
    end
    -- every vote that still counts, by pug: from someone on the roster now (their full name too,
    -- when the roster gives surnames, so a namesake joining doesn't bring a leaver's votes back), and
    -- never older than the markers that could cover it live
    local ri = rosterIndex()
    local oldest = now() - KEEP_DAYS * DAY
    local fams, raw = {}, {}
    for id, d in pairs(all) do
        local kind, key, vfull = parseId(id)
        if kind == "bucket" and type(d) == "table" and type(d.v) == "table" and R and R:IsMember(key)
            and (ri.full[vfull] or not ri.surnamed[key:lower()]) then
            local fam = fams[key]
            if not fam then fam = family(key); fams[key] = fam end
            local vm = voterMarks[vfull]
            for pid, e in pairs(d.v) do
                if type(pid) == "string" and type(e) == "table" and (e.v == 1 or e.v == -1) and type(e.t) == "number"
                    and e.t > oldest and type(e.p) == "string" and not (vm and e.t <= vm)
                    and not (clears[pid] and e.t <= clears[pid]) then
                    local list = raw[pid]
                    if not list then list = {}; raw[pid] = list end
                    list[#list + 1] = { key = key, voter = vfull, fam = fam, own = key == fam, v = e.v,
                        tg = type(e.tg) == "number" and e.tg or 0, t = e.t, p = e.p, c = e.c, l = e.l, g = e.g, gu = e.gu, z = e.z }
                end
            end
        end
    end

    local met, dp = metTable(), stamps()
    local me = API.MyKey()
    local myFam = me and family(me)
    local list, byId = {}, {}
    for pid, votes in pairs(raw) do
        tsort(votes, newestFirst)
        local mr = type(met[pid]) == "table" and met[pid] or nil
        -- one name, two people: only the votes on the newest face count
        local guid = mr and type(mr.g) == "string" and mr.g or nil
        if not guid then
            for _, v in ipairs(votes) do
                if v.g then guid = v.g break end
            end
        end
        local newFace = false
        if guid then
            local keep = {}
            for _, v in ipairs(votes) do
                if v.g and v.g ~= guid then newFace = true else keep[#keep + 1] = v end
            end
            votes = keep
        end
        -- one vote a family: the main's own beats any alt's, otherwise the newest alt
        local pick = {}
        for _, v in ipairs(votes) do
            local cur = pick[v.fam]
            if not cur or (v.own and not cur.own) then pick[v.fam] = v end
        end
        local counted = {}
        for _, v in pairs(pick) do counted[#counted + 1] = v end
        tsort(counted, newestFirst)
        local e = newEntry(pid)
        identity(e, votes, mr, dp.seen[pid])
        if e.name and not onRoster(e.name, e.guid) and (#counted > 0 or mr) then
            e.newFace = newFace or nil
            for _, v in ipairs(counted) do
                if v.v == 1 then
                    e.kudos = e.kudos + 1
                    e.kudosBy[#e.kudosBy + 1] = v.fam
                else
                    e.pleb = e.pleb + 1
                    e.plebBy[#e.plebBy + 1] = v.fam
                end
                for _, bit in ipairs(maskBits(v.tg) or {}) do e.tags[bit] = (e.tags[bit] or 0) + 1 end
                e.votes[#e.votes + 1] = { by = v.fam, key = v.key, voter = v.voter, v = v.v, tg = v.tg, t = v.t }
                if myFam and v.fam == myFam then e.mine = { v = v.v, tg = v.tg, t = v.t, by = v.key } end
            end
            e.last = counted[1] and counted[1].t or nil
            finish(e, dp)
            list[#list + 1] = e
            byId[pid] = e
        end
    end
    -- the ones I've grouped with that nobody's rated
    for pid, mr in pairs(met) do
        if not byId[pid] and type(pid) == "string" and type(mr) == "table" and validFull(mr.n)
            and not onRoster(mr.n, mr.g) then
            local e = newEntry(pid)
            identity(e, {}, mr, dp.seen[pid])
            finish(e, dp)
            list[#list + 1] = e
            byId[pid] = e
        end
    end
    tsort(list, byStars)
    return { list = list, byId = byId }
end

function P:Book()
    if not book then
        local ok, b = GF:Safe("pugs:book", buildBook)
        book = ok and b or { list = {}, byId = {} }
    end
    return book
end

function P:Get(x)
    local id = P.IdOf(x)
    return id and self:Book().byId[id] or nil
end

--- Passes(entry, { stars = "any"|"3"|"4"|"unrated"|"plebs", min, role, lvl60, search, class, mine }): the
-- Pugs view's filters, here so the Pug finder filters the same way.
function P:Passes(e, f)
    if type(e) ~= "table" then return false end
    if type(f) ~= "table" then return true end
    local st = f.stars
    if st == "3" or st == 3 then
        if e.n < 1 or e.half < 3 then return false end
    elseif st == "4" or st == 4 then
        if e.n < 1 or e.half < 4 then return false end
    elseif st == "unrated" then
        if e.n > 0 then return false end
    elseif st == "plebs" then
        if e.n < 1 or e.half > 2.5 then return false end
    end
    if type(f.min) == "number" and (e.n < 1 or e.half < f.min) then return false end
    if f.role and f.role ~= "any" then
        local r = e.role or e.roleGuess
        if r ~= f.role then return false end
    end
    if f.lvl60 and e.level ~= 60 then return false end
    if f.class and f.class ~= "any" and e.class ~= f.class then return false end
    if f.mine and not e.mine then return false end
    if type(f.search) == "string" and f.search ~= "" then
        if not (U.Matches(e.name, f.search) or U.Matches(e.guild, f.search)) then return false end
    end
    return true
end

-------------------------------------------------------------------------------
-- Met
-------------------------------------------------------------------------------
--- Met(days) -> the pugs I've grouped with lately, newest first (copies, with .id).
function P:Met(days)
    days = tonumber(days) or T.MET_DAYS
    local out, cut = {}, now() - days * DAY
    for id, m in pairs(metTable()) do
        if type(id) == "string" and type(m) == "table" and type(m.last) == "number" and m.last >= cut then
            local c = U.Copy(m)
            c.id = id
            out[#out + 1] = c
        end
    end
    tsort(out, function(a, b)
        if a.last ~= b.last then return a.last > b.last end
        return a.id < b.id
    end)
    return out
end

local function addMetSecs(id, sec)
    local m = metTable()[id]
    if type(m) == "table" and sec > 0 then m.secs = (tonumber(m.secs) or 0) + sec end
end

local function touchMet(id, info, z, fresh)
    local c = cdbP()
    if not c then return end
    local t = now()
    local m = c.met[id]
    if type(m) ~= "table" then
        m = { first = t, secs = 0, runs = 0 }
        c.met[id] = m
    end
    m.n = info.full or m.n
    m.g = info.guid or m.g
    m.c = info.class or m.c
    m.r = info.race or m.r
    m.l = info.level or m.l
    m.gu = info.guild or m.gu
    m.z = z or m.z
    m.last, m.seen = t, t
    if fresh then m.runs = (tonumber(m.runs) or 0) + 1 end
end

--- id or name -> { id, full, guid, met } (full nil when nobody can name them).
local function resolve(x)
    local id = P.IdOf(x)
    if not id then return nil end
    local full = validFull(x) and x or nil
    local m = metTable()[id]
    m = type(m) == "table" and m or nil
    local sm = P.session.members[id]
    -- the Book, built if it's been let go: a pug someone else rated has no other name or GUID here
    local e = P:Book().byId[id]
    full = full or (m and validFull(m.n) and m.n) or (sm and sm.n) or (e and e.name) or nil
    return { id = id, full = full, guid = (m and m.g) or (sm and sm.g) or (e and e.guid) or nil, met = m, entry = e }
end

function P:InMyGroup(x)
    local who = resolve(x)
    if not who or not API.InGroup() then return false end
    local CP = G("C_PartyInfo")
    if who.guid and type(CP) == "table" and type(CP.IsGUIDInGroup) == "function" then
        local ok, r = pcall(CP.IsGUIDInGroup, who.guid)
        if ok and Readable(r) and r ~= nil then return r and true or false end
    end
    if not who.full then return false end
    for _, m in ipairs(API.GroupMembers()) do
        if m.unit ~= "player" then
            local f = fullNameOf(m.unit)
            if f and idOf(f) == who.id then return true end
        end
    end
    return false
end

-------------------------------------------------------------------------------
-- Voting
-------------------------------------------------------------------------------
local function bucketOf(pid)
    local s = 0
    for i = 1, #pid do s = s + pid:byte(i) end
    return s % max(1, floor(tonumber(T.BUCKETS) or 10))
end

--- My own bucket docs: { [docId] = data }.
local function myDocs()
    local me, fid = API.MyKey(), myFullId()
    local out = {}
    if not me or not fid then return out end
    local prefix = me .. ":" .. fid .. ":"
    for id, d in pairs(GF.Store:All(DATA)) do
        if id:sub(1, #prefix) == prefix and type(d) == "table" and type(d.v) == "table" then out[id] = d end
    end
    return out
end

--- A fresh copy of a bucket, without anything that wouldn't pass or that's aged out.
local function copyBucket(d)
    local nd = { v = {} }
    if type(d) ~= "table" or type(d.v) ~= "table" then return nd end
    local horizon, oldest = now() + DAY, now() - KEEP_DAYS * DAY
    for k, e in pairs(d.v) do
        if validEntry(k, e, horizon) and e.t > oldest then nd.v[k] = e end
    end
    return nd
end

--- My vote on them as it's stored on this character, or nil.
local function myVoteOn(id)
    for _, d in pairs(myDocs()) do
        local e = d.v[id]
        if type(e) == "table" then return e end
    end
    return nil
end

local function muted(id, t)
    local m = metTable()[id]
    if type(m) == "table" and type(m.mute) == "number" and t - m.mute < T.VOTE_GAP then return true end
    local e = myVoteOn(id)
    return e ~= nil and type(e.t) == "number" and t - e.t < T.VOTE_GAP
end

local function plebDay() return date("!%Y-%m-%d", now() + 8 * 3600) end   -- Mandurah's day

local function plebsToday()
    local p = dbP()
    if not p then return 0 end
    local day = plebDay()
    if p.pleb.day ~= day then p.pleb = { day = day, n = 0 } end
    return tonumber(p.pleb.n) or 0
end

local function metEnough(id)
    local m = metTable()[id]
    if type(m) == "table" and (tonumber(m.secs) or 0) >= T.MIN_SECS and type(m.last) == "number"
        and now() - m.last <= T.MET_DAYS * DAY then
        return true
    end
    local sm = P.session.members[id]
    return sm ~= nil and (sm.secs or 0) >= T.MIN_SECS and P:InMyGroup(id)
end

--- CanRate(nameOrId[, v]) -> ok, reason ("noname", "self", "guildie", "notmet", "plebcap", "invalid")
function P:CanRate(x, v)
    local who = resolve(x)
    if not who or not who.full then return false, "noname" end
    local mine = myFullName()
    if (mine and idOf(mine) == who.id) or (who.guid and who.guid == myGUID()) then return false, "self" end
    if isGuildie(who.full, who.guid) then return false, "guildie" end
    if not metEnough(who.id) then return false, "notmet" end
    -- A namesake on the roster (two guildies with one first name, often someone's own alts) doesn't
    -- stop a vote: each character's votes go in buckets under its full name, so neither can touch the
    -- other's. The Book counts the two as one voter, which can only undercount.
    local me = API.MyKey()
    if v ~= nil and v ~= 1 and v ~= -1 then return false, "invalid" end
    if v == -1 and plebsToday() >= T.PLEB_DAY then
        local e = myVoteOn(who.id)
        if not (e and e.v == -1) then return false, "plebcap" end
    end
    if not me or not mine or not GF.guildReady or GF.gdbKey == "_noguild" then return false, "invalid" end
    return true
end

--- Takes the id out of every waiting ask; an ask with nobody left goes.
local function unask(id)
    local c = cdbP()
    if not c then return end
    for i = #c.asks, 1, -1 do
        local a = c.asks[i]
        if type(a) == "table" and type(a.pugs) == "table" then
            for j = #a.pugs, 1, -1 do
                if a.pugs[j] == id then tremove(a.pugs, j) end
            end
            if #a.pugs == 0 then tremove(c.asks, i) end
        end
    end
end

--- Writes a set of my buckets: all of them pass, or none go.
local function putAll(writes)
    for id, d in pairs(writes) do
        if not validDoc(id, d) then return false end
    end
    for id, d in pairs(writes) do
        if not GF.Store:Put(DATA, id, d) then return false end
    end
    return true
end

--- Rate(nameOrId, 1 | -1, mask[, source]) -> ok, reason. Always runs CanRate first.
function P:Rate(x, v, mask, source)
    local ok, why = self:CanRate(x, v)
    if not ok then return false, why end
    if self:Settling() then return false, "settling" end
    if v ~= 1 and v ~= -1 then return false, "invalid" end
    if mask == 0 then mask = nil end
    if mask ~= nil and not maskFits(mask, v) then return false, "invalid" end
    local who = resolve(x)
    local me, fid = API.MyKey(), myFullId()
    local m = who.met or {}
    local sm = self.session.members[who.id]
    local t = now()
    local entry = {
        p = who.full, v = v, tg = mask, t = t,
        c = (type(m.c) == "string" and #m.c <= 16 and m.c:find("^%u+$")) and m.c or nil,
        l = (type(m.l) == "number" and m.l >= 1 and m.l <= 60) and floor(m.l) or nil,
        g = (type(who.guid) == "string" and who.guid:find("^Player%-") and #who.guid <= 40) and who.guid or nil,
        gu = fit(m.gu, 32), z = fit(m.z or (sm and P.session.z), 32),
    }
    -- an older vote of mine on them comes out of whatever bucket it's in
    local writes, prev = {}, nil
    for id, d in pairs(myDocs()) do
        if d.v[who.id] then
            prev = prev or d.v[who.id]
            local nd = copyBucket(d)
            nd.v[who.id] = nil
            writes[id] = nd
        end
    end
    local bid = me .. ":" .. fid .. ":" .. bucketOf(who.id)
    local nd = writes[bid] or copyBucket(GF.Store:Get(DATA, bid))
    nd.v[who.id] = entry
    -- one too many: the bucket's oldest vote goes
    local count = 0
    for _ in pairs(nd.v) do count = count + 1 end
    while count > T.BUCKET_MAX do
        local oldK, oldT
        for k, e in pairs(nd.v) do
            if k ~= who.id and (not oldT or e.t < oldT or (e.t == oldT and k < oldK)) then oldK, oldT = k, e.t end
        end
        if not oldK then break end
        nd.v[oldK] = nil
        count = count - 1
    end
    writes[bid] = nd
    if not putAll(writes) then return false, "invalid" end
    if v == -1 and not (prev and prev.v == -1) then
        local p = dbP()
        if p then
            plebsToday()
            p.pleb.n = (tonumber(p.pleb.n) or 0) + 1
        end
    end
    if who.met then who.met.mute = t end
    unask(who.id)
    self:Invalidate()
    local e = self:Get(who.id) or { id = who.id, name = who.full, first = firstOf(who.full) }
    GF:Fire("GF_PUG_RATED", e, v, source)
    return true
end

--- Takes this character's vote on them back. -> true | false, "none" | false, "other", byKey (the
-- family's vote is on another of my characters).
function P:Retract(x)
    local who = resolve(x)
    if not who then return false, "noname" end
    local writes = {}
    for id, d in pairs(myDocs()) do
        if d.v[who.id] then
            local nd = copyBucket(d)
            nd.v[who.id] = nil
            writes[id] = nd
        end
    end
    if not next(writes) then
        local e = self:Get(who.id)
        if e and e.mine then return false, "other", e.mine.by end
        return false, "none"
    end
    if self:Settling() then return false, "settling" end
    if not putAll(writes) then return false, "invalid" end
    self:Invalidate()
    return true
end

--- kind "clear" | "voter", the pug or voter id -> my marker on it ("!clear:<pugId>:<myKey>").
local function putMarker(kind, x)
    local me = API.MyKey()
    if not isOfficer(me) then return false, "notofficer" end
    if type(me) ~= "string" or me == "" or me:find("[%c|:]") then return false, "invalid" end
    local id = "!" .. kind .. ":" .. x .. ":" .. me
    local d = { t = now() }
    if not validDoc(id, d) then return false, "invalid" end
    if not GF.Store:Put(DATA, id, d) then return false, "invalid" end
    P:Invalidate()
    return true
end

--- Officers: every vote on them so far stops counting.
function P:Clear(x)
    local id = P.IdOf(x)
    if not id or id:find("[%c|:]") then return false, "invalid" end
    return putMarker("clear", id)
end

--- Officers: every vote that voter's cast so far stops counting. voterFullId as in entry.votes[i].voter.
function P:ClearVoter(vid)
    if type(vid) ~= "string" or vid == "" or #vid > 64 or vid:find("[%c|:]") then return false, "invalid" end
    return putMarker("voter", vid)
end

--- Login: my votes on anyone who's since joined the guild come back off (once the settling's done,
-- so a stale bucket here never goes over the guild's newer one).
local retracted, retractWaiting = false, false
local function retractGuildies()
    if retracted or not rosterReady() or not GF.guildReady or GF.gdbKey == "_noguild" then return end
    if not myFullId() then return end
    if P:Settling() then
        if not retractWaiting then
            retractWaiting = true
            local function again()
                if P:Settling() then P.After(5, again) return end
                retractWaiting = false
                GF:Safe("pugs:retract", retractGuildies)
            end
            P.After(5, again)
        end
        return
    end
    retracted = true
    local writes = {}
    for id, d in pairs(myDocs()) do
        local nd
        for pid, e in pairs(d.v) do
            if type(e) == "table" and onRoster(e.p, e.g) then
                nd = nd or copyBucket(d)
                nd.v[pid] = nil
            end
        end
        if nd then writes[id] = nd end
    end
    if next(writes) then putAll(writes) end
end

-------------------------------------------------------------------------------
-- Asks: "Rate your pugs"
-------------------------------------------------------------------------------
local ASK_MAX = 10

--- The asks waiting on this character, old ones gone.
function P:Asks()
    local c = cdbP()
    if not c then return {} end
    local t, keep = now(), {}
    for _, a in ipairs(c.asks) do
        if type(a) == "table" and type(a.id) == "string" and type(a.t) == "number" and type(a.pugs) == "table"
            and #a.pugs > 0 and t - a.t < T.ASK_TTL then
            keep[#keep + 1] = a
        end
    end
    c.asks = keep
    return keep
end

local function findAsk(askId)
    for i, a in ipairs(P:Asks()) do
        if a.id == askId then return a, i end
    end
    return nil
end

local function takeAsk(askId)
    local a, i = findAsk(askId)
    if not a then return nil end
    tremove(cdbP().asks, i)
    P:Invalidate()
    return a
end

--- Answer(askId, { [id] = { v, tg } }[, keepIds]) -> ok, rated, refused ({ [id] = reason }). Anyone left
-- out was skipped, bar keepIds ({ ids } or { [id] = true }): the ones the card had no room for. They stay
-- waiting on the Pugs tab (the ask's kept with just them, still muted, as after Later).
function P:Answer(askId, votes, keepIds)
    if askId == "test" then return true, 0, {} end
    local a = findAsk(askId)
    if not a then return false, 0, {} end
    if a.test then return true, 0, {} end
    -- still settling: nothing's saved and the ask keeps waiting
    if self:Settling() then
        local refused = {}
        for id in pairs(type(votes) == "table" and votes or {}) do refused[id] = "settling" end
        return false, 0, refused
    end
    local inAsk = {}
    for _, id in ipairs(a.pugs) do inAsk[id] = true end
    local keep = {}
    for k, v in pairs(type(keepIds) == "table" and keepIds or {}) do
        local id = (type(k) == "number" and v) or (v and k) or nil
        if type(id) == "string" and inAsk[id] then keep[id] = true end
    end
    local rated, refused = 0, {}
    for id, vote in pairs(type(votes) == "table" and votes or {}) do
        if inAsk[id] and type(vote) == "table" then
            local ok, why = self:Rate(id, vote.v, vote.tg, "ask")
            if ok then rated = rated + 1 else refused[id] = why end
        end
    end
    -- a rating takes them out of the ask; whoever's kept and still in it waits on
    local cur = next(keep) and findAsk(askId)
    local left = {}
    for _, id in ipairs(cur and cur.pugs or {}) do
        if keep[id] then left[#left + 1] = id end
    end
    if #left > 0 then
        cur.pugs = left
        cur.later = cur.later or now()
        self:Invalidate()
    else
        takeAsk(askId)
    end
    return true, rated, refused
end

--- "Later": the card goes, the ask keeps waiting on the Pugs tab.
function P:Later(askId)
    if askId == "test" then return true end
    local a = findAsk(askId)
    if not a then return false end
    if a.test then return true end
    a.later = now()
    self:Invalidate()
    return true
end

--- "Skip": the ask goes, nobody's rated.
function P:Drop(askId)
    if askId == "test" then return true end
    local a = findAsk(askId)
    if not a then return false end
    if a.test then return true end
    return takeAsk(askId) ~= nil
end

--- "Not today": no asks for sec seconds (a day by default; 0 brings them back). -> seconds quiet
function P:Quiet(sec)
    local c = cdbP()
    if not c then return 0 end
    sec = tonumber(sec) or DAY
    c.quietUntil = sec > 0 and (now() + floor(sec)) or nil
    self:Invalidate()
    return sec > 0 and floor(sec) or 0
end

--- Seconds of quiet left, or nil.
function P:Quieted()
    local c = cdbP()
    local u = c and tonumber(c.quietUntil)
    if not u then return nil end
    local left = u - now()
    if left <= 0 then c.quietUntil = nil return nil end
    return left
end

local TEST_PEOPLE = {
    { "Randy", "McGee", "ROGUE", 60, "Human" },
    { "Kylie", "Pike", "PRIEST", 60, "Dwarf" },
    { "Bevan", "Doyle", "WARRIOR", 58, "NightElf" },
}

--- A made-up ask for the preview (/gf pugs test, the empty page's button). Nothing's kept or fired;
-- Answer, Later and Drop do nothing with it.
function P:TestAsk()
    local ask = { id = "test", t = now(), z = "Deadmines", secs = 48 * 60, pugs = {}, people = {}, test = true }
    for _, p in ipairs(TEST_PEOPLE) do
        local full = p[1] .. sep() .. p[2]
        local id = idOf(full)
        ask.pugs[#ask.pugs + 1] = id
        ask.people[id] = { n = full, c = p[3], l = p[4], r = p[5], secs = 48 * 60 }
    end
    return ask
end

-------------------------------------------------------------------------------
-- The session: one group, read every so often
-------------------------------------------------------------------------------
local lastRead          -- API.Time() of the last read
local restored = false
local buildAsk          -- below

local function resetSession()
    local s = P.session
    s.started, s.inInstance, s.z, s.inst, s.outSince, s.pvp = nil, false, nil, nil, nil, nil
    s.members = {}
    s.byGuid = {}
end

local function saveSession()
    local c = cdbP()
    local s = P.session
    if not c then return end
    if not s.started then c.live = nil return end
    local members = {}
    for id, m in pairs(s.members) do members[id] = { secs = m.secs, g = m.g, n = m.n } end
    c.live = { started = s.started, inInstance = s.inInstance, z = s.z, inst = s.inst, at = now(), members = members }
end

--- Anyone from the saved run still in my group (GUID when the client can check it, else full name)?
local function savedMemberHere(members)
    local CP = G("C_PartyInfo")
    if type(CP) == "table" and type(CP.IsGUIDInGroup) == "function" then
        for _, m in pairs(members) do
            if m.g then
                local ok, r = pcall(CP.IsGUIDInGroup, m.g)
                if ok and Readable(r) and r then return true end
            end
        end
    end
    local here = {}
    for _, gm in ipairs(API.GroupMembers()) do
        if type(gm.unit) == "string" and gm.unit ~= "player" then
            local f = fullNameOf(gm.unit)
            if f then here[idOf(f)] = true end
        end
    end
    for id in pairs(members) do
        if here[id] then return true end
    end
    return false
end

--- After a /reload mid-run, pick the run back up instead of starting the clock again. Back in the same
-- group (someone from the run's still in it) picks it up too, however long the crash took. A run left
-- behind by logging out in the group (the usual way out of a dungeon) gets its ask now instead.
local function restoreSession()
    local c = cdbP()
    local live = c and c.live
    if type(live) ~= "table" or type(live.members) ~= "table" or type(live.started) ~= "number" then
        restored = true
        if c then c.live = nil end
        return
    end
    local at = tonumber(live.at) or 0
    local grouped = API.InGroup()
    local members = {}
    for id, m in pairs(live.members) do
        if type(id) == "string" and type(m) == "table" and type(m.secs) == "number" then
            members[id] = { secs = m.secs, g = type(m.g) == "string" and m.g or nil, n = type(m.n) == "string" and m.n or nil }
        end
    end
    if grouped and (now() - at <= T.OUT_GRACE or savedMemberHere(members)) then
        restored = true
        local s, t = P.session, API.Time()
        s.started, s.inInstance, s.z, s.inst = live.started, live.inInstance and true or false, live.z, live.inst
        for id, m in pairs(members) do
            s.members[id] = { secs = m.secs, lastSeen = t, joined = t, present = false, g = m.g, n = m.n }
            if m.g then s.byGuid[m.g] = id end
        end
        return
    end
    -- the group can take a moment to turn up after logging in
    if not grouped and loginAt and API.Time() - loginAt < 10 then return end
    restored = true
    c.live = nil
    if now() - at >= T.ASK_TTL then return end
    local old = { started = live.started, inInstance = live.inInstance and true or false, z = live.z, members = members }
    local ok, ask = GF:Safe("pugs:ask", buildAsk, old)
    if ok and ask then
        P:Invalidate()
        GF:Fire("GF_PUG_ASK", ask)
    end
end

--- Builds the ask at the end of a run, or nil.
buildAsk = function(s)
    if s.pvp then diag.noAsk = "battleground" return nil end
    local count = 0
    for _ in pairs(s.members) do count = count + 1 end
    if count == 0 then diag.noAsk = "no pugs" return nil end
    if not s.inInstance and count > 4 then diag.noAsk = "open-world group of " .. count return nil end
    if settings().pugAsk == false then diag.noAsk = "asks are off" return nil end
    if P:Quieted() then diag.noAsk = "not today" return nil end
    local c = cdbP()
    if not c then return nil end
    local t = now()
    local waiting = {}
    for _, a in ipairs(P:Asks()) do
        for _, id in ipairs(a.pugs) do waiting[id] = true end
    end
    local ids = {}
    for id, m in pairs(s.members) do
        if (m.secs or 0) >= T.MIN_SECS and not waiting[id] and not muted(id, t)
            and not isGuildie(m.n, m.g) then
            ids[#ids + 1] = id
        end
    end
    if #ids == 0 then diag.noAsk = "nobody long enough (or asked lately)" return nil end
    tsort(ids, function(a, b)
        local sa, sb = s.members[a].secs, s.members[b].secs
        if sa ~= sb then return sa > sb end
        return a < b
    end)
    local n, aid = 1, "a" .. t
    while findAsk(aid) do n = n + 1; aid = "a" .. t .. "-" .. n end
    local ask = { id = aid, t = t, z = s.z, secs = max(0, t - (s.started or t)), pugs = ids, people = {} }
    local met = metTable()
    for _, id in ipairs(ids) do
        local m = type(met[id]) == "table" and met[id] or {}
        m.mute = t
        ask.people[id] = { n = m.n or s.members[id].n, c = m.c, l = m.l, r = m.r, secs = floor(s.members[id].secs) }
    end
    local asks = c.asks
    asks[#asks + 1] = ask
    while #asks > ASK_MAX do tremove(asks, 1) end
    diag.asks = diag.asks + 1
    diag.noAsk = "asked about " .. #ids
    return ask
end

--- EndSession(reason): the run's over. The last stretch counts, then one ask goes up for whoever
-- was there long enough. -> the ask or nil.
function P:EndSession(reason)
    local s = self.session
    if not s.started then return nil end
    if lastRead and reason ~= "outside" then
        local el = max(0, min(API.Time() - lastRead, T.SCAN + 5))
        for id, m in pairs(s.members) do
            if m.present then
                m.secs = m.secs + el
                addMetSecs(id, el)
            end
        end
    end
    lastRead = nil
    local ok, ask = GF:Safe("pugs:ask", buildAsk, s)
    if not ok then ask = nil end
    resetSession()
    saveSession()
    self:Invalidate()
    if ask then GF:Fire("GF_PUG_ASK", ask) end
    return ask
end

--- Scan(): one read of the group. Called on group changes, every SCAN seconds while grouped, and
-- when a fight ends.
function P:Scan()
    if GF.gateShut then return end
    if not restored then restoreSession() end
    local s = self.session
    if not API.InGroup() then
        if s.started then self:EndSession("left") end
        lastRead = nil
        return
    end
    local inst = API.InstanceInfo()
    if inst.type == "pvp" or inst.type == "arena" then
        if s.started then s.pvp = true end
        lastRead = nil
        return
    end
    if not rosterReady() then
        diag.notReady = diag.notReady + 1
        lastRead = nil
        return
    end
    local t = API.Time()
    if not s.started then
        resetSession()
        s.started = now()
    end
    -- where the run is: the first instance it went into, else the zone it started in
    if inst.type == "party" or inst.type == "raid" then
        if not s.inInstance then
            s.inInstance, s.inst = true, inst.name
            s.z = fit(inst.name, 32) or s.z
        end
        if inst.name == s.inst then s.outSince = nil else s.outSince = s.outSince or t end
    elseif s.inInstance then
        s.outSince = s.outSince or t
    else
        s.z = s.z or fit(API.ZoneName(), 32)
    end
    if s.outSince and t - s.outSince >= T.INST_GRACE then
        self:EndSession("outside")
        return
    end

    diag.scans = diag.scans + 1
    local list = API.GroupMembers()
    local present, unreadable, ringins = {}, 0, 0
    for _, m in ipairs(list) do
        local unit = m.unit
        if type(unit) == "string" and unit ~= "player" then
            local info = readUnit(unit)
            if not isMe(info) then
                if not info.full and not info.guid then
                    unreadable = unreadable + 1
                    if info.why == "secret" then diag.skippedSecret = diag.skippedSecret + 1 end
                elseif not isGuildie(info.full, info.guid, unit) then
                    local id = (info.guid and s.byGuid[info.guid]) or info.id
                    if id then
                        present[id] = info
                        ringins = ringins + 1
                    else
                        diag.skippedNoSurname = diag.skippedNoSurname + 1
                    end
                end
            end
        end
    end
    -- the group list leaves out anyone whose name came through hidden: they count as skipped too
    local short = API.NumGroupMembers() - #list
    if short > 0 then diag.skippedSecret = diag.skippedSecret + short end
    local complete = not API.InCombat() and not API.ChatLockdown() and short == 0 and unreadable == 0
    local elapsed = lastRead and max(0, min(t - lastRead, T.SCAN + 5)) or 0
    lastRead = t
    for id, info in pairs(present) do
        local m = s.members[id]
        if m then
            m.secs = m.secs + elapsed
            addMetSecs(id, elapsed)
            m.present, m.lastSeen, m.left = true, t, nil
            m.n = info.full or m.n
            if info.guid then m.g = info.guid; s.byGuid[info.guid] = id end
            if complete then touchMet(id, info, s.z) end
        elseif complete and info.full then
            s.members[id] = { secs = 0, lastSeen = t, joined = t, present = true, g = info.guid, n = info.full }
            if info.guid then s.byGuid[info.guid] = id end
            touchMet(id, info, s.z, true)
        end
    end
    if complete then
        diag.complete = diag.complete + 1
        for id, m in pairs(s.members) do
            if not present[id] then
                m.present = false
                m.left = m.left or t
                -- gone from full reads this long: their time's closed (they stay for the ask)
                if t - m.left >= T.OUT_GRACE then m.closed = true end
            end
        end
    else
        diag.incomplete = diag.incomplete + 1
    end
    diag.lastRead = ("%d of %d read, %d pugs, %s"):format(#list, API.NumGroupMembers(), ringins, complete and "complete" or "incomplete")
    saveSession()
    if ringins > 0 then self:Invalidate() end
end

-------------------------------------------------------------------------------
-- Sightings: tooltips, the target and the mouse keep "seen" fresh
-------------------------------------------------------------------------------
local sightAt = {}

local function stampSeen(info)
    local id, t = info.id, now()
    local m = metTable()[id]
    local e = P:Get(id)
    if type(m) == "table" then
        m.seen = t
        m.l, m.gu, m.c, m.g = info.level or m.l, info.guild or m.gu, info.class or m.c, info.guid or m.g
    elseif e then
        local p = dbP()
        if p then p.seen[id] = { t = t, l = info.level, gu = info.guild, c = info.class } end
    else
        return
    end
    -- move it on the cached entry rather than rebuilding the lot
    if e then
        e.seen = t
        e.level, e.guild, e.class = info.level or e.level, info.guild or e.guild, info.class or e.class
    end
    local at = API.Time()
    if not sightAt[id] or at - sightAt[id] > 60 then
        sightAt[id] = at
        P.Soon("pugs-changed", 0.3, function() GF:Fire("GF_PUGS_CHANGED") end)
    end
end

--- A same-side stranger we can name in full -> info (seen stamped), else nil.
local function sighting(unit)
    if GF.gateShut or not API.UnitExists(unit) then return nil end
    local isPlayer = call("UnitIsPlayer", unit)
    if not Readable(isPlayer) or not isPlayer then return nil end
    local fac, mine = API.UnitFaction(unit), API.UnitFaction("player")
    if not fac or fac ~= mine then return nil end
    local info = readUnit(unit)
    if not info.full or isMe(info) or isGuildie(info.full, info.guid, unit) then return nil end
    stampSeen(info)
    return info
end
P.Sighting = sighting

local STAR_FILL = "Interface\\AddOns\\Greenfields\\Media\\icon_star_fill"

local function onUnitTooltip(tooltip)
    if settings().tooltipPugs == false then return end
    if type(tooltip) ~= "table" or type(tooltip.GetUnit) ~= "function" or type(tooltip.AddLine) ~= "function" then return end
    local ok, _, unit = pcall(tooltip.GetUnit, tooltip)
    unit = ok and CleanString(unit) or nil
    if not unit then return end
    local info = sighting(unit)
    if not info then return end
    local e = P:Get(info.id)
    if not e or (e.n or 0) < 1 then return end
    local c = e.tier.color
    tooltip:AddLine(("|T%s:12|t %s %s (%s)"):format(STAR_FILL, P:StarsText(e.half), e.tier.text, P:CountsText(e)), c[1], c[2], c[3])
    if type(tooltip.Show) == "function" then tooltip:Show() end
end
P.OnUnitTooltip = onUnitTooltip

-------------------------------------------------------------------------------
-- The right-click menu on party and raid frames (setting pugMenu, off until it's tried in game)
-------------------------------------------------------------------------------
local MENU_TAGS = { "MENU_UNIT_PARTY", "MENU_UNIT_RAID_PLAYER", "MENU_UNIT_RAID" }
local menuHooked = false

local function roleMaskFor(id)
    local who = resolve(id)
    local class = who and who.met and who.met.c
    if not (class and GF.Raids and GF.Raids.DefaultRole) then return nil end
    local ok, r = pcall(GF.Raids.DefaultRole, class)
    local t = ok and TAG_BY_KEY[r]
    return t and 2 ^ (t.bit - 1) or nil
end

local function menuRate(id, v)
    local prev = myVoteOn(id)
    local mask = (prev and prev.v == v and type(prev.tg) == "number" and prev.tg > 0) and prev.tg or roleMaskFor(id)
    local ok, why = P:Rate(id, v, mask, "menu")
    if not ok then GF:Fire("GF_PUG_REFUSED", id, why, "menu") end
end

local function button(root, text, fn, enabled)
    local ok, el = pcall(root.CreateButton, root, text, fn)
    if ok and el and enabled == false and type(el) == "table" and type(el.SetEnabled) == "function" then
        pcall(el.SetEnabled, el, false)
    end
    return ok and el or nil
end

-- Only contextData.unit is read: the name fields can be secret, and rootDescription isn't kept.
local function menuFill(root, ctx)
    if not settings().pugMenu then return end
    if type(root) ~= "table" or type(ctx) ~= "table" or type(root.CreateButton) ~= "function" then return end
    local unit = CleanString(ctx.unit)
    if not unit or not (unit:find("^party%d$") or unit:find("^raid%d+$")) then return end
    if not API.InGroup() or not API.UnitExists(unit) then return end
    local info = readUnit(unit)
    if not info.full or isMe(info) or isGuildie(info.full, info.guid, unit) then return end
    local id = info.id
    local ok, why = P:CanRate(id)
    if not ok and why ~= "notmet" and why ~= "plebcap" then return end
    if type(root.CreateDivider) == "function" then pcall(root.CreateDivider, root) end
    if type(root.CreateTitle) == "function" then pcall(root.CreateTitle, root, "Greenfields") end
    if ok or why == "plebcap" then
        button(root, "Kudos", function() GF:Safe("pugs:menu", menuRate, id, 1) end)
        button(root, "Pleb", function() GF:Safe("pugs:menu", menuRate, id, -1) end)
    else
        local wait = ("(after %d minutes together)"):format(ceil(T.MIN_SECS / 60))
        button(root, "Kudos " .. wait, function() end, false)
        button(root, "Pleb " .. wait, function() end, false)
    end
    button(root, "Pugs page", function()
        if GF.UI and GF.UI.OpenMain then GF:Safe("pugs:menu", GF.UI.OpenMain, GF.UI, "roster", "pugs") end
    end)
end
P.MenuFill = menuFill

local function hookMenus()
    if menuHooked then return end
    local M = G("Menu")
    if type(M) ~= "table" or type(M.ModifyMenu) ~= "function" then
        diag.menu = "no Menu.ModifyMenu on this client"
        return
    end
    local n = 0
    for _, tag in ipairs(MENU_TAGS) do
        local ok = pcall(M.ModifyMenu, tag, function(_, root, ctx) GF:Safe("pugs:menu", menuFill, root, ctx) end)
        if ok then n = n + 1 end
    end
    menuHooked = n > 0
    diag.menu = ("%d of %d menus"):format(n, #MENU_TAGS)
end

-------------------------------------------------------------------------------
-- Pug finder
-------------------------------------------------------------------------------
-- live = { [id] = { s, t, text, b } } (b: the batch it went in; s "unsure": no echo came back, taken
-- back); batches still waiting on their echo look (RING_ECHO); undone = { [id] = { t, full } }: whispers
-- taken back (blocked, or unsure) that a late echo or answer re-stamps
local ring = { live = {}, blocked = false, lastAt = nil, seq = 0, batches = {}, last = nil, undone = {}, shareQ = {} }
P.ring = ring
local invitedAt = {}
local RING_WINDOW = 6 * 3600
local INVITE_WAIT = 120

local function ringLog()
    local p = dbP()
    if not p then return {} end
    local cut, keep = now() - RING_WINDOW, {}
    for _, t in ipairs(p.log) do
        if type(t) == "number" and t > cut then keep[#keep + 1] = t end
    end
    p.log = keep
    return keep
end

local function setStatus(id, status, text, b)
    local old = ring.live[id]
    ring.live[id] = { s = status, t = now(), text = text, b = b or (old and old.b) or nil }
    GF:Fire("GF_PUG_RING", id, status, text)
end

local function within(t, gap) return type(t) == "number" and now() - t < gap end

-- shared "whispered" stamps: only for whispers that got there (an echo or an answer), a few at once
local function flushShare()
    local q = ring.shareQ
    if #q == 0 then return end
    ring.shareQ = {}
    if GF.Comm and GF.Comm.Guild then GF.Comm:Guild("PR", { i = q, k = "r" }, "NORMAL") end
end

local function shareRung(id)
    for _, x in ipairs(ring.shareQ) do
        if x == id then return end
    end
    ring.shareQ[#ring.shareQ + 1] = id
    P.Soon("pugs-share", 0.5, flushShare)
end

local function markShare(batch, id)
    if batch.shared[id] then return end
    batch.shared[id] = true
    shareRung(id)
end

--- An echo or answer for a whisper still waiting on its batch's echo look: the guild can hear it now.
local function confirm(id)
    local st = ring.live[id]
    local batch = st and st.b and ring.batches[st.b]
    if batch and not batch.done then markShare(batch, id) end
end

--- A late answer for a whisper that was taken back: it got there after all.
local function restamp(id)
    if not ring.undone[id] then return end
    ring.undone[id] = nil
    local p = dbP()
    if not p then return end
    local t = now()
    p.rang[id] = { t = t, by = API.MyKey() }
    local log = ringLog()
    log[#log + 1] = t
    p.log = log
    shareRung(id)
    P:Invalidate()
end

--- Takes back the whispers in a batch still at "sent": no whispered stamp, no place in the cap, never shared.
-- cause "blocked" (the game knocked them back: GF_PUG_RING(id, "undone"), tickable again) or "quiet"
-- (no echo by RING_ECHO: they might've gone, so each one's "unsure", GF_PUG_RING(id, "unsure")). Then
-- GF_PUG_RING(nil, "undone", ids, cause).
local function rollback(batch, ids, cause)
    local p = dbP()
    local me = API.MyKey()
    local undone = {}
    for _, id in ipairs(ids) do
        local st = ring.live[id]
        if st and st.b == batch.n and st.s == "sent" then
            if p then
                local rg = p.rang[id]
                if type(rg) == "table" and rg.by == me and rg.t == batch.t then p.rang[id] = nil end
                for i = #p.log, 1, -1 do
                    if p.log[i] == batch.t then tremove(p.log, i) break end
                end
            end
            ring.undone[id] = { t = now(), full = batch.names[id] }
            undone[#undone + 1] = id
            if cause == "quiet" then
                ring.live[id] = { s = "unsure", t = now() }
                diag.unsure = diag.unsure + 1
                GF:Fire("GF_PUG_RING", id, "unsure")
            else
                ring.live[id] = nil
                diag.undone = diag.undone + 1
                GF:Fire("GF_PUG_RING", id, "undone")
            end
        end
    end
    if #undone > 0 then
        GF:Fire("GF_PUG_RING", nil, "undone", undone, cause)
        P:Invalidate()
    end
    return undone
end

--- 3 s after a Send: anything not back yet means this client's slow to say, so one at a time from here.
local function settle(batch)
    if batch.done then return end
    local back = 0
    for _, id in ipairs(batch.ids) do
        local st = ring.live[id]
        if st and st.b == batch.n and st.s ~= "sent" then
            back = back + 1
            if st.s ~= "bounced" then markShare(batch, id) end
        end
    end
    if back < #batch.ids and T.RING_BATCH > 1 then
        T.RING_BATCH = 1
        diag.batchWhy = ("only %d of %d whispers answered"):format(back, #batch.ids)
        GF:Fire("GF_PUG_RING", nil, "batch")
    end
    flushShare()
end

--- RING_ECHO after a Send: whatever's still at "sent" never echoed back. It might've gone, it might
-- not: taken back here (never shared), "unsure", and left for the officer to tick again if they like.
local function echoLook(batch)
    if batch.done then return end
    batch.done = true
    ring.batches[batch.n] = nil
    local waiting = {}
    for _, id in ipairs(batch.ids) do
        local st = ring.live[id]
        if st and st.b == batch.n then
            if st.s == "sent" then
                waiting[#waiting + 1] = id
            elseif st.s ~= "bounced" then
                markShare(batch, id)
            end
        end
    end
    if #waiting > 0 then rollback(batch, waiting, "quiet") end
    flushShare()
end

--- RingCandidates({ min = 3 | 3.5 | 4.5, lvl60 = true, role, search, class, includeRung }) -> entries,
-- seen lately first. Anyone tagged Ninja looter has .ninja / .warn: list them, leave them unticked.
-- Never anyone marked Don't whisper or who said no this week.
function P:RingCandidates(opts)
    opts = type(opts) == "table" and opts or {}
    local least = tonumber(opts.min) or 3
    local lvl60 = opts.lvl60 ~= false
    local out = {}
    for _, e in ipairs(self:Book().list) do
        local ok = e.n >= 1 and e.kudos > e.pleb and e.half and e.half >= least
            and (not lvl60 or e.level == 60) and not e.noRing and not e.saidNo
            and self:Passes(e, { role = opts.role, search = opts.search, class = opts.class })
        if ok and not opts.includeRung then
            ok = not (e.rang and within(e.rang.t, T.RING_GAP)) and not within(e.bounced, T.BOUNCE_GAP)
        end
        if ok and self:InMyGroup(e.id) then ok = false end
        if ok then out[#out + 1] = e end
    end
    tsort(out, COMPARE.seen)
    return out
end

local ROLE_WORDS = { tank = "tank", healer = "healer", melee = "melee dps", ranged = "ranged dps" }
local DAYS = { "Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat" }

--- "Wed 7:30pm server time" (the realm's clock when the client gives it, else this PC's).
local function whenText(ts)
    local offset, server = 0, false
    local gh, gm = call("GetGameTime")
    gh, gm = CleanNumber(gh), CleanNumber(gm)
    local lt = date("*t")
    if gh and gm and type(lt) == "table" then
        local d = (gh * 60 + gm) - (lt.hour * 60 + lt.min)
        if d > 720 then d = d - 1440 elseif d < -720 then d = d + 1440 end
        offset = floor(d / 15 + 0.5) * 15 * 60
        server = true
    end
    local t = date("*t", ts + offset)
    if type(t) ~= "table" then return "" end
    local h = t.hour % 12
    if h == 0 then h = 12 end
    local ampm = t.hour < 12 and "am" or "pm"
    local clock = t.min == 0 and (h .. ampm) or ("%d:%02d%s"):format(h, t.min, ampm)
    return ("%s %s%s"):format(DAYS[t.wday] or "", clock, server and " server time" or "")
end

--- The next listed raid: { what, time, size, now } (now: it's already started; it stays listed a while).
local function nextRaid()
    local R = GF.Raids
    if not (R and type(R.Upcoming) == "function") then return nil end
    local ok, list = pcall(R.Upcoming, R, 1)
    local e = ok and type(list) == "table" and list[1]
    if type(e) ~= "table" or type(e.time) ~= "number" then return nil end
    local what = (type(e.instance) == "string" and e.instance ~= "" and e.instance ~= "Other") and e.instance
        or (type(e.title) == "string" and e.title ~= "" and e.title) or nil
    if not what then return nil end
    return { what = what, time = e.time, size = tonumber(e.size), now = e.time <= now() }
end

--- The message, one line: "{first}" becomes each one's first name. opts = { role }.
function P:RingMessage(opts)
    opts = type(opts) == "table" and opts or {}
    local ev = nextRaid()
    if not ev then
        return "Hi {first}, Greenfields are filling a group. Interested? Reply yes and I'll send an invite."
    end
    local role = ROLE_WORDS[opts.role or ""]
    local when = ev.now and ", on now" or (" " .. whenText(ev.time))
    local msg = ("Hi {first}, Greenfields need %s for %s%s. Interested? Reply yes and I'll send an invite.")
        :format(role and ("a " .. role) or "a hand", ev.what, when)
    return (msg:gsub("%s+%.", "."))
end

local function cleanMessage(text)
    if type(text) ~= "string" or not Readable(text) then return nil end
    text = text:gsub("|", ""):gsub("[%c]+", " ")
    text = U.Trim(text)
    if text == "" then return nil end
    if #text > 200 then
        -- never half a letter: back off to the start of the last whole one
        local cut = 200
        while cut > 1 and text:byte(cut + 1) and text:byte(cut + 1) >= 128 and text:byte(cut + 1) < 192 do cut = cut - 1 end
        text = text:sub(1, cut)
    end
    return text
end

--- CanRing() -> ok, reason: what Ring would say before sending anything.
function P:CanRing()
    local R = GF.Roster
    if not (R and R.CanManage and R:CanManage()) then return false, "notmanager" end
    if GF.gateShut then return false, "gate" end
    if API.ChatLockdown() then return false, "lockdown" end
    if API.InCombat() then return false, "combat" end
    if #ringLog() >= T.RING_CAP then return false, "cap" end
    return true
end

--- Why an id can't be whispered right now (it changed since the panel opened), or nil.
local function skipWhy(id)
    -- "unsure" (no echo came back) isn't whispered: the officer's ticked them again on purpose
    local s = P:RingStatus(id)
    if s ~= nil and s ~= "unsure" then return "rung" end
    local p = stamps()
    if p.noRing[id] then return "noring" end
    if saidNoAt(p, id) then return "saidno" end
    if within(tonumber(p.bounced[id]), T.BOUNCE_GAP) then return "bounced" end
    if P:InMyGroup(id) then return "here" end
    return nil
end

--- Ring(ids, text) -> sent, reason, leftIds, skippedIds. From a click only (the Pug finder's Send):
-- every whisper goes out right here, never from a timer. Anyone whispered by now, marked Don't whisper,
-- who said no this week, offline lately or in my group is skipped (neither sent nor left).
function P:Ring(ids, text)
    local left, skipped = {}, {}
    if type(ids) ~= "table" or #ids == 0 then return 0, "none", left, skipped end
    for i, id in ipairs(ids) do left[i] = id end
    local ok, why = self:CanRing()
    if not ok then return 0, why, left, skipped end
    -- the game stopped the last lot after it went: say so once, then carry on one at a time
    if ring.blocked then
        ring.blocked = false
        return 0, "blocked", left, skipped
    end
    local template = cleanMessage(text) or self:RingMessage()
    local log = ringLog()
    local room = min(max(1, floor(tonumber(T.RING_BATCH) or 1)), T.RING_CAP - #log)
    local p = stamps()
    local me, t = API.MyKey(), now()
    local batch = { n = ring.seq + 1, ids = {}, names = {}, shared = {}, t = t }
    local sent, stopped, valid = 0, nil, 0
    left = {}
    ring.lastAt = API.Time()
    for _, id in ipairs(ids) do
        local who = resolve(id)
        if not (who and who.full) then
            -- nobody to send to: dropped
        elseif skipWhy(who.id) then
            skipped[#skipped + 1] = id
        elseif stopped or sent >= room then
            left[#left + 1] = id
        elseif ring.blocked then
            ring.blocked = false
            stopped = "blocked"
            left[#left + 1] = id
        else
            valid = valid + 1
            local first = firstOf(who.full) or who.full
            local msg = template:gsub("{first}", function() return first end)
            local okSend, err = API.SendChat(msg, "WHISPER", who.full)
            if okSend then
                -- stamped here; only shared once an echo or answer says it went (taken back by echoLook if not)
                sent = sent + 1
                batch.ids[#batch.ids + 1] = who.id
                batch.names[who.id] = who.full
                log[#log + 1] = t
                p.rang[who.id] = { t = t, by = me }
                ring.undone[who.id] = nil
                setStatus(who.id, "sent", nil, batch.n)
            else
                if err == "lockdown" or err == "gate" then stopped = err end
                left[#left + 1] = id
            end
        end
    end
    local dp = dbP()
    if dp then dp.log = log end
    if sent > 0 then
        ring.seq = batch.n
        ring.batches[batch.n] = batch
        ring.last = batch
        diag.sent = diag.sent + sent
        P.After(3, function() GF:Safe("pugs:ring", settle, batch) end)
        P.After(max(3, tonumber(T.RING_ECHO) or 8), function() GF:Safe("pugs:ring", echoLook, batch) end)
        self:Invalidate()
        GF:Fire("GF_PUG_RING", nil, "sent", batch.ids)
    end
    local reason = stopped
    if not reason and #left > 0 and #log >= T.RING_CAP then reason = "cap" end
    if not reason and sent == 0 and valid == 0 and #left == 0 then reason = "none" end
    return sent, reason, left, skipped
end

--- RingStatus(id) -> "sent" | "got" | "bounced" | "replied" | "keen" | "unsure" | nil, detail { t, by, text }.
-- "unsure": I whispered them, no echo came back, so it's taken back (not whispered: they can be ticked again).
function P:RingStatus(x)
    local id = P.IdOf(x)
    if not id then return nil end
    local live = ring.live[id]
    -- this session's word lasts as long as the stamps would
    if live and not within(live.t, live.s == "bounced" and T.BOUNCE_GAP or T.RING_GAP) then live = nil end
    -- unsure is the last word: anything firmer (someone else's ring, a reply) goes first
    local unsure
    if live and live.s == "unsure" then unsure, live = live, nil end
    local p = stamps()
    local r = p.replied[id]
    if live and live.s ~= "sent" and live.s ~= "got" then
        return live.s, { t = live.t, text = live.text }
    end
    if type(r) == "table" and within(r.t, T.RING_GAP) then
        return r.yes and "keen" or "replied", { t = r.t, text = r.text }
    end
    if live then return live.s, { t = live.t } end
    if within(p.bounced[id], T.BOUNCE_GAP) then return "bounced", { t = p.bounced[id] } end
    local rg = p.rang[id]
    if type(rg) == "table" and within(rg.t, T.RING_GAP) then return "sent", { t = rg.t, by = rg.by } end
    if unsure then return "unsure", { t = unsure.t } end
    return nil
end

--- "Mark as yes": for inside an instance, where replies come through hidden.
function P:MarkKeen(x)
    local who = resolve(x)
    local p = dbP()
    if not (who and p) then return false end
    p.replied[who.id] = { t = now(), yes = true }
    restamp(who.id)
    setStatus(who.id, "keen")
    confirm(who.id)
    self:Invalidate()
    return true
end

local function noRing(id, share)
    local p = dbP()
    if not p then return end
    p.noRing[id] = now()
    if share and GF.Comm and GF.Comm.Guild then GF.Comm:Guild("PR", { i = { id }, k = "n" }, "NORMAL") end
    P:Invalidate()
end

--- A plain "nah": off the Pug finder for SAID_NO_DAYS, guild-wide.
local function saidNo(id, share)
    local p = dbP()
    if not p then return end
    p.saidNo[id] = now()
    if share and GF.Comm and GF.Comm.Guild then GF.Comm:Guild("PR", { i = { id }, k = "s" }, "NORMAL") end
    P:Invalidate()
end

--- Officers: don't whisper them again (the guild's told).
function P:NoRing(x)
    local id = P.IdOf(x)
    if not id then return false, "invalid" end
    if not isOfficer(API.MyKey()) then return false, "notofficer" end
    noRing(id, true)
    return true
end

--- Officers: RingAgain(nameOrId) -> ok, reason ("invalid" | "notofficer"). Back on the Pug finder now:
-- undoes Don't whisper, a "nah", their reply and anyone's whispered stamp (the guild's told), and this
-- session's word on them.
function P:RingAgain(x)
    local id = P.IdOf(x)
    if not id or #id < 3 or #id > 48 or id:find("[%c|:]") then return false, "invalid" end
    if not isOfficer(API.MyKey()) then return false, "notofficer" end
    local p = dbP()
    if not p then return false, "invalid" end
    p.noRing[id], p.saidNo[id], p.replied[id], p.rang[id] = nil, nil, nil, nil
    ring.live[id], ring.undone[id] = nil, nil
    if GF.Comm and GF.Comm.Guild then GF.Comm:Guild("PR", { i = { id }, k = "c" }, "NORMAL") end
    self:Invalidate()
    return true
end

-- whispers back, word lists matched whole (" piss off " in " yeah nah piss off "). In this order:
-- a hard no (Don't whisper) beats everything; a bare "stop" is one too unless they also say a go-word
-- ("dont stop me now im keen"); "yeah nah" is a no; a firm not-now (cant tonight, next week) is a no even
-- with "keen" in it; then a go-word (keen, inv, omw, +, 1) is a yes; a soft not-now (busy, maybe later)
-- is a no; a maybe (not sure, dunno) is just a reply; a reply that opens with nah, no or never is a no
-- (unless it opens "no worries" and the like); then any yes, then any no. A plain no is a week off.
local HARD_NO = { " stop whispering ", " stop messaging ", " stop spamming ", " not interested ", " leave me alone ",
    " dont whisper ", " go away ", " piss off ", " fuck off ", " f off ", " get stuffed ", " rack off " }
local STOP = { " stop " }
local YEAH_NAH = { " yeah nah ", " yeah na ", " ye nah ", " yea nah ", " yeh nah ", " yep nah " }
local FIRM_NOT_NOW = { " next time ", " next week ", " another time ", " not tonight ", " not today ", " cant tonight ",
    " cant make ", " cant do ", " rain check ", " raincheck ", " not this time ", " some other time ", " no thanks ",
    " no thank you ", " nah thanks " }
local GO_YES = { " keen ", " inv ", " invite ", " omw ", " on my way ", " + ", " 1 ", " nah yeah ", " send it ", " sign me up ",
    " im in ", " count me in " }
local SOFT_NOT_NOW = { " busy ", " maybe later " }
local MAYBE = { " not sure ", " maybe ", " might ", " depends ", " possibly ", " idk ", " dunno ", " no idea " }
local NO_OPENERS = { nah = true, nope = true, nup = true, no = true, naw = true, nar = true }
local YES_WORDS = { yes = true, yeah = true, yep = true, yup = true, yea = true, yeh = true, ye = true, y = true, sure = true,
    ok = true, okay = true, np = true, sweet = true, ya = true, defs = true, definitely = true, inbound = true }
local YES_PHRASES = { " no worries ", " no wukkas ", " no wuckas ", " no dramas ", " no drama ", " no probs ", " no prob ",
    " no problem ", " no problems ", " no rush ", " no stress ", " sounds good ", " lets go ", " for sure " }

local function hasPhrase(s, list)
    for _, ph in ipairs(list) do
        if s:find(ph, 1, true) then return true end
    end
    return false
end

local function opensWith(s, list)
    for _, ph in ipairs(list) do
        if s:sub(1, #ph) == ph then return true end
    end
    return false
end

--- text -> "stop" | "no" | "yes" | nil
local function replyKind(text)
    local s = text:lower():gsub("'", ""):gsub("\226\128\153", ""):gsub("%+", " + ")
    s = (" " .. s:gsub("[^%w%+]+", " ") .. " "):gsub("%s+", " ")
    if hasPhrase(s, HARD_NO) then return "stop" end
    local go = hasPhrase(s, GO_YES)
    if hasPhrase(s, STOP) and not go then return "stop" end
    if hasPhrase(s, YEAH_NAH) then return "no" end
    if hasPhrase(s, FIRM_NOT_NOW) then return "no" end
    if go then return "yes" end
    if hasPhrase(s, SOFT_NOT_NOW) then return "no" end
    if hasPhrase(s, MAYBE) then return nil end
    local first = s:match("^ (%S+)")
    if first and (NO_OPENERS[first] or first == "never") and not opensWith(s, YES_PHRASES) then return "no" end
    if hasPhrase(s, YES_PHRASES) then return "yes" end
    local sawNo = false
    for w in s:gmatch("%S+") do
        if YES_WORDS[w] then return "yes" end
        if NO_OPENERS[w] then sawNo = true end
    end
    return sawNo and "no" or nil
end
--- ReplyKind(text) -> "stop" (Don't whisper) | "no" (a week off) | "yes" | nil
P.ReplyKind = function(text)
    if type(text) ~= "string" or not Readable(text) then return nil end
    return replyKind(text)
end
--- Classify(text) -> yes, no (a "stop" is a no)
P.Classify = function(text)
    local k = P.ReplyKind(text)
    return k == "yes", k == "no" or k == "stop"
end

local function guidOf(id)
    local m = metTable()[id]
    if type(m) == "table" and type(m.g) == "string" then return m.g end
    local e = P:Book().byId[id]
    return e and e.guid or nil
end

--- The pugs this character's whispered lately: { [id] = full name } (taken-back ones too, so a
-- late answer still lands).
local function rungByMe()
    local out, me, p = {}, API.MyKey(), stamps()
    for id, r in pairs(p.rang) do
        if type(r) == "table" and r.by == me and within(r.t, T.RING_GAP) then out[id] = true end
    end
    for id in pairs(ring.live) do out[id] = true end
    for id, u in pairs(ring.undone) do
        if within(u.t, T.RING_GAP) then out[id] = u.full or true else ring.undone[id] = nil end
    end
    for id, v in pairs(out) do
        local who = resolve(id)
        out[id] = (who and who.full) or (type(v) == "string" and v) or id
    end
    return out
end

--- A chat name (and GUID) -> the id of someone I rang, or nil. GUID first, then the exact full name,
-- then a first name only when there's no GUID, it isn't a guildie's, and only one of them answers to it.
local function matchRung(raw, guid, onlyLive)
    local rung = rungByMe()
    if onlyLive then
        for id in pairs(rung) do
            if not ring.live[id] and not ring.undone[id] then rung[id] = nil end
        end
    end
    if guid then
        for id in pairs(rung) do
            if guidOf(id) == guid then return id end
        end
    end
    local name = stripRealm(raw)
    local id = idOf(name)
    if rung[id] then return id end
    if guid or name:find(sep(), 1, true) then return nil end
    local R = GF.Roster
    if R and (R:IsMember(name) or (R.Clash and R:Clash(name))) then return nil end
    local low, found = name:lower(), nil
    for rid, full in pairs(rung) do
        local f = firstOf(full)
        if f and f:lower() == low then
            if found then return nil end
            found = rid
        end
    end
    return found
end
P.MatchRung = matchRung

local function shapeOf(s)
    if type(s) ~= "string" or not Readable(s) then return "secret" end
    if s:find(sep(), 1, true) then return "First Surname" end
    if s:find("-", 1, true) then return "First-Realm" end
    return "First"
end

local function onWhisper(_, text, sender, _, _, _, _, _, _, _, _, _, guid)
    diag.sender = shapeOf(sender)
    if type(sender) ~= "string" or not Readable(sender) or type(text) ~= "string" or not Readable(text) then
        diag.replySecret = diag.replySecret + 1
        return
    end
    guid = CleanString(guid)
    if guid and not guid:find("^Player%-") then guid = nil end
    local id = matchRung(sender, guid)
    if not id then return end
    local p = dbP()
    if not p then return end
    local short = U.Trim((U.StripCodes(text):gsub("|", ""):gsub("[%c]+", " ")))
    if #short > 80 then short = short:sub(1, 80) end
    local kind = replyKind(short)
    local yes = kind == "yes"
    p.replied[id] = { t = now(), text = short, yes = yes or nil }
    diag.replies = diag.replies + 1
    -- an answer to a whisper that was taken back: it got there after all
    restamp(id)
    if kind == "stop" then noRing(id, true) elseif kind == "no" then saidNo(id, true) end
    setStatus(id, yes and "keen" or "replied", short)
    confirm(id)
    P:Invalidate()
    local who = resolve(id)
    GF:Fire("GF_PUG_REPLIED", P:Get(id) or { id = id, name = who and who.full, first = who and firstOf(who.full) }, yes and true or false)
end

-- the echo of my own whisper: arg 12 is their GUID, same as a whisper in
local function onInform(_, _, target, _, _, _, _, _, _, _, _, _, guid)
    target = CleanString(target)
    if not target then return end
    guid = CleanString(guid)
    if guid and not guid:find("^Player%-") then guid = nil end
    local id = matchRung(target, guid, true)
    -- a GUID nobody I rang is known by: the name's still good for one whose GUID I don't know
    if not id and guid then
        local alt = matchRung(target, nil, true)
        if alt and not guidOf(alt) then id = alt end
    end
    if not id then return end
    if ring.undone[id] then
        diag.informs = diag.informs + 1
        restamp(id)
        setStatus(id, "got")
        return
    end
    local st = ring.live[id]
    if st and st.s == "sent" then
        diag.informs = diag.informs + 1
        setStatus(id, "got")
        confirm(id)
    end
end

local function onSystem(_, text)
    text = CleanString(text)
    if not text then return end
    local pat = GF.Comm and GF.Comm.BouncePattern and GF.Comm:BouncePattern()
    local who = pat and text:match(pat)
    if not who then return end
    local id = matchRung(who, nil, true)
    if not id then return end
    local p = dbP()
    if not p then return end
    diag.bounces = diag.bounces + 1
    ring.undone[id] = nil
    p.bounced[id] = now()
    p.rang[id] = nil
    setStatus(id, "bounced")
    P:Invalidate()
end

-- a block within 2 s of a ring is ours: stop, take back what's still waiting in that batch, and one
-- at a time for the rest of the session
local function onBlocked(event, addon, fn)
    addon, fn = CleanString(addon), CleanString(fn)
    if addon ~= GF.ADDON or type(fn) ~= "string" or not fn:find("SendChatMessage", 1, true) then return end
    if not ring.lastAt or API.Time() - ring.lastAt > 2 then return end
    ring.blocked = true
    T.RING_BATCH = 1
    diag.block = ("%s (%s), %s"):format(fn, event == "ADDON_ACTION_FORBIDDEN" and "forbidden" or "blocked", U.DateTime(now()))
    local b = ring.last
    if b and not b.done then
        b.blocked = true
        local waiting = {}
        for _, id in ipairs(b.ids) do
            local st = ring.live[id]
            if st and st.b == b.n and st.s == "sent" then waiting[#waiting + 1] = id end
        end
        rollback(b, waiting, "blocked")
    end
    GF:Fire("GF_PUG_RING", nil, "blocked")
end

-- shared stamps: whispered (don't double up), don't whisper, said no, and an officer's allow whispers
-- (clears the lot: Don't whisper, said no, the reply, the whispered stamp)
local PR_KINDS = { r = true, n = true, s = true, c = true }
GF.Comm:Register("PR", function(msg, sender, channel)
    if channel ~= "GUILD" or type(msg) ~= "table" or type(msg.i) ~= "table" or type(sender) ~= "string" then return end
    if not PR_KINDS[msg.k] then return end
    local R = GF.Roster
    if not (R and R:IsMember(sender)) then return end
    if msg.k == "c" and not isOfficer(sender) then return end
    local p = dbP()
    if not p then return end
    local t, n = now(), 0
    for _, id in ipairs(msg.i) do
        n = n + 1
        if n > T.RING_CAP then break end
        if type(id) == "string" and #id >= 3 and #id <= 48 and not id:find("[%c|:]") then
            if msg.k == "r" then p.rang[id] = { t = t, by = sender }
            elseif msg.k == "n" then p.noRing[id] = t
            elseif msg.k == "s" then p.saidNo[id] = t
            else
                p.noRing[id], p.saidNo[id], p.replied[id] = nil, nil, nil
                -- and this session's word on them, which would otherwise still say sent or replied. A whisper
                -- of mine still waiting on its echo stays put, so the echo, reply or 8 s look still finds it.
                local st = ring.live[id]
                if not (st and st.s == "sent" and st.b and ring.batches[st.b]) then
                    p.rang[id] = nil
                    ring.live[id], ring.undone[id] = nil, nil
                end
            end
        end
    end
    P:Invalidate()
    GF:Fire("GF_PUG_RING", nil, "stamps")
end)

-------------------------------------------------------------------------------
-- Invites
-------------------------------------------------------------------------------
local function recentlyInvited(id) return invitedAt[id] and API.Time() - invitedAt[id] < INVITE_WAIT end

--- Invite(nameOrId) -> ok, reason. From a click.
function P:Invite(x)
    if GF.gateShut then return false, "gate" end
    local who = resolve(x)
    if not (who and who.full) then return false, "noname" end
    if self:InMyGroup(who.id) then return false, "here" end
    if API.InGroup() and not API.CanLeadGroup() then return false, "notlead" end
    local ok, why = API.Invite(who.full)
    if ok then invitedAt[who.id] = API.Time() end
    return ok and true or false, (not ok) and why or nil
end

--- Invites out in the last two minutes that haven't turned up yet: they've got a seat each.
local function pendingInvites()
    local n, t = 0, API.Time()
    for id, at in pairs(invitedAt) do
        if t - at >= INVITE_WAIT then
            invitedAt[id] = nil
        elseif not P:InMyGroup(id) then
            n = n + 1
        end
    end
    return n
end

--- InviteKeen(ids) -> sent, reason ("none" | "notlead" | "full" | "raidfull" | "solofull" | "gate"),
-- needRaid. From a click. As many as there's room for (less the invites still out); "full" with
-- needRaid when a party can't take the rest, "raidfull" in a raid with no room, "solofull" when
-- there's no group yet to make a raid of.
function P:InviteKeen(ids)
    if GF.gateShut then return 0, "gate" end
    if type(ids) ~= "table" then return 0, "none" end
    local inGroup, inRaid = API.InGroup(), API.InRaid()
    if inGroup and not API.CanLeadGroup() then return 0, "notlead" end
    local todo = {}
    for _, id in ipairs(ids) do
        local who = resolve(id)
        if who and who.full and not recentlyInvited(who.id) and not self:InMyGroup(who.id) then todo[#todo + 1] = who end
    end
    if #todo == 0 then return 0, "none" end
    local free
    if not inGroup then
        free = 4
    elseif inRaid then
        local ev = nextRaid()
        free = ((ev and ev.size) or 40) - API.NumGroupMembers()
    else
        free = 5 - API.NumGroupMembers()
    end
    free = max(0, free - pendingInvites())
    local sent = 0
    for i = 1, min(#todo, free) do
        if API.Invite(todo[i].full) then
            sent = sent + 1
            invitedAt[todo[i].id] = API.Time()
        end
    end
    if #todo > free then
        if inRaid then return sent, "raidfull", false end
        if not inGroup then return sent, "solofull", false end
        return sent, "full", true
    end
    return sent, nil, false
end

-------------------------------------------------------------------------------
-- Housekeeping
-------------------------------------------------------------------------------
local MET_MAX = 300
local WEEK = 7 * DAY

--- Prune(): old met records (past MET_DAYS, then the oldest past 300), old asks, week-old ring stamps.
function P:Prune()
    local c, p, t = cdbP(), dbP(), now()
    if c then
        local keep = {}
        for id, m in pairs(c.met) do
            if type(id) ~= "string" or type(m) ~= "table" or type(m.last) ~= "number" or t - m.last > T.MET_DAYS * DAY then
                c.met[id] = nil
            else
                keep[#keep + 1] = { id = id, last = m.last }
            end
        end
        if #keep > MET_MAX then
            tsort(keep, function(a, b)
                if a.last ~= b.last then return a.last > b.last end
                return a.id < b.id
            end)
            for i = MET_MAX + 1, #keep do c.met[keep[i].id] = nil end
        end
        self:Asks()
        self:Quieted()
    end
    if p then
        for id, r in pairs(p.rang) do
            if type(r) ~= "table" or type(r.t) ~= "number" or t - r.t > WEEK then p.rang[id] = nil end
        end
        for id, r in pairs(p.replied) do
            if type(r) ~= "table" or type(r.t) ~= "number" or t - r.t > WEEK then p.replied[id] = nil end
        end
        for id, b in pairs(p.bounced) do
            if type(b) ~= "number" or t - b > WEEK then p.bounced[id] = nil end
        end
        for id, b in pairs(p.noRing) do
            if type(b) ~= "number" or t - b > KEEP_DAYS * DAY then p.noRing[id] = nil end
        end
        for id, b in pairs(p.saidNo) do
            if type(b) ~= "number" or t - b > (tonumber(T.SAID_NO_DAYS) or 7) * DAY then p.saidNo[id] = nil end
        end
        for id, s in pairs(p.seen) do
            if type(s) ~= "table" or type(s.t) ~= "number" or t - s.t > T.MET_DAYS * DAY then p.seen[id] = nil end
        end
        ringLog()
    end
    self:Invalidate()
end

-------------------------------------------------------------------------------
-- What the UI can say for a reason
-------------------------------------------------------------------------------
function P:Why(reason)
    local key = API.MyKey() or "you"
    local texts = {
        noname = "Can't read their full name, so there's nothing to pin it on.",
        self = "Rating yourself? Nice try.",
        guildie = "They're in the guild. Pugs only.",
        notmet = ("Group with them for %d minutes first."):format(ceil(T.MIN_SECS / 60)),
        clash = ("Two of you answer to %s. Ratings are off until that's fixed."):format(key),
        plebcap = "That's enough plebs for one day. Sleep on it.",
        invalid = "That didn't add up, so nothing was saved.",
        notofficer = "Officers only.",
        notmanager = "Ask an officer to use the Pug finder.",
        lockdown = "Can't whisper from in here. Open the Pug finder before you zone in, or use Whisper on each row.",
        gate = "Greenfields is switched off outside the guild.",
        blocked = "The game blocked that. Sending one at a time from here.",
        combat = "Not mid-fight. Try again once it's over.",
        cap = "That's plenty of whispers for one night. Give it a few hours.",
        none = "Nobody to send to.",
        notlead = "You need lead or assist to invite.",
        full = "Not enough room. Make it a raid first.",
        raidfull = "The raid's full.",
        solofull = "Four at a time till you've got a group. Make it a raid once they're in.",
        here = "They're already in the group.",
        settling = "Still syncing with the guild. Try again in a minute.",
    }
    return texts[reason] or tostring(reason or "")
end

-------------------------------------------------------------------------------
-- Doctor
-------------------------------------------------------------------------------
function P:DoctorLines(add)
    local metN = 0
    for _ in pairs(metTable()) do metN = metN + 1 end
    local b = self:Book()
    local rated, votes = 0, 0
    for _, e in ipairs(b.list) do
        if e.n > 0 then rated = rated + 1; votes = votes + e.n end
    end
    add("Pugs: %d met, %d asks waiting, %d rated in the book (%d votes), %d docs synced; last ask: %s",
        metN, #self:Asks(), rated, votes, GF.Store:Count(DATA), diag.noAsk)
    add("Pugs reads: %d complete, %d incomplete, %d before the roster was in; skipped %d with no surname, %d hidden; last: %s",
        diag.complete, diag.incomplete, diag.notReady, diag.skippedNoSurname, diag.skippedSecret, diag.lastRead)
    local p, saidN, noN = stamps(), 0, 0
    for id in pairs(p.saidNo) do
        if saidNoAt(p, id) then saidN = saidN + 1 end
    end
    for _ in pairs(p.noRing) do noN = noN + 1 end
    add("Pugs whispers: last sender came as %s (%d hidden); %d sent (%d blocked, %d unconfirmed), %d delivered, %d offline, %d replies; "
        .. "%d said no lately, %d don't whisper; batch size now %d%s%s",
        diag.sender, diag.replySecret, diag.sent, diag.undone, diag.unsure, diag.informs, diag.bounces, diag.replies, saidN, noN, T.RING_BATCH,
        diag.batchWhy and (" (" .. diag.batchWhy .. ")") or "", self:Settling() and "; still settling after login" or "")
    add("Pugs menu hooked: %s (%s), setting %s; my full name %s; last block: %s",
        menuHooked and "yes" or "no", diag.menu, settings().pugMenu and "on" or "off",
        myFullName() and "read" or "not read", diag.block)
end

-------------------------------------------------------------------------------
-- Slash
-------------------------------------------------------------------------------
local function openRing()
    local PU = GF.PugsUI
    if PU and PU.OpenRing then return PU:OpenRing() end
    if GF.UI and GF.UI.OpenMain then GF.UI:OpenMain("roster", "pugs") end
end

GF:RegisterSlash("pugs", function(args)
    local a = (args or ""):lower():match("^%s*(%S*)")
    local PU = GF.PugsUI
    if a == "test" then
        if PU and PU.ShowTest then return PU:ShowTest() end
        if PU and PU.Present then return PU:Present(P:TestAsk()) end
        return GF:Print("The rating card isn't in this version yet.")
    end
    if a == "find" then return openRing() end
    if a == "quiet" then
        P:Quiet(DAY)
        return GF:Print("No questions about pugs till tomorrow.")
    end
    if GF.UI and GF.UI.OpenMain then GF.UI:OpenMain("roster", "pugs") end
end, "Pugs (test: the rating card, find: Pug finder, quiet: no asks today)")

-------------------------------------------------------------------------------
-- Wiring
-------------------------------------------------------------------------------
local function scanSoon(sec) P.Soon("pugs-scan", sec or 2, function() P:Scan() end) end

-- looks every few seconds whether a read's due, so a changed T.SCAN takes straight away
local function loop()
    local every = tonumber(T.SCAN) or 60
    if not lastRead or API.Time() - lastRead >= every - 0.5 then GF:Safe("pugs:scan", P.Scan, P) end
    P.Soon("pugs-loop", max(1, min(5, every)), loop)
end

function P:OnInit()
    cdbP()
    dbP()
    local owner = "Pugs"
    -- a fight ending or a zone change can lift the chat restriction: read again, and the Pug finder looks again
    GF:RegisterEvent("PLAYER_REGEN_ENABLED", function()
        scanSoon(1)
        GF:Fire("GF_PUG_RING", nil, "state")
    end, owner)
    GF:RegisterEvent("ZONE_CHANGED_NEW_AREA", function()
        scanSoon(2)
        GF:Fire("GF_PUG_RING", nil, "state")
    end, owner)
    GF:RegisterEvent("ADDON_RESTRICTION_STATE_CHANGED", function()
        scanSoon(1)
        GF:Fire("GF_PUG_RING", nil, "state")
    end, owner)
    GF:RegisterEvent("UPDATE_MOUSEOVER_UNIT", function() sighting("mouseover") end, owner)
    GF:RegisterEvent("PLAYER_TARGET_CHANGED", function() sighting("target") end, owner)
    GF:RegisterEvent("CHAT_MSG_WHISPER", onWhisper, owner)
    GF:RegisterEvent("CHAT_MSG_WHISPER_INFORM", onInform, owner)
    GF:RegisterEvent("CHAT_MSG_SYSTEM", onSystem, owner)
    GF:RegisterEvent("ADDON_ACTION_BLOCKED", onBlocked, owner)
    GF:RegisterEvent("ADDON_ACTION_FORBIDDEN", onBlocked, owner)
    GF:RegisterEvent("PLAYER_ENTERING_WORLD", function() myGuid = nil end, owner)
end

--- A real login (not a /reload) starts the settling: the SavedVariables may be older than the guild's.
function P:OnEnterWorld(isInitialLogin)
    if Readable(isInitialLogin) and isInitialLogin == true then settleFrom = API.Time() end
end

function P:OnLogin()
    loginAt = API.Time()
    API.TooltipPostCall("Unit", onUnitTooltip)
    hookMenus()
    GF:Safe("pugs:prune", P.Prune, P)
    P.Soon("pugs-loop", 5, loop)
end

GF:On("GF_GROUP_UPDATED", function() scanSoon(2) end)
GF:On("GF_ENTER_WORLD", function() scanSoon(2) end)
GF:On("GF_GUILD_READY", function() P:Invalidate() end)
GF:On("GF_ROSTER_UPDATED", function()
    roster.dirty = true
    -- read it now, so everyone the roster's shown this session stays a guildie after they leave
    GF:Safe("pugs:roster", rosterIndex)
    P.Soon("pugs-roster", 5, function()
        P:Invalidate()
        GF:Safe("pugs:retract", retractGuildies)
    end)
end)
GF:On("GF_STORE_PRUNED", function(name) if name == DATA then P:Invalidate() end end)
-- who's whose alt lives in the profile docs
GF:On("GF_STORE_CHANGED", function(name)
    if name == "profile" then P.Soon("pugs-profiles", 5, function() P:Invalidate() end) end
end)
