--[[ Greenfields - Modules/PugsUI.lua
     Pugs, drawn. The data is Modules/Pugs.lua (GF.Pugs); this file owns everything you see:

       the Pugs tab       a view on the Residents page (Modules/Residents.lua builds it lazily with
                          PugsUI:BuildView): filters up top, the book as a list, stars and all
       the rating card    GreenfieldsPugPrompt, "Rate your pugs" after a run
       the Pug finder     GreenfieldsRingPanel: whisper the top-rated pugs for raid night
       toasts             a vote landing, a refusal, a pug whispering back

     Stars are the media icons, never text: a half star is the filled one cut down the middle with
     texcoords. Gold stays on the stars; the tier colour goes on the row's left edge and its name.
     Nothing in here whispers on its own: Send and Invite only ever run inside their click. ]]

local _, GF = ...
local API, U, UI, T = GF.API, GF.Util, GF.UI, GF.Theme
local C = T.c
local P = GF.Pugs
if not P then return end   -- the data side didn't load: Residents says so on the tab

local PU = {}
GF.PugsUI = PU

local type, pairs, ipairs, tostring, tonumber = type, pairs, ipairs, tostring, tonumber
local floor, ceil, max, min = math.floor, math.ceil, math.max, math.min
local concat = table.concat

local ROW_H = 46
local STAR = 14
local PROMPT_W, PROMPT_ROWS = 520, 4
local PANEL_W, PANEL_H, PANEL_ROW = 620, 556, 30
local FADE_AFTER = 30       -- an untouched rating card goes after this long (the ask keeps waiting)
local RETRY = 5             -- held back (a fight, a lockdown, another popup): look again this often

-- the same muted data colours Residents uses, so the two tabs read as one page
local GOOD = { 0.46, 0.80, 0.56, 1 }
local WARN = { 0.93, 0.76, 0.28, 1 }
local BAD = { 0.92, 0.44, 0.42, 1 }
local GOLD_DIM = { C.wowGold[1] * 0.82, C.wowGold[2] * 0.82, C.wowGold[3], 1 }
local STAR_ON = C.gold
local DOT = "  " .. T:Wrap("dim", "\194\183") .. "  "

local STARS = {
    { key = "any", text = "Any", icon = "star" },
    { key = "3", text = "3+", icon = "star_fill" },
    { key = "4", text = "4+", icon = "star_fill" },
    { key = "unrated", text = "Unrated" },
    { key = "plebs", text = "Plebs" },
}
local STAR_TIPS = {
    any = "Everyone in the book, rated or not.",
    ["3"] = "3 stars and up.",
    ["4"] = "4 stars and up.",
    unrated = "Grouped with, never rated.",
    plebs = "Plebs and SuperPlebs: 2.5 stars or less.",
}
local ROLES = {
    { key = "any", text = "Any", icon = "roster" },
    { key = "tank", text = "Tank", icon = T.roles.tank.icon },
    { key = "healer", text = "Healer", icon = T.roles.healer.icon },
    { key = "melee", text = "Melee", icon = T.roles.melee.icon },
    { key = "ranged", text = "Ranged", icon = T.roles.ranged.icon },
}
local SORTS = {
    { value = "stars", text = "By stars", icon = "star_fill", says = "best first" },
    { value = "seen", text = "Seen lately", icon = "eye", says = "seen lately first" },
    { value = "recent", text = "Most recent", icon = "clock", says = "newest first" },
    { value = "name", text = "By name", icon = "roster", says = "by name" },
    { value = "most", text = "Most rated", icon = "bubble", says = "most rated first" },
}
local SORT_BY = {}
for _, s in ipairs(SORTS) do SORT_BY[s.value] = s end
local ROLE_PLURAL = { tank = "tanks", healer = "healers", melee = "melee", ranged = "ranged" }
local STAR_WORDS = { ["3"] = "3+ stars", ["4"] = "4+ stars", unrated = "unrated", plebs = "plebs" }
local THRESHOLDS = {
    { key = 3, text = "3 stars and up" },
    { key = 3.5, text = "3.5 stars and up" },
    { key = 4.5, text = "4.5 stars and up" },
}
local STATUS = {
    sent = { text = "Sent", color = WARN },
    got = { text = "Delivered", color = GOOD },
    bounced = { text = "Offline", color = C.faint },
    replied = { text = "Replied", color = C.blue },
    keen = { text = "Yes", color = C.green },
    -- nothing came back from the game: it might have gone, it might not (tick them again for another go)
    unsure = { text = "Unconfirmed", color = WARN },
}

-------------------------------------------------------------------------------
-- Small helpers
-------------------------------------------------------------------------------
local function minutesTogether() return ceil((tonumber(P.T.MIN_SECS) or 600) / 60) end

local function emptyLines()
    return ("Group with a pug for %d minutes and we'll ask how they went.\n"
        .. "Kudos or Pleb them from this list any time after.\n"
        .. "Once there are top-rated pugs, the Pug finder whispers them for raid night."):format(minutesTogether())
end

local function prefs()
    local s = GF.db and GF.db.settings
    if type(s) ~= "table" then return { sort = "stars" } end
    if type(s.pugsUI) ~= "table" then s.pugsUI = {} end
    local p = s.pugsUI
    if not SORT_BY[p.sort] then p.sort = "stars" end
    return p
end

--- "12 min ago", "3 h ago", "4 days ago"
local function ago(t)
    if type(t) ~= "number" then return "a while back" end
    local d = max(0, U.Now() - t)
    if d < 90 then return "just now" end
    if d < 3600 then return floor(d / 60) .. " min ago" end
    if d < 86400 then return floor(d / 3600) .. " h ago" end
    local days = floor(d / 86400)
    if days < 14 then return days .. U.Plural(days, " day") .. " ago" end
    return floor(days / 7) .. " weeks ago"
end

--- "48 minutes", "1 hour 12 minutes"
local function runLength(secs)
    local m = floor((tonumber(secs) or 0) / 60 + 0.5)
    if m < 60 then return m .. U.Plural(m, " minute") end
    local h = floor(m / 60)
    m = m % 60
    return h .. U.Plural(h, " hour") .. (m > 0 and (" " .. m .. U.Plural(m, " minute")) or "")
end

local function nameOf(e) return U.Color(e.name or e.id or "?", U.ClassColorHex(e.class)) end

local function levelClass(level, class)
    local cls = class and API.ClassName(class) or nil
    if level and cls then return level .. " " .. cls end
    return cls or (level and ("Level " .. level)) or nil
end

local function voterName(key)
    local R = GF.Roster
    return U.ClassName(key, R and R.Class and R:Class(key) or nil)
end

local function names(list)
    local out = {}
    for i, key in ipairs(list or {}) do out[i] = voterName(key) end
    return concat(out, ", ")
end

--- "NightElf" -> "Night Elf"
local function raceText(r)
    if type(r) ~= "string" then return nil end
    return (r:gsub("(%l)(%u)", "%1 %2"))
end

--- Sizes a FontString to its text, capped at maxW. Returns the width used.
local function fitText(fs, maxW)
    fs:SetWidth(0)
    local w = (fs.GetUnboundedStringWidth and fs:GetUnboundedStringWidth()) or fs:GetStringWidth() or 0
    local use = min(maxW, w + 2)
    fs:SetWidth(max(1, use))
    return use
end

local function hasBit(mask, b) return floor((mask or 0) / 2 ^ (b - 1)) % 2 == 1 end

--- The role part of a mask (roles go with either vote).
local function roleBits(mask)
    local out = 0
    for b = 1, 4 do
        if hasBit(mask, b) then out = out + 2 ^ (b - 1) end
    end
    return out
end

--- The role a class usually plays (Raids' guess), as a tag key, or nil.
local function guessRole(class)
    local R = GF.Raids
    if not (class and R and R.DefaultRole) then return nil end
    local ok, r = pcall(R.DefaultRole, class)
    return ok and T.roles[r] and r or nil
end

local function isOfficer()
    local R = GF.Roster
    return R and R.IsOfficer and R:IsOfficer(API.MyKey()) or false
end

local function toast(title, text, style, icon, extra)
    local t = { title = title, text = text, style = style or "green", icon = icon or "star_fill" }
    for k, v in pairs(extra or {}) do t[k] = v end
    UI:Toast(t)
end

-- what to say for the newer reasons when the data side hasn't got words for them
local WHY_SPARE = {
    settling = "Still syncing with the guild. Try again in a minute.",
    raidfull = "The raid's full.",
    solofull = "Four at a time till you've got a group. Make it a raid once they're in.",
    full = "Not enough room. Make it a raid first.",
}

local function why(reason)
    local s = P:Why(reason)
    if (type(s) ~= "string" or s == "" or s == tostring(reason)) and WHY_SPARE[reason] then return WHY_SPARE[reason] end
    return s or ""
end

--- Still catching up after login (Pugs.lua's Settling): no votes, no cards till it's done.
local function settling()
    return P.Settling and P:Settling() and true or false
end

local function refused(who, reason)
    toast("Can't do that", (who and (who .. ": ") or "") .. why(reason), "red", "warning", { key = "pug-refused-" .. tostring(reason) })
end

-------------------------------------------------------------------------------
-- Stars: five media icons; a half star is the filled one cut down the middle
-------------------------------------------------------------------------------
--- StarRow(parent, size, gap) -> frame with :Set(half, dim). half nil = nobody's said (five faint outlines).
local function starRow(parent, size, gap)
    gap = gap or 2
    local f = CreateFrame("Frame", nil, parent)
    f:SetSize(size * 5 + gap * 4, size)
    f.slots = {}
    for i = 1, 5 do
        local x = (i - 1) * (size + gap)
        local s = {}
        s.empty = f:CreateTexture(nil, "ARTWORK", nil, 0)
        s.empty:SetTexture(T.Icon("star"))
        s.empty:SetSize(size, size)
        s.empty:SetPoint("LEFT", x, 0)
        s.full = f:CreateTexture(nil, "ARTWORK", nil, 1)
        s.full:SetTexture(T.Icon("star_fill"))
        s.full:SetSize(size, size)
        s.full:SetPoint("LEFT", x, 0)
        s.half = f:CreateTexture(nil, "ARTWORK", nil, 1)
        s.half:SetTexture(T.Icon("star_fill"))
        s.half:SetTexCoord(0, 0.5, 0, 1)
        s.half:SetSize(size / 2, size)
        s.half:SetPoint("LEFT", x, 0)
        f.slots[i] = s
    end
    function f:Set(half, dim)
        local a = dim and 0.55 or 1
        local rated = type(half) == "number"
        for i, s in ipairs(self.slots) do
            local fill = 0
            if rated then fill = (half >= i and 1) or (half >= i - 0.5 and 0.5) or 0 end
            s.full:SetShown(fill == 1)
            s.half:SetShown(fill == 0.5)
            s.empty:SetShown(fill < 1)
            s.full:SetVertexColor(STAR_ON[1], STAR_ON[2], STAR_ON[3], a)
            s.half:SetVertexColor(STAR_ON[1], STAR_ON[2], STAR_ON[3], a)
            if fill == 0.5 then
                -- the other half keeps its outline, in the same gold
                s.empty:SetVertexColor(STAR_ON[1], STAR_ON[2], STAR_ON[3], a * 0.75)
            else
                s.empty:SetVertexColor(C.bronze[1], C.bronze[2], C.bronze[3], rated and 0.45 or 0.28)
            end
        end
    end
    f:Set(nil)
    return f
end
PU.StarRow = starRow

-------------------------------------------------------------------------------
-- Rating from a click (the list's menu, the Pug finder's menu)
-------------------------------------------------------------------------------
local function rate(e, v)
    local mask
    if e.mine and e.mine.v == v then
        mask = e.mine.tg
    elseif e.mine and e.mine.tg then
        mask = roleBits(e.mine.tg)       -- a change of heart keeps the role, drops the rest
    else
        local r = e.role or guessRole(e.class)
        mask = r and P:TagMask(r) or nil
    end
    if mask == 0 then mask = nil end
    local ok, why = P:Rate(e.id, v, mask, "list")
    if not ok then refused(e.name, why) end
end

local function retract(e)
    local ok, why, by = P:Retract(e.id)
    if ok then
        toast("Taken back", "Your vote on " .. (e.name or "them") .. " is removed.", "blue", "close")
    elseif why == "other" and by then
        local v = e.mine and e.mine.v == 1 and "kudos" or "pleb"
        local who = U.ShortName(by)
        toast("Not this one", ("%s's %s still stands. Take it back on %s."):format(who, v, who), "yellow", "warning")
    else
        refused(e.name, why == "none" and "invalid" or why)
    end
end

local function invite(e)
    local ok, reason = P:Invite(e.id)
    if ok then
        toast("Invite sent", "Invite sent to " .. (e.name or "them") .. ".", "green", "plus", { key = "pug-inv-" .. e.id })
    else
        refused(e.name, reason or "invalid")
    end
end

local SAID_NO_SECS = 7 * 86400

--- When they last said no (a soft no keeps them off the Pug finder for a week), or nil.
local function saidNoAt(e)
    local t = type(e) == "table" and tonumber(e.saidNo) or nil
    if not t then return nil end
    local days = tonumber(P.T.SAID_NO_DAYS)
    if U.Now() - t >= (days and days * 86400 or SAID_NO_SECS) then return nil end
    return t
end

--- Officers: back on the Pug finder after a no (theirs or an officer's), straight away: the no, the
-- reply and the sent stamp all come off. -> ok
local function ringAgain(e)
    if not P.RingAgain then return false end
    local ok, reason = P:RingAgain(e.id)
    if ok then
        toast("Back on the list", (e.name and (e.name .. "'s") or "They're") .. " back on the Pug finder.", "blue", "bubble",
            { key = "pug-again-" .. tostring(e.id) })
    else
        refused(e.name, reason or "invalid")
    end
    return ok and true or false
end

local tagMenu -- forward: (e)

--- One tag on or off, then the menu again (it closes on every click).
local function toggleTag(e, bit)
    if not e.mine then return end
    local mask = e.mine.tg or 0
    local on = hasBit(mask, bit)
    local n = 0
    for b = 1, 15 do if hasBit(mask, b) then n = n + 1 end end
    if not on and n >= 3 then
        toast("Three's plenty", "Three tags at most. Take one off first.", "yellow", "warning", { key = "pug-tags-full" })
        return
    end
    local new = on and (mask - 2 ^ (bit - 1)) or (mask + 2 ^ (bit - 1))
    local ok, why = P:Rate(e.id, e.mine.v, new > 0 and new or nil, "tags")
    if not ok then return refused(e.name, why) end
    local fresh = P:Get(e.id)
    if fresh and fresh.mine then tagMenu(fresh) end
end

tagMenu = function(e)
    local mine = e.mine
    if not mine then return end
    local kind = mine.v == 1 and "good" or "bad"
    local tags = P:Tags()
    local items = { { text = "Tags for " .. nameOf(e) .. " (3 at most)", title = true } }
    local function add(t, icon)
        items[#items + 1] = { text = t.text, icon = icon, checked = hasBit(mine.tg, t.bit),
            func = function() toggleTag(e, t.bit) end }
    end
    -- the roles first, then the words that go with the vote
    for _, t in ipairs(tags) do
        if t.kind == "role" then add(t, T.roles[t.key] and T.roles[t.key].icon) end
    end
    items[#items + 1] = { separator = true }
    for _, t in ipairs(tags) do
        if t.kind == kind then add(t, kind == "good" and "plus" or "minus") end
    end
    UI:OpenMenu(nil, items, { width = 220 })
end

local function voterMenu(e)
    local items = { { text = "Who's had a say on " .. nameOf(e), title = true } }
    for _, v in ipairs(e.votes or {}) do
        local who = voterName(v.key)
        items[#items + 1] = {
            text = who .. "  " .. (v.v == 1 and T:Wrap("green", "Kudos") or T:Wrap("red", "Pleb")),
            icon = "trash",
            func = function()
                UI:Confirm("Clear this voter's ratings?",
                    ("Every rating %s has given so far stops counting, for every pug, for the whole guild. New ones still count."):format(who),
                    function()
                        local ok, why = P:ClearVoter(v.voter)
                        if ok then toast("Cleared", who .. "'s ratings don't count any more.", "blue", "trash")
                        else refused(nil, why) end
                    end, "Clear them", "red")
            end,
        }
    end
    UI:OpenMenu(nil, items, { width = 220 })
end

--- The right-click menu on a pug (the list and the Pug finder share it).
local function ringinMenu(e)
    if type(e) ~= "table" or not e.id then return end
    local okK, whyK = P:CanRate(e.id, 1)
    local okP, whyP = P:CanRate(e.id, -1)
    if okK and settling() then okK, whyK = false, "settling" end
    if okP and settling() then okP, whyP = false, "settling" end
    local mine = e.mine
    local items = { { text = nameOf(e), title = true } }
    items[#items + 1] = { text = "Kudos", icon = "star_fill", checked = mine and mine.v == 1 or false, disabled = not okK,
        func = function() rate(e, 1) end }
    items[#items + 1] = { text = "Pleb", icon = "skull", checked = mine and mine.v == -1 or false, disabled = not okP,
        func = function() rate(e, -1) end }
    if not okK then
        items[#items + 1] = { text = why(whyK), disabled = true }
    elseif not okP and whyP == "plebcap" then
        items[#items + 1] = { text = why(whyP), disabled = true }
    end
    items[#items + 1] = { text = "Tags...", icon = "pin", disabled = not mine, func = function() tagMenu(e) end }
    if mine then
        items[#items + 1] = { text = "Take my vote back", icon = "close", func = function() retract(e) end }
    end
    items[#items + 1] = { separator = true }
    items[#items + 1] = { text = "Whisper", icon = "bubble", disabled = not e.name, func = function() UI:Whisper(e.name) end }
    items[#items + 1] = { text = "Invite", icon = "plus", disabled = not e.name, func = function() invite(e) end }
    items[#items + 1] = { text = "Mark as yes", icon = "check", func = function() P:MarkKeen(e.id) end }
    if isOfficer() then
        items[#items + 1] = { separator = true }
        items[#items + 1] = { text = "Don't whisper", icon = "minus", disabled = e.noRing ~= nil, func = function()
            local ok, reason = P:NoRing(e.id)
            if not ok then refused(e.name, reason) end
        end }
        if P.RingAgain and (e.noRing or saidNoAt(e)) then
            items[#items + 1] = { text = "Allow whispers", icon = "bubble", func = function() ringAgain(e) end }
        end
        if (e.n or 0) > 0 then
            items[#items + 1] = { text = "Clear their ratings", icon = "trash", func = function()
                UI:Confirm("Clear " .. (e.name and (e.name .. "'s") or "their") .. " ratings?",
                    "Every vote on them so far stops counting, for the whole guild. They start again unrated.",
                    function()
                        local ok, why = P:Clear(e.id)
                        if ok then toast("Cleared", (e.name and (e.name .. " starts") or "They start") .. " again unrated.", "blue", "trash")
                        else refused(e.name, why) end
                    end, "Clear them", "red")
            end }
            items[#items + 1] = { text = "Voters...", icon = "roster", func = function() voterMenu(e) end }
        end
    end
    UI:OpenMenu(nil, items, { width = 190 })
end
PU.Menu = ringinMenu

-------------------------------------------------------------------------------
-- The Pugs view: list rows
-------------------------------------------------------------------------------
local AV_X, NAME_X = 12, 54

--- Steady columns: the name gets a fair share, the rating a fixed slot, the votes take what's left,
-- and where they were seen hangs off the right edge.
local function columns(w)
    w = w or 0
    local narrow = w < 640
    local seenW = narrow and 104 or 136
    local rateW = 126
    local nameW = U.Clamp(floor((w - NAME_X - seenW - rateW - 28) * 0.46), 140, 250)
    local c = { narrow = narrow, nameW = nameW, seenW = seenW, rateW = rateW }
    c.rate = NAME_X + nameW + 14
    c.word = c.rate + rateW + 14
    c.wordW = max(40, w - 12 - seenW - 10 - c.word)
    c.seen = w - 12
    return c
end

local function createRow(row)
    row.avatar = UI:Avatar(row, 30)
    row.avatar:SetPoint("LEFT", AV_X, 0)
    row.name = UI:Text(row, 13, "text", "ui")
    row.role = UI:Icon(row, 11, "shield")
    row.sub = UI:Text(row, 11, "dim")
    row.stars = starRow(row, STAR, 2)
    row.score = UI:Text(row, 12, "text", "num")
    row.tier = UI:Text(row, 11, "dim")
    row.counts = UI:Text(row, 12, "text")
    row.tags = {}
    for i = 1, 2 do row.tags[i] = UI:Pill(row, "", GOOD, { height = 16, size = 10 }) end
    row.seen = UI:Text(row, 11, "dim")
    row.seen:SetJustifyH("RIGHT")
    row.where = UI:Text(row, 11, "faint")
    row.where:SetJustifyH("RIGHT")
    row.status = UI:Pill(row, "", "dim", { height = 16, size = 10 })
    row:SetScript("OnSizeChanged", function(self, w)
        self.cols = columns(w or self:GetWidth())
        if self.entry then GF:Safe("pugsui:place", self.Place, self) end
    end)

    function row:Place()
        local c = self.cols
        if not c then return end
        self.name:ClearAllPoints()
        self.name:SetPoint("LEFT", self, "LEFT", NAME_X, 8)
        local used = fitText(self.name, c.nameW - (self.role:IsShown() and 16 or 0))
        self.role:ClearAllPoints()
        self.role:SetPoint("LEFT", self, "LEFT", NAME_X + used + 4, 8)
        self.sub:ClearAllPoints()
        self.sub:SetPoint("LEFT", self, "LEFT", NAME_X, -9)
        self.sub:SetWidth(c.nameW)
        self.stars:ClearAllPoints()
        self.stars:SetPoint("LEFT", self, "LEFT", c.rate, 8)
        self.score:ClearAllPoints()
        self.score:SetPoint("LEFT", self.stars, "RIGHT", 6, 0)
        self.tier:ClearAllPoints()
        self.tier:SetPoint("LEFT", self, "LEFT", c.rate, -9)
        self.tier:SetWidth(c.rateW)
        self.counts:ClearAllPoints()
        self.counts:SetPoint("LEFT", self, "LEFT", c.word, 8)
        self.counts:SetWidth(c.wordW)
        -- the top tags, as many as fit
        local x = c.word
        for _, p in ipairs(self.tags) do
            p:ClearAllPoints()
            if p.want and x + p:GetWidth() <= c.word + c.wordW then
                p:SetPoint("LEFT", self, "LEFT", x, -9)
                p:Show()
                x = x + p:GetWidth() + 4
            else
                p:Hide()
            end
        end
        self.seen:ClearAllPoints()
        self.seen:SetPoint("RIGHT", self, "LEFT", c.seen, 8)
        self.seen:SetWidth(c.seenW)
        self.where:ClearAllPoints()
        self.where:SetPoint("RIGHT", self, "LEFT", c.seen, -9)
        self.where:SetWidth(c.seenW)
        self.status:ClearAllPoints()
        self.status:SetPoint("RIGHT", self, "LEFT", c.seen, -9)
    end
end

local function updateRow(row, e)
    row.entry = e
    if not row.cols then row.cols = columns(row:GetWidth()) end
    local rated = (e.n or 0) > 0
    if rated then
        local tc = e.tier.color
        row:SetEdge({ tc[1], tc[2], tc[3], e.oneWord and 0.5 or 0.9 })
    else
        row:SetEdge({ C.faint[1], C.faint[2], C.faint[3], 0.35 })
    end
    row.avatar:SetClass(e.class)
    row.name:SetText(nameOf(e))
    -- a voted role is bright; a guess from their class sits back
    local role = e.role or e.roleGuess
    if role and T.roles[role] then
        local rc = T.roles[role].color
        UI:SetIcon(row.role, T.roles[role].icon)
        row.role:SetVertexColor(rc[1], rc[2], rc[3], e.role and 1 or 0.4)
        row.role:Show()
    else
        row.role:Hide()
    end
    local bits = {}
    local lc = levelClass(e.level, e.class)
    if lc then bits[#bits + 1] = lc end
    if e.guild then bits[#bits + 1] = "<" .. e.guild .. ">" end
    row.sub:SetText(#bits > 0 and concat(bits, DOT) or "Unknown pug")

    row.stars:Set(e.half, e.oneWord)
    row.score:SetText(rated and P:StarsText(e.half) or "")
    UI:SetTextColor(row.score, e.oneWord and "dim" or "text")
    if rated then
        row.tier:SetText(e.tier.text)
        local tc = e.tier.color
        UI:SetTextColor(row.tier, e.oneWord and C.dim or { tc[1], tc[2], tc[3], 1 })
        row.counts:SetText(P:CountsText(e) .. (e.oneWord and T:Wrap("faint", "  just one vote") or ""))
        UI:SetTextColor(row.counts, "text")
    else
        row.tier:SetText("Unrated")
        UI:SetTextColor(row.tier, "faint")
        row.counts:SetText("Grouped with, not rated")
        UI:SetTextColor(row.counts, "faint")
    end
    for i, p in ipairs(row.tags) do
        local info = e.top and e.top[i] and P:TagInfo(e.top[i])
        p.want = info ~= nil
        if info then
            local n = e.tags and e.tags[info.bit] or 0
            p:SetText(info.text .. (n > 1 and (" x" .. n) or ""), info.kind == "bad" and BAD or GOOD)
        end
    end

    -- right: when they were last about (seen, else where we grouped), and how the Pug finder went
    local seenAt, met = e.seen, e.met
    local where = (met and met.z) or e.where
    if seenAt then
        row.seen:SetText("Seen " .. ago(seenAt))
        UI:SetTextColor(row.seen, (U.Now() - seenAt < 3600) and GOOD or C.dim)
        row.where:SetText(where or "")
    elseif met and met.last then
        row.seen:SetText((where and (where .. ", ") or "Grouped ") .. ago(met.last))
        UI:SetTextColor(row.seen, "dim")
        row.where:SetText("")
    elseif e.last then
        row.seen:SetText((e.where and (e.where .. ", ") or "Rated ") .. ago(e.last))
        UI:SetTextColor(row.seen, "dim")
        row.where:SetText("")
    else
        row.seen:SetText("")
        row.where:SetText("")
    end
    local st, d = P:RingStatus(e.id)
    local no = saidNoAt(e)
    -- a no that's landed since beats "Unconfirmed"
    if st == "unsure" and (e.noRing or no) then st, d = nil, nil end
    local s = st and STATUS[st]
    local label, color
    if s then
        label, color = s.text, s.color
        if st == "sent" and d and d.by and d.by ~= API.MyKey() then label = "Sent by " .. U.ShortName(d.by) end
        if st == "replied" and no then label, color = "Said no", WARN end
    elseif e.noRing then
        label, color = "Don't whisper", C.faint
    elseif no then
        label, color = "Said no " .. ago(no), WARN
    end
    if label then
        row.status:SetText(label, color)
        row.status:Show()
        row.where:Hide()
    else
        row.status:Hide()
        row.where:Show()
    end
    row:Place()
end

local function rowTooltip(row, e)
    local lines = {}
    local rated = (e.n or 0) > 0
    if rated then
        local tc = e.tier.color
        lines[#lines + 1] = { P:StarsText(e.half) .. " stars", U.Color(e.tier.text, tc[1], tc[2], tc[3]) }
        if e.oneWord then lines[#lines + 1] = T:Wrap("faint", "Only one vote so far.") end
    else
        lines[#lines + 1] = { "Unrated", T:Wrap("faint", "nobody's rated them") }
    end
    local race = raceText(e.race)
    local who = levelClass(e.level, e.class)
    if who then
        if race and e.class then who = (e.level and (e.level .. " ") or "") .. race .. " " .. API.ClassName(e.class) end
        lines[#lines + 1] = { who, e.guild and ("<" .. e.guild .. ">") or "" }
    end
    local role = e.role or e.roleGuess
    if role and T.roles[role] then
        lines[#lines + 1] = { "Plays", T.roles[role].label .. (e.role and "" or T:Wrap("faint", " (probably, going by class)")) }
    end
    if #(e.kudosBy or {}) > 0 then lines[#lines + 1] = { T:Wrap("green", "Kudos"), names(e.kudosBy) } end
    if #(e.plebBy or {}) > 0 then lines[#lines + 1] = { T:Wrap("red", "Pleb"), names(e.plebBy) } end
    local tagLines = {}
    for _, t in ipairs(P:Tags()) do
        local n = e.tags and e.tags[t.bit]
        if n and n > 0 then
            tagLines[#tagLines + 1] = { (t.kind == "bad" and T:Wrap("red", t.text)) or (t.kind == "good" and T:Wrap("green", t.text)) or t.text, "x" .. n }
        end
    end
    if #tagLines > 0 then
        lines[#lines + 1] = " "
        for _, l in ipairs(tagLines) do lines[#lines + 1] = l end
    end
    lines[#lines + 1] = " "
    if e.mine then
        local mine = (e.mine.v == 1 and T:Wrap("green", "Kudos") or T:Wrap("red", "Pleb"))
        if e.mine.by and e.mine.by ~= API.MyKey() then mine = mine .. T:Wrap("dim", " (on " .. U.ShortName(e.mine.by) .. ")") end
        lines[#lines + 1] = { "Your vote", mine }
    end
    local metAt = e.met and e.met.last
    if metAt then
        lines[#lines + 1] = { "Last grouped", (e.met.z and (e.met.z .. ", ") or "") .. ago(metAt) }
    elseif e.where and e.last then
        lines[#lines + 1] = { "Last rated", e.where .. ", " .. ago(e.last) }
    end
    if e.seen then lines[#lines + 1] = { "Seen", ago(e.seen) } end
    local st, d = P:RingStatus(e.id)
    if st == "unsure" and (e.noRing or saidNoAt(e)) then st, d = nil, nil end
    if st and STATUS[st] then
        local s = STATUS[st]
        local txt = U.Color(s.text, s.color[1], s.color[2], s.color[3])
        if d and d.by and d.by ~= API.MyKey() then txt = "Sent by " .. voterName(d.by) end
        if d and d.t then txt = txt .. T:Wrap("dim", ", " .. ago(d.t)) end
        lines[#lines + 1] = { "Pug finder", txt }
        if d and d.text then lines[#lines + 1] = T:Wrap("dim", "\"" .. d.text .. "\"") end
    end
    local no = saidNoAt(e)
    if e.noRing then
        lines[#lines + 1] = T:Wrap("yellow", "Don't whisper: they told us to stop, or an officer said so.")
    elseif no then
        lines[#lines + 1] = T:Wrap("yellow", "Said no " .. ago(no) .. ". Off the Pug finder for a week.")
    end
    if (e.noRing or no) and isOfficer() and P.RingAgain then
        lines[#lines + 1] = T:Wrap("dim", "Changed their mind? Click, then Allow whispers.")
    end
    if e.newFace then lines[#lines + 1] = T:Wrap("yellow", "New face under an old name: votes on whoever had it before don't count.") end
    if e.warn then lines[#lines + 1] = T:Wrap("red", "Tagged " .. e.warn .. ": the Pug finder leaves them unticked.") end
    lines[#lines + 1] = " "
    lines[#lines + 1] = T:Wrap("dim", "Click for Kudos, Pleb, Whisper and the rest")
    UI:Tip(row, nameOf(e), lines, "ANCHOR_CURSOR")
end

-------------------------------------------------------------------------------
-- The Pugs view: column labels, class chips, the toolbar
-------------------------------------------------------------------------------
local function colLabel(parent, v, text, sortKey, alignRight)
    local b = CreateFrame("Button", nil, parent)
    b:SetHeight(22)
    b.label = UI:Text(b, 11, GOLD_DIM, "ui")
    b.label:SetPoint(alignRight and "RIGHT" or "LEFT", 0, 0)
    b.label:SetText(text)
    b.sortKey = sortKey
    b:SetWidth((b.label:GetStringWidth() or 30) + 16)
    b.chev = UI:Icon(b, 9, "chevron_down", "OVERLAY", "wowGold")
    if alignRight then b.chev:SetPoint("RIGHT", b.label, "LEFT", -3, 0) else b.chev:SetPoint("LEFT", b.label, "RIGHT", 3, 0) end
    b.chev:Hide()
    b:SetScript("OnEnter", function(self)
        UI:SetTextColor(self.label, "text")
        UI:Tip(self, nil, { "Sort " .. SORT_BY[self.sortKey].text:lower() })
    end)
    b:SetScript("OnLeave", function(self)
        UI:SetTextColor(self.label, prefs().sort == self.sortKey and "wowGold" or GOLD_DIM)
        UI:HideTip()
    end)
    b:SetScript("OnClick", function(self)
        UI.Sound(841)
        prefs().sort = self.sortKey
        v.sortDD:Refresh()
        v:Render(true)
    end)
    return b
end

local function buildColumns(panel, v)
    local cols = CreateFrame("Frame", nil, panel)
    cols:SetPoint("TOPLEFT", 8, -3)
    cols:SetPoint("TOPRIGHT", -18, -3)
    cols:SetHeight(24)
    cols.labels = {
        name = colLabel(cols, v, "Pug", "name"),
        stars = colLabel(cols, v, "Rating", "stars"),
        most = colLabel(cols, v, "Votes", "most"),
        seen = colLabel(cols, v, "Seen", "seen", true),
    }
    local function place(self, w)
        -- the list's rows are 10 narrower than it (its scrollbar); these sit over the rows
        local c = columns((w or self:GetWidth() or 0))
        local L = self.labels
        for _, b in pairs(L) do b:ClearAllPoints() end
        L.name:SetPoint("LEFT", self, "LEFT", NAME_X, 0)
        L.stars:SetPoint("LEFT", self, "LEFT", c.rate, 0)
        L.most:SetPoint("LEFT", self, "LEFT", c.word, 0)
        L.seen:SetPoint("RIGHT", self, "LEFT", c.seen, 0)
    end
    cols:SetScript("OnSizeChanged", place)
    place(cols, cols:GetWidth())
    function cols:Highlight(mode)
        for _, b in pairs(self.labels) do
            local on = b.sortKey == mode
            UI:SetTextColor(b.label, on and "wowGold" or GOLD_DIM)
            b.chev:SetShown(on)
        end
    end
    return cols
end

--- A class chip: the class icon and how many, a click filters to them (again shows everyone).
local function makeChip(parent, v, class)
    local b = CreateFrame("Button", nil, parent)
    b:SetHeight(24)
    b.class = class
    local cc = API.ClassColor(class) or { r = 0.6, g = 0.6, b = 0.6 }
    b.rgb = { cc.r, cc.g, cc.b }
    b.bg = UI:Nine(b, "tag", "BACKGROUND")
    b.icon = UI:ClassIcon(b, 16)
    b.icon:SetClass(class)
    b.icon:SetPoint("LEFT", 5, 0)
    -- a dark class colour (shaman blue) is hard to read this small on navy: lift it towards white
    local tr, tg, tb = cc.r, cc.g, cc.b
    if 0.2126 * tr + 0.7152 * tg + 0.0722 * tb < 0.45 then
        tr, tg, tb = tr + (1 - tr) * 0.4, tg + (1 - tg) * 0.4, tb + (1 - tb) * 0.4
    end
    b.count = UI:Text(b, 11, { tr, tg, tb, 1 }, "num")
    b.count:SetPoint("LEFT", b.icon, "RIGHT", 4, 0)
    b.line = b:CreateTexture(nil, "ARTWORK")
    b.line:SetPoint("BOTTOMLEFT", 4, 1)
    b.line:SetPoint("BOTTOMRIGHT", -4, 1)
    b.line:SetHeight(2)
    b.line:SetColorTexture(cc.r, cc.g, cc.b, 1)
    b.line:Hide()
    function b:Paint()
        local on = v.f.class == self.class
        local other = v.f.class ~= nil and not on
        self.bg:SetVertexColor(self.rgb[1], self.rgb[2], self.rgb[3], on and 0.85 or (self:IsMouseOver() and 0.5 or 0.28))
        self.line:SetShown(on)
        self:SetAlpha(other and 0.5 or 1)
    end
    function b:SetCount(n, compact)
        self.n = n
        self.count:SetText(compact and "" or tostring(n))
        self.count:SetShown(not compact)
        self:SetWidth(compact and 26 or (5 + 16 + 4 + (self.count:GetStringWidth() or 8) + 7))
    end
    b:SetScript("OnEnter", function(self)
        self:Paint()
        local cls = API.ClassName(self.class)
        local on = v.f.class == self.class
        UI:Tip(self, U.Color(U.Plural(self.n or 0, cls), U.ClassColorHex(self.class)), {
            { "Showing", tostring(self.n or 0) },
            " ",
            T:Wrap("dim", on and "Click to show every class again" or ("Click to show only " .. U.Plural(2, cls):lower())),
        })
    end)
    b:SetScript("OnLeave", function(self) self:Paint(); UI:HideTip() end)
    b:SetScript("OnClick", function(self)
        UI.Sound(856)
        v.f.class = (v.f.class ~= self.class) and self.class or nil
        v:Render(true)
    end)
    return b
end

-------------------------------------------------------------------------------
-- The Pugs view
-------------------------------------------------------------------------------
local view
local GAP, ROW_GAP, BAR_H = 8, 8, 26

local function clearFilters(v)
    v.f.search, v.f.stars, v.f.role, v.f.lvl60, v.f.class = "", "any", "any", false, nil
    v.search:SetText("")
    if v.search.RefreshPlaceholder then v.search:RefreshPlaceholder() end
    v.stars:Select("any", true)
    v.role:Select("any", true)
    v.lvl:SetChecked(false)
    v:Render(true)
end

local function filtered(f)
    return (f.search or "") ~= "" or f.stars ~= "any" or f.role ~= "any" or f.lvl60 or f.class ~= nil
end

function PU:BuildView(parent)
    local v = CreateFrame("Frame", nil, parent)
    v:SetAllPoints(parent)
    v.f = { search = "", stars = "any", role = "any", lvl60 = false, class = nil }
    v.chips = {}

    -- the toolbar: search, stars, role, 60s, class chips; sort and the Pug finder on the right
    local tb = CreateFrame("Frame", nil, v)
    tb:SetPoint("TOPLEFT")
    tb:SetPoint("TOPRIGHT")
    tb:SetHeight(BAR_H)
    v.toolbar = tb

    v.search = UI:Search(tb, {
        width = 190, placeholder = "Name or guild...",
        onChange = function(text)
            v.f.search = U.Trim(text or "")
            v:Render(true)
        end,
    })
    -- the well art is see-through, and the night scene was showing through the box
    local solid = v.search:CreateTexture(nil, "BACKGROUND", nil, -7)
    solid:SetPoint("TOPLEFT", 2, -2)
    solid:SetPoint("BOTTOMRIGHT", -2, 2)
    solid:SetColorTexture(0.03, 0.035, 0.05, 1)

    v.stars = UI:Segmented(tb, STARS, function(key)
        v.f.stars = key
        v:Render(true)
    end, { height = 24 })
    for _, b in ipairs(v.stars.buttons) do UI.AttachTip(b, STAR_TIPS[b.key]) end
    v.stars:Select("any", true)

    v.role = UI:Segmented(tb, ROLES, function(key)
        v.f.role = key
        v:Render(true)
    end, { height = 24 })
    for _, b in ipairs(v.role.buttons) do
        local r = T.roles[b.key]
        UI.AttachTip(b, r and ("Pugs who play " .. r.label:lower() .. ": voted, or going by class when nobody's said.")
            or "Every role.")
    end
    v.role:Select("any", true)

    v.lvl = UI:Toggle(tb, "60s only", {
        get = function() return v.f.lvl60 end,
        set = function(on)
            v.f.lvl60 = on and true or false
            v:Render(true)
        end,
        tooltip = "Only pugs at 60 (the last time anyone saw).",
    })

    v.sortDD = UI:Dropdown(tb, {
        width = 132, items = SORTS, tooltip = "How to order them",
        get = function() return prefs().sort end,
        set = function(val)
            if SORT_BY[val] then prefs().sort = val end
            v:Render(true)
        end,
    })

    v.ringBtn = UI:Button(tb, "Pug finder", { style = "primary", icon = "bubble", height = 26,
        onClick = function() PU:OpenRing() end,
        tooltip = function(self)
            if self.none then
                return { "Pug finder", { "Nobody to whisper yet. It takes 3 stars or better, and more kudos than plebs." } }
            end
            return { "Pug finder", { "Whisper top-rated pugs for raid night, a few at a time, all from your clicks.",
                ("%d at 3 stars or better, with more kudos than plebs."):format(self.count or 0) } }
        end,
    })
    -- greyed, it still says why on hover (a disabled button gets no OnEnter otherwise)
    if v.ringBtn.SetMotionScriptsWhileDisabled then v.ringBtn:SetMotionScriptsWhileDisabled(true) end

    v.chipBar = CreateFrame("Frame", nil, v)
    v.chipBar:SetHeight(24)

    -- the line under it: how many, what's filtered, and Clear
    v.summary = UI:Text(v, 12, "dim")
    v.clear = CreateFrame("Button", nil, v)
    v.clear:SetHeight(18)
    v.clear.label = UI:Text(v.clear, 12, "gold", "ui")
    v.clear.label:SetPoint("LEFT")
    v.clear.label:SetText("Clear")
    v.clear:SetWidth((v.clear.label:GetStringWidth() or 30) + 4)
    v.clear:SetScript("OnEnter", function(self) UI:SetTextColor(self.label, "text"); UI:Tip(self, nil, { "Show everyone again" }) end)
    v.clear:SetScript("OnLeave", function(self) UI:SetTextColor(self.label, "gold"); UI:HideTip() end)
    v.clear:SetScript("OnClick", function()
        UI.Sound(856)
        clearFilters(v)
    end)

    -- asks you haven't answered yet
    local w = UI:Card(v)
    w:SetHeight(40)
    w.wash = w:CreateTexture(nil, "BACKGROUND", nil, 2)
    w.wash:SetPoint("TOPLEFT", 1, -1)
    w.wash:SetPoint("BOTTOMLEFT", 1, 1)
    w.wash:SetWidth(220)
    UI:Gradient(w.wash, "HORIZONTAL", 1, 0.78, 0.25, 0.10, 0)
    w.icon = UI:Icon(w, 16, "bell", "ARTWORK", "wowGold")
    w.icon:SetPoint("LEFT", 14, 0)
    w.skip = UI:Button(w, "Skip", { style = "ghost", height = 24, onClick = function()
        if w.ask then P:Drop(w.ask.id) end
    end, tooltip = "Skip this run. Nobody gets rated." })
    w.skip:SetPoint("RIGHT", -10, 0)
    w.rate = UI:Button(w, "Rate", { style = "primary", height = 24, minWidth = 64, onClick = function()
        if w.ask then PU:Present(w.ask, { force = true }) end
    end, tooltip = "Kudos or Pleb, and a tag or two" })
    w.rate:SetPoint("RIGHT", w.skip, "LEFT", -6, 0)
    w.text = UI:Text(w, 12, "text")
    w.text:SetPoint("LEFT", w.icon, "RIGHT", 10, 0)
    w.text:SetPoint("RIGHT", w.rate, "LEFT", -10, 0)
    w:Hide()
    v.waiting = w

    -- the book itself: a card whose top edge is a darker column band, like Residents
    local panel = UI:Card(v)
    panel.band = panel:CreateTexture(nil, "BACKGROUND", nil, 3)
    panel.band:SetPoint("TOPLEFT", 1, -1)
    panel.band:SetPoint("TOPRIGHT", -1, -1)
    panel.band:SetHeight(27)
    panel.band:SetColorTexture(0, 0, 0, 0.28)
    v.panel = panel
    v.cols = buildColumns(panel, v)
    local div = UI:Hairline(panel, "bronze", 0.5, "none")
    div:SetPoint("TOPLEFT", 1, -28)
    div:SetPoint("TOPRIGHT", -1, -28)
    v.list = UI:List(panel, {
        rowHeight = ROW_H, spacing = 0,
        createRow = createRow, updateRow = updateRow,
        onEnter = rowTooltip,
        onClick = function(e)
            UI:HideTip()
            ringinMenu(e)
        end,
    })
    v.list:SetPoint("TOPLEFT", 8, -29)
    v.list:SetPoint("BOTTOMRIGHT", -8, 8)
    v.emptyNone = UI:Empty(panel, emptyLines(), "star", {
        heading = "No pugs yet", width = 470,
        action = "Show me the rating card", actionIcon = "star_fill", onAction = function() PU:ShowTest() end,
    })
    v.emptyNone:Hide()
    v.emptyMatch = UI:Empty(panel, "Nobody fits all that. Loosen the filters, or go pug harder.", "search", {
        action = "Clear the filters", onAction = function() clearFilters(v) end,
    })
    v.emptyMatch:Hide()

    --- Two toolbar rows at any size: search and stars up top with the Pug finder (and Sort, when
    -- there's room for it), role and 60s under them (Sort at their end otherwise). The summary
    -- line carries the class chips on its right; they drop their counts before they'd crowd it.
    function v:Layout()
        local width = self:GetWidth() or 0
        if width <= 0 then return end
        local function at(f, x, y, h)
            f:ClearAllPoints()
            f:SetPoint("TOPLEFT", tb, "TOPLEFT", x, -(y + floor((BAR_H - h) / 2)))
        end
        local G = GAP + 4
        local ringW, sortW, starsW = self.ringBtn:GetWidth(), self.sortDD:GetWidth(), self.stars:GetWidth()
        local searchW = 190
        local sortTop = searchW + G + starsW + G + sortW + 6 + ringW <= width
        if not sortTop then searchW = U.Clamp(width - starsW - ringW - 2 * G, 120, 190) end
        self.search:SetWidth(searchW)
        at(self.search, 0, 0, 26)
        at(self.stars, searchW + G, 0, 24)
        self.ringBtn:ClearAllPoints()
        self.ringBtn:SetPoint("TOPRIGHT", tb, "TOPRIGHT", 0, 0)
        local row2 = BAR_H + ROW_GAP
        at(self.role, 0, row2, 24)
        at(self.lvl, self.role:GetWidth() + G, row2, 22)
        self.sortDD:ClearAllPoints()
        if sortTop then
            self.sortDD:SetPoint("RIGHT", self.ringBtn, "LEFT", -6, 0)
        else
            self.sortDD:SetPoint("TOPRIGHT", tb, "TOPRIGHT", 0, -row2)
        end
        local th = row2 + BAR_H
        tb:SetHeight(th)

        -- the summary line, with the class chips at its right end
        local y = th + 10
        local clearW = self.clear:IsShown() and (self.clear:GetWidth() + 8) or 0
        self.summary:SetWidth(0)
        local textW = ((self.summary.GetUnboundedStringWidth and self.summary:GetUnboundedStringWidth())
            or self.summary:GetStringWidth() or 0) + 2
        local chipsW = self:LayoutChips(false)
        if chipsW > 0 and 2 + textW + clearW + 16 + chipsW > width then chipsW = self:LayoutChips(true) end
        if self.chipCount > 0 then
            self.chipBar:ClearAllPoints()
            self.chipBar:SetPoint("TOPRIGHT", self, "TOPRIGHT", 0, -y)
            self.chipBar:SetWidth(max(1, chipsW))
            self.chipBar:Show()
        else
            self.chipBar:Hide()
        end
        self.summary:ClearAllPoints()
        self.summary:SetPoint("LEFT", self, "TOPLEFT", 2, -(y + 12))
        fitText(self.summary, max(80, width - 2 - clearW - (self.chipCount > 0 and (chipsW + 16) or 0)))
        self.clear:ClearAllPoints()
        self.clear:SetPoint("LEFT", self.summary, "RIGHT", 8, 0)
        y = y + 24 + 10
        local wt = self.waiting
        if wt:IsShown() then
            wt:ClearAllPoints()
            wt:SetPoint("TOPLEFT", self, "TOPLEFT", 0, -y)
            wt:SetPoint("TOPRIGHT", self, "TOPRIGHT", 0, -y)
            y = y + wt:GetHeight() + 10
        end
        self.panel:ClearAllPoints()
        self.panel:SetPoint("TOPLEFT", self, "TOPLEFT", 0, -y)
        self.panel:SetPoint("BOTTOMRIGHT", self, "BOTTOMRIGHT", 0, 0)
    end

    --- Places the chips right to left inside the chip bar; returns the width they need.
    function v:LayoutChips(compact)
        local list = self.chipList or {}
        local x = 0
        for i = #list, 1, -1 do
            local b = list[i]
            b:SetCount(b.n or 0, compact)
            b:ClearAllPoints()
            b:SetPoint("TOPRIGHT", self.chipBar, "TOPRIGHT", -x, 0)
            x = x + b:GetWidth() + 4
        end
        self.chipCount = #list
        return max(0, x - 4)
    end

    function v:UpdateChips(byClass)
        for _, b in pairs(self.chips) do b:Hide() end
        local list = {}
        for _, class in ipairs(API.CLASSES or {}) do
            local n = byClass[class] or 0
            if n > 0 or self.f.class == class then
                local b = self.chips[class]
                if not b then
                    b = makeChip(self.chipBar, self, class)
                    self.chips[class] = b
                end
                b.n = n
                b:Show()
                b:Paint()
                list[#list + 1] = b
            end
        end
        self.chipList = list
    end

    function v:Subtitle()
        local b = P:Book()
        local n, rated, good = #b.list, 0, 0
        for _, e in ipairs(b.list) do
            if (e.n or 0) > 0 then
                rated = rated + 1
                if e.half and e.half >= 3.5 then good = good + 1 end
            end
        end
        if n == 0 then return "Pugs we've grouped with, rated by the guild." end
        local s = ("%d %s in the book, %d rated"):format(n, U.Plural(n, "pug"), rated)
        if good > 0 then s = s .. (", %d at 3.5 stars or better"):format(good) end
        return s .. "."
    end

    function v:Render(reset)
        local f = self.f
        local all = P:Book().list
        local base = { stars = f.stars, role = f.role, lvl60 = f.lvl60, search = f.search }
        local byClass, shown = {}, {}
        for _, e in ipairs(all) do
            if P:Passes(e, base) then
                if e.class then byClass[e.class] = (byClass[e.class] or 0) + 1 end
                if not f.class or e.class == f.class then shown[#shown + 1] = e end
            end
        end
        local p = prefs()
        P:Sort(shown, p.sort)
        self.list:SetItems(shown, not reset)
        self:UpdateChips(byClass)

        -- the summary line
        local isFiltered = filtered(f)
        if isFiltered then
            local bits = {}
            if f.role ~= "any" then bits[#bits + 1] = ROLE_PLURAL[f.role] end
            if f.class then bits[#bits + 1] = U.Plural(2, API.ClassName(f.class)):lower() end
            if f.stars ~= "any" then bits[#bits + 1] = STAR_WORDS[f.stars] end
            if f.lvl60 then bits[#bits + 1] = "60s" end
            if f.search ~= "" then bits[#bits + 1] = "\"" .. f.search .. "\"" end
            self.summary:SetText(("%d of %d %s: %s."):format(#shown, #all, U.Plural(#all, "pug"), concat(bits, ", ")))
        elseif #all > 0 then
            self.summary:SetText(("All %d %s, %s."):format(#all, U.Plural(#all, "pug"), SORT_BY[p.sort].says))
        else
            self.summary:SetText("")
        end
        self.clear:SetShown(isFiltered)

        -- waiting on you
        local asks = P:Asks()
        local ask = asks[#asks]
        local wt = self.waiting
        if ask then
            wt.ask = ask
            local n = #ask.pugs
            local more = #asks > 1 and T:Wrap("dim", ("   (+%d more)"):format(#asks - 1)) or ""
            wt.text:SetText(U.Color("Waiting on you", C.wowGold[1], C.wowGold[2], C.wowGold[3]) .. "   "
                .. ("%s, %d %s, %s"):format(ask.z or "Somewhere out there", n, U.Plural(n, "pug"), ago(ask.t)) .. more)
            wt:Show()
        else
            wt.ask = nil
            wt:Hide()
        end

        -- Pug finder: anyone at 3 stars or better (counted here, so typing doesn't read the group)
        local good = 0
        for _, e in ipairs(all) do
            if (e.n or 0) > 0 and e.kudos > e.pleb and e.half and e.half >= 3 and not e.noRing and not saidNoAt(e) then
                good = good + 1
            end
        end
        self.ringBtn.count = good
        self.ringBtn.none = good == 0
        self.ringBtn:SetActive(good > 0)

        -- the empty states
        self.emptyNone:SetShown(#all == 0)
        self.emptyMatch:SetShown(#all > 0 and #shown == 0)
        self.cols:Highlight(p.sort)
        self.sortDD:Refresh()
        self:Layout()
        if self.onSubtitle then self.onSubtitle(self:Subtitle()) end
    end

    function v:OnShow() end

    function v:OnHide()
        UI:CloseMenu()
        UI:HideTip()
    end

    v:SetScript("OnSizeChanged", function(self) GF:Safe("pugsui:layout", self.Layout, self) end)
    v:HookScript("OnHide", function(self) self:OnHide() end)
    view = v
    v:Layout()
    return v
end

--- How many asks are waiting (the tab's count and the sidebar badge).
function PU:Waiting()
    local n = 0
    for _, a in ipairs(P:Asks()) do
        if not a.test then n = n + 1 end
    end
    return n
end

-------------------------------------------------------------------------------
-- The rating card: "Rate your pugs"
-------------------------------------------------------------------------------
local prompt
local pending, retrying
local queued         -- a second ask that was waiting when a fight took the card down
local canRepresent -- forward: (ask) -> may a held card go up again

--- A tag chip on the card: a role or a word, on or off.
local function promptChip(parent, r, tag)
    local b = CreateFrame("Button", nil, parent)
    b:SetHeight(20)
    b.tag = tag
    local role = T.roles[tag.key]
    b.rgb = role and role.color or (tag.kind == "bad" and BAD) or GOOD
    b.bg = UI:Nine(b, "tag", "BACKGROUND")
    b.label = UI:Text(b, 11, "dim", "head")
    b.label:SetText(tag.text)
    local x = 8
    if role then
        b.icon = UI:Icon(b, 11, role.icon)
        b.icon:SetPoint("LEFT", 7, 0)
        x = 22
    end
    b.label:SetPoint("LEFT", x, 0)
    b:SetWidth(x + (b.label:GetStringWidth() or 30) + 8)
    function b:Paint()
        local c = self.rgb
        local full = not self.on and r.count >= 3
        self.bg:SetVertexColor(c[1], c[2], c[3], self.on and 0.9 or 0.3)
        if self.on then self.label:SetTextColor(1, 1, 1, 1) else UI:SetTextColor(self.label, "dim") end
        if self.icon then self.icon:SetVertexColor(self.on and 1 or c[1], self.on and 1 or c[2], self.on and 1 or c[3], 1) end
        self:SetAlpha(full and 0.4 or 1)
    end
    b:SetScript("OnClick", function(self)
        prompt.touched = true
        if self.on then
            self.on = false
        elseif r.count >= 3 then
            UI.Sound(857)
            return
        else
            if self.tag.kind == "role" then
                -- one role a vote
                for _, o in ipairs(r.chips) do
                    if o ~= self and o.tag.kind == "role" then o.on = false end
                end
            end
            self.on = true
        end
        UI.Sound(856)
        r:Recount()
    end)
    UI.AttachTip(b, function(self)
        if not self.on and r.count >= 3 then return "Three at most, role included. Take one off first." end
        return nil
    end)
    return b
end

local function promptRow(f, i)
    local r = CreateFrame("Frame", nil, f.body)
    r:SetHeight(44)
    r.index = i
    r.avatar = UI:Avatar(r, 32)
    r.avatar:SetPoint("TOPLEFT", 0, -4)
    r.name = UI:Text(r, 13, "text", "ui")
    r.name:SetPoint("TOPLEFT", r.avatar, "TOPRIGHT", 10, -1)
    r.sub = UI:Text(r, 11, "dim")
    r.sub:SetPoint("TOPLEFT", r.name, "BOTTOMLEFT", 0, -4)
    r.pleb = UI:Button(r, "Pleb", { width = 74, height = 24, icon = "skull", iconSize = 12, onClick = function() r:Pick(-1) end,
        tooltip = "They were a liability. Your name goes on it." })
    r.pleb:SetPoint("TOPRIGHT", r, "TOPRIGHT", 0, -6)
    r.kudos = UI:Button(r, "Kudos", { width = 80, height = 24, icon = "star_fill", iconSize = 12, onClick = function() r:Pick(1) end,
        tooltip = "Kudos. Your name goes on it." })
    r.kudos:SetPoint("RIGHT", r.pleb, "LEFT", -6, 0)
    r.rule = UI:Hairline(r, "bronze", 0.25, "none")
    r.rule:SetPoint("BOTTOMLEFT", 0, -4)
    r.rule:SetPoint("BOTTOMRIGHT", 0, -4)
    r.chips = {}
    r.count = 0
    r.pool = {}

    --- The chips for the vote it's got: every role, then the words that go with it.
    function r:Chips()
        for _, c in ipairs(self.chips) do c:Hide() end
        self.chips = {}
        if not self.vote then return end
        local kind = self.vote == 1 and "good" or "bad"
        for _, tag in ipairs(P:Tags()) do
            if tag.kind == "role" or tag.kind == kind then
                local c = self.pool[tag.bit]
                if not c then
                    c = promptChip(self, self, tag)
                    self.pool[tag.bit] = c
                end
                c:Show()
                self.chips[#self.chips + 1] = c
            end
        end
    end

    function r:Recount()
        local n = 0
        for _, c in ipairs(self.chips) do if c.on then n = n + 1 end end
        self.count = n
        for _, c in ipairs(self.chips) do c:Paint() end
    end

    function r:Pick(v)
        prompt.touched = true
        if self.vote == v then
            -- picked again: back to nothing picked
            self.vote = nil
            for _, c in pairs(self.pool) do c.on = false end
        else
            local first = self.vote == nil
            self.vote = v
            for _, c in pairs(self.pool) do
                -- a change of heart keeps the role; the words were for the other vote
                if first or c.tag.kind ~= "role" then c.on = false end
            end
            if first and self.guess then
                local c = self.pool[self.guess]
                if not c then
                    local info = P:TagInfo(self.guess)
                    if info then
                        c = promptChip(self, self, info)
                        self.pool[self.guess] = c
                    end
                end
                if c then c.on = true end
            end
        end
        self:Chips()
        self:Recount()
        self.kudos:SetStyle(self.vote == 1 and "primary" or "secondary")
        self.pleb:SetStyle(self.vote == -1 and "danger" or "secondary")
        prompt:Layout()
    end

    --- Flows the chips under the name; returns the height they take.
    function r:LayoutChips(width)
        if #self.chips == 0 then return 0 end
        local x0, x, y = 42, 42, 46
        for _, c in ipairs(self.chips) do
            local w = c:GetWidth()
            if x > x0 and x + w > width then
                x, y = x0, y + 24
            end
            c:ClearAllPoints()
            c:SetPoint("TOPLEFT", self, "TOPLEFT", x, -y)
            x = x + w + 4
        end
        return y + 20 - 44 + 6
    end

    function r:Mask()
        local bits = {}
        for _, c in ipairs(self.chips) do
            if c.on then bits[#bits + 1] = c.tag.bit end
        end
        local m = P:TagMask(unpack(bits))
        return m > 0 and m or nil
    end
    return r
end

local function closePrompt(how)
    local f = prompt
    if not f or not f:IsShown() then return end
    local ask = f.ask
    f.answered = true
    if ask then
        if how == "drop" then P:Drop(ask.id)
        elseif how == "later" then P:Later(ask.id) end
    end
    f.outro:Play()
end

--- The pugs on this ask that didn't fit on the card (they stay waiting on the Pugs tab).
-- By id, not by place: a rating from the tab or a menu takes someone out of ask.pugs and shifts the rest.
local function offCard(ask)
    local out = {}
    local list = type(ask) == "table" and type(ask.pugs) == "table" and ask.pugs or {}
    local f = prompt
    if f and f.ask == ask and f.rows then
        local onCard = {}
        for _, r in ipairs(f.rows) do
            if r:IsShown() and r.id then onCard[r.id] = true end
        end
        for _, id in ipairs(list) do
            if not onCard[id] then out[#out + 1] = id end
        end
        return out
    end
    for i = PROMPT_ROWS + 1, #list do out[#out + 1] = list[i] end
    return out
end

local function waitWords(n)
    return ("The other %d %s on the Pugs tab."):format(n, n == 1 and "waits" or "wait")
end

--- The "+N more" line under the rows: the ones not on the card, counted again whenever they change.
local function moreLine(f)
    local extra = f and f.ask and #offCard(f.ask) or 0
    if extra > 0 then
        f.more:SetText(("+%d more %s on the Pugs tab"):format(extra, extra == 1 and "waits" or "wait"))
        f.more:Show()
    else
        f.more:Hide()
    end
end

local function finish(goodBunch)
    local f = prompt
    local ask = f and f.ask
    if not ask then return end
    -- still catching up after login: the card stays up with its picks, nothing's lost
    if not ask.test and settling() then return refused(nil, "settling") end
    local votes, any = {}, 0
    for _, r in ipairs(f.rows) do
        if r:IsShown() and r.id then
            if r.vote then
                votes[r.id] = { v = r.vote, tg = r:Mask() }
                any = any + 1
            elseif goodBunch then
                votes[r.id] = { v = 1, tg = r.guess and P:TagMask(r.guess) or nil }
                any = any + 1
            end
        end
    end
    f.answered = true
    -- the ones that didn't fit on the card keep waiting: nobody's said a word about them here
    local keep = offCard(ask)
    local ok, rated, refusedList = P:Answer(ask.id, votes, #keep > 0 and keep or nil)
    f.outro:Play()
    if ask.test then
        toast(goodBunch and "Kudos all" or "Done", "Just a preview. Nothing's saved, nobody's rated.", "blue", "star_fill")
        return
    end
    if not ok then return refused(nil, "invalid") end
    local why
    for _, reason in pairs(refusedList or {}) do why = reason break end
    local waits = #keep > 0 and waitWords(#keep) or nil
    if (rated or 0) > 0 then
        toast(goodBunch and "Kudos all" or "Done", ("%d %s rated. Your name's on it."):format(rated, U.Plural(rated, "pug"))
            .. (waits and (" " .. waits) or ""), "green", "star_fill", { key = "pug-sorted" })
    elseif waits then
        toast(goodBunch and "Kudos all" or "Done", waits, "blue", "clock", { key = "pug-sorted" })
    end
    if why then refused(nil, why) end
end

local function buildPrompt()
    local f = UI:Window("GreenfieldsPugPrompt", { width = PROMPT_W, height = 300, title = "Rate your pugs",
        sub = "", icon = "star_fill", band = 50 })
    f:SetPoint("CENTER", UIParent, "CENTER", 0, 80)
    -- "Close" says what the head's X would, in words
    f.x = f.close
    f.x:Hide()
    f.nah = UI:Button(f.head, "Close", { style = "ghost", height = 22, onClick = function() closePrompt("later") end,
        tooltip = "Not now. It waits on the Pugs tab." })
    f.nah:SetPoint("RIGHT", -8, 0)
    f.close = f.nah
    f.title:SetPoint("TOPRIGHT", -74, -7)
    f.rows = {}
    for i = 1, PROMPT_ROWS do f.rows[i] = promptRow(f, i) end
    f.more = UI:Button(f.body, "", { style = "ghost", height = 20, size = 11, onClick = function()
        closePrompt("later")
        if UI.OpenMain then UI:OpenMain("roster", "pugs") end
    end, tooltip = function()
        local n = prompt and prompt.ask and #offCard(prompt.ask) or 0
        return ("Only four fit on the card. The other %d wait on the Pugs tab, whatever you pick here. "
            .. "Click any of them there to rate them."):format(n)
    end })

    -- the answers: links on the left, buttons on the right
    f.footRule = UI:Hairline(f, "bronze", 0.35, "none")
    f.footRule:SetPoint("BOTTOMLEFT", 12, 50)
    f.footRule:SetPoint("BOTTOMRIGHT", -12, 50)
    f.good = UI:Button(f, "Kudos all", { style = "primary", height = 28, minWidth = 110, onClick = function() finish(true) end,
        tooltip = function()
            local n = prompt and prompt.ask and #offCard(prompt.ask) or 0
            return "Kudos to everyone on this card you haven't picked, then done." .. (n > 0 and (" " .. waitWords(n)) or "")
        end })
    f.good:SetPoint("BOTTOMRIGHT", -14, 12)
    f.done = UI:Button(f, "Done", { style = "secondary", height = 28, minWidth = 84, onClick = function() finish(false) end,
        tooltip = function()
            local n = prompt and prompt.ask and #offCard(prompt.ask) or 0
            return "Save your picks. Anyone on the card you haven't picked is skipped." .. (n > 0 and (" " .. waitWords(n)) or "")
        end })
    f.done:SetPoint("RIGHT", f.good, "LEFT", -8, 0)
    f.later = UI:Button(f, "Later", { style = "ghost", height = 28, onClick = function() closePrompt("later") end,
        tooltip = "It waits on the Pugs tab for a day." })
    f.later:SetPoint("RIGHT", f.done, "LEFT", -6, 0)
    f.never = UI:Button(f, "Skip", { style = "ghost", height = 22, size = 11, onClick = function() closePrompt("drop") end,
        tooltip = "Skip this run. Nobody gets rated." })
    f.never:SetPoint("BOTTOMLEFT", 10, 15)
    f.quiet = UI:Button(f, "Not today", { style = "ghost", height = 22, size = 11, onClick = function()
        P:Quiet(86400)
        pending, queued = nil, nil      -- and nothing held back pops up behind it
        closePrompt("later")
        toast("Not today", "No more of these till tomorrow. These pugs wait on the Pugs tab.", "blue", "clock")
    end, tooltip = "No more of these till tomorrow." })
    f.quiet:SetPoint("LEFT", f.never, "RIGHT", 2, 0)

    function f:Layout()
        local width = self.body:GetWidth()
        if not width or width <= 0 then width = PROMPT_W - 20 end
        local y = 0
        local any = false
        local last
        for _, r in ipairs(self.rows) do
            if r:IsShown() then
                last = r
                r.rule:Show()
                local extra = r:LayoutChips(width)
                r:SetHeight(44 + extra)
                r:ClearAllPoints()
                r:SetPoint("TOPLEFT", self.body, "TOPLEFT", 0, -y)
                r:SetPoint("TOPRIGHT", self.body, "TOPRIGHT", 0, -y)
                r.name:SetWidth(max(60, width - 42 - 172))
                r.sub:SetWidth(max(60, width - 42 - 172))
                y = y + 44 + extra + 10
                if r.vote then any = true end
            end
        end
        if self.more:IsShown() then
            -- lined up with the names: the button pads its own words in by 12
            self.more:ClearAllPoints()
            self.more:SetPoint("TOPLEFT", self.body, "TOPLEFT", 30, -(y - 4))
            y = y + 22
        elseif last then
            -- the footer's rule is right below: two lines with nothing between them read as a mistake
            last.rule:Hide()
        end
        self.done:SetActive(any)
        -- head + body padding + rows + the footer
        self:SetHeight(4 + 50 + 8 + y + 58)
    end

    local out = f:CreateAnimationGroup()
    local fo = out:CreateAnimation("Alpha")
    fo:SetFromAlpha(1)
    fo:SetToAlpha(0)
    fo:SetDuration(0.3)
    out:SetScript("OnFinished", function() f:Hide(); f:SetAlpha(1) end)
    f.outro = out

    -- shut any other way (Escape): the ask keeps waiting, like Later
    f:SetScript("OnHide", function(self)
        self.token = (self.token or 0) + 1
        -- a fight took it down: it isn't a Later, and it comes back with its picks once it's over
        local held = self.combatHold
        self.combatHold = nil
        if self.ask and not self.answered and not self.ask.test and not held then P:Later(self.ask.id) end
        self.answered = true
        if held then return end
        if not pending and queued then pending, queued = queued, nil end
        if pending and not canRepresent(pending) then pending = nil end
        if pending then
            P.After(1, function()
                if pending and canRepresent(pending) then PU:Present(pending) else pending = nil end
            end)
        end
    end)
    return f
end

-- the 60 ceremony's frame only exists once it's played: no looking for it before then
local sixtyPlayed = false
GF:On("GF_SIXTY_CEREMONY", function() sixtyPlayed = true end)

--- Why an ask can't go up right now (nil: it can).
local function heldBy()
    if GF.gateShut then return "gate" end
    if API.InCombat() then return "combat" end
    if API.ChatLockdown() then return "lockdown" end
    if settling() then return "settling" end
    local six = sixtyPlayed and rawget(_G, "GreenfieldsSixty")
    if type(six) == "table" and six.IsShown and six:IsShown() then return "sixty" end
    local N = GF.Nemesis
    if N and N.PopupShowing and N:PopupShowing() then return "wanted" end
    if prompt and prompt:IsShown() and prompt.ask and not prompt.ask.test and not prompt.answered then return "busy" end
    return nil
end

local function stillWaiting(ask)
    if ask.test then return true end
    for _, a in ipairs(P:Asks()) do
        if a.id == ask.id then return true end
    end
    return false
end

--- A card held back (a fight, another popup, a second ask) only goes up again if its ask is still
-- waiting and nobody's said Not today or switched the asks off since.
canRepresent = function(ask)
    if type(ask) ~= "table" or not stillWaiting(ask) then return false end
    if ask.test then return true end
    if P:Quieted() then return false end
    local s = GF.db and GF.db.settings
    if type(s) == "table" and s.pugAsk == false then return false end
    return true
end

local function retryLater()
    if retrying then return end
    retrying = true
    P.After(RETRY, function()
        retrying = false
        local ask = pending
        if not ask then return end
        if not canRepresent(ask) then pending = nil return end
        PU:Present(ask)
    end)
end

--- Arms the fade: untouched for FADE_AFTER seconds (and the mouse off it), it goes; the ask waits.
local function fadeLater(f)
    f.token = (f.token or 0) + 1
    local token = f.token
    local function check()
        if f.token ~= token or not f:IsShown() or f.touched or f.outro:IsPlaying() then return end
        if f:IsMouseOver() then return P.After(1, check) end
        closePrompt("later")
    end
    P.After(FADE_AFTER, check)
end

local function show(ask)
    if not prompt then prompt = buildPrompt() end
    local f = prompt
    f.outro:Stop()
    f:SetAlpha(1)
    local resume = f.resumeId ~= nil and f.resumeId == ask.id and f.ask ~= nil and f.ask.id == ask.id
    f.resumeId = nil
    pending = nil
    if resume then
        -- back after a fight: the same card with the same picks
        f.answered = false
        f:Layout()
        f:Show()
        f:Raise()
        UI:FadeIn(f, 0.2)
        if not f.touched then fadeLater(f) end
        P.After(0, function() if f:IsShown() and f.ask and f.ask.id == ask.id then f:Layout() end end)
        return
    end
    f.ask, f.answered, f.touched = ask, false, false
    local where = ask.z or "Somewhere out there"
    f.sub:SetText(("%s, %s. %s"):format(where, runLength(ask.secs),
        ask.test and "Just a preview: nothing's saved." or "Your name goes on it."))
    local people = type(ask.people) == "table" and ask.people or {}
    for i, r in ipairs(f.rows) do
        local id = ask.pugs[i]
        if id then
            local p = people[id] or {}
            local e = P:Get(id)
            local full = p.n or (e and e.name) or id
            local class = p.c or (e and e.class)
            local level = p.l or (e and e.level)
            r.id = id
            r.vote = nil
            for _, c in pairs(r.pool) do c.on = false end
            r.avatar:SetClass(class)
            r.name:SetText(U.Color(full, U.ClassColorHex(class)))
            local bits = {}
            local lc = levelClass(level, class)
            if lc then bits[#bits + 1] = lc end
            if p.secs then bits[#bits + 1] = runLength(p.secs) .. " together" end
            r.sub:SetText(concat(bits, ", "))
            local guess = guessRole(class)
            r.guess = guess and P:TagInfo(guess) and P:TagInfo(guess).bit or nil
            r:Chips()
            r:Recount()
            r.kudos:SetStyle("secondary")
            r.pleb:SetStyle("secondary")
            r:Show()
        else
            r.id = nil
            r:Hide()
        end
    end
    moreLine(f)
    f:Layout()
    f:Show()
    f:Raise()
    UI:FadeIn(f, 0.2)
    UI.Sound(852)
    fadeLater(f)
    -- the body's width is only known once it's on screen
    P.After(0, function() if f:IsShown() and f.ask == ask then f:Layout() end end)
end

--- Present(ask[, {force}]) -> shown. Never in a fight, a lockdown, or over the 60 ceremony or a
-- Most Wanted poster: it looks again every few seconds. force (a click asked for it) skips that.
function PU:Present(ask, opts)
    if type(ask) ~= "table" or type(ask.pugs) ~= "table" or #ask.pugs == 0 then return false end
    opts = type(opts) == "table" and opts or {}
    if not opts.force and heldBy() then
        pending = ask
        retryLater()
        return false
    end
    GF:Safe("pugsui:prompt", show, ask)
    return prompt ~= nil and prompt:IsShown()
end

--- The card with made-up pugs (/gf pugs test, the empty tab's button). Nothing's saved.
function PU:ShowTest()
    return self:Present(P:TestAsk(), { force = true })
end

function PU:Prompt() return prompt end

-- a fight starting takes the card down (it's not a Later, and its picks keep); it's back after
GF:RegisterEvent("PLAYER_REGEN_DISABLED", function()
    local f = prompt
    if not (f and f:IsShown()) or f.answered or not f.ask then return end
    local ask = f.ask
    f.outro:Stop()
    if ask.test then
        f:Hide()
        f:SetAlpha(1)
        return
    end
    if pending and pending.id ~= ask.id then queued = pending end
    f.combatHold = true
    f.resumeId = ask.id
    pending = ask
    f:Hide()
    f:SetAlpha(1)
    retryLater()
end, "PugsUI")

-------------------------------------------------------------------------------
-- The Pug finder
-------------------------------------------------------------------------------
local panel

local function viewFilters()
    local f = view and view.f or {}
    return {
        role = (f.role and f.role ~= "any") and f.role or nil,
        search = (type(f.search) == "string" and f.search ~= "") and f.search or nil,
        class = f.class,
    }
end

--- The Pugs tab's filters the panel carries, in words: { "healers", "\"bazza\"" }
local function filterWords(vf)
    local bits = {}
    if vf.role then bits[#bits + 1] = ROLE_PLURAL[vf.role] or vf.role end
    if vf.class then bits[#bits + 1] = U.Plural(2, API.ClassName(vf.class) or vf.class):lower() end
    if vf.search then bits[#bits + 1] = "\"" .. vf.search .. "\"" end
    return bits
end

--- Can this one be whispered right now? -> ok, why ("gone" | "no" | "rung" | "out" | "here").
-- Asked again at every Send and every refresh: another officer's whisper, a no, or them joining the
-- group all land while the panel's up. "Unconfirmed" (unsure) can be: the officer ticks them again.
local function ringable(id)
    local e = P:Get(id)
    if not e then return false, "gone" end
    if e.noRing or saidNoAt(e) then return false, "no" end
    local st = P:RingStatus(id)
    if st == "bounced" then return false, "out" end
    if st ~= nil and st ~= "unsure" then return false, "rung" end
    if P:InMyGroup(id) then return false, "here" end
    return true
end

-- causes that pass on their own (they leave the group, they log back on): untick, but they come back
local PASSING = { here = true, out = true }

--- Can the officer tick this row right now? (this panel lets them, and they can be whispered)
local function tickNow(f, id)
    if not (f and f.canTick and f.canTick[id]) then return false end
    return (ringable(id)) and true or false
end

local SKIP_WORDS = { { "rung", "whispered already" }, { "out", "offline" }, { "no", "said no" }, { "here", "in your group" },
    { "gone", "not in the book" } }

local function skipLine(n, causes)
    local words = {}
    for _, w in ipairs(SKIP_WORDS) do
        if causes[w[1]] then words[#words + 1] = w[2] end
    end
    if #words == 0 then words[1] = "whispered already" end
    local said = #words > 1 and (concat(words, ", ", 1, #words - 1) .. " or " .. words[#words]) or words[1]
    return ("Skipped %d: %s."):format(n, said)
end

--- Unticks anyone who can't be whispered any more: for good after a no or someone's whisper, but only for
-- now when they're in my group or offline (they're tickable again once that passes).
local function prune(f)
    for _, e in ipairs(f.items or {}) do
        if f.canTick[e.id] then
            local ok, cause = ringable(e.id)
            if not ok then
                f.ticked[e.id] = nil
                if not PASSING[cause] then f.canTick[e.id] = nil end
            end
        end
    end
end

local function statusLine(st, d, e)
    local no = e and saidNoAt(e)
    local s = st and STATUS[st]
    if st == "unsure" then
        -- a no since beats it
        if not (e and (e.noRing or no)) then
            return U.Color("Unconfirmed.", WARN[1], WARN[2], WARN[3]) .. T:Wrap("dim", " It may not have sent.")
        end
        s = nil
    end
    if s then
        if st == "sent" and d and d.by and d.by ~= API.MyKey() then
            return T:Wrap("dim", "Sent by ") .. voterName(d.by) .. T:Wrap("dim", " " .. ago(d.t))
        end
        local c, label = s.color, s.text
        if st == "replied" and no then c, label = WARN, "Said no" end
        local txt = U.Color(label, c[1], c[2], c[3])
        if (st == "replied" or st == "keen") and d and d.text and d.text ~= "" then
            txt = txt .. T:Wrap("dim", ": \"" .. d.text .. "\"")
        end
        return txt
    end
    if e and e.noRing then return T:Wrap("faint", "Don't whisper") end
    if no then return U.Color("Said no", WARN[1], WARN[2], WARN[3]) .. T:Wrap("dim", " " .. ago(no)) end
    return ""
end

local function panelCreateRow(row)
    row.tick = CreateFrame("Button", nil, row)
    row.tick:SetSize(18, 18)
    row.tick:SetPoint("LEFT", 6, 0)
    row.tick.well = UI:Nine(row.tick, "inset", "BACKGROUND")
    row.tick.mark = UI:Icon(row.tick, 14, "check", "ARTWORK", "gold")
    row.tick.mark:SetPoint("CENTER")
    row.tick:RegisterForClicks("LeftButtonUp")
    function row.tick:GetChecked() return self.checked == true end
    row.tick:SetScript("OnClick", function(self)
        local e = row.item
        if not (e and panel and tickNow(panel, e.id)) then return end
        UI.Sound(856)
        panel.ticked[e.id] = not panel.ticked[e.id] or nil
        panel:Refresh()
    end)
    row.cls = UI:ClassIcon(row, 16)
    row.cls:SetPoint("LEFT", 32, 0)
    row.name = UI:Text(row, 12, "text", "ui")
    row.name:SetPoint("LEFT", 54, 0)
    row.warn = UI:Icon(row, 12, "warning", "ARTWORK", BAD)
    row.stars = starRow(row, 12, 1)
    row.seen = UI:Text(row, 11, "dim")
    row.status = UI:Text(row, 11, "dim")
    row.status:SetJustifyH("RIGHT")
end

local function panelUpdateRow(row, e)
    e = P:Get(e.id) or e     -- the list is frozen; what's said about them isn't
    local w = row:GetWidth() or 580
    local canTick = tickNow(panel, e.id)
    local on = panel.ticked[e.id] == true
    row.tick.checked = on
    row.tick.mark:SetShown(on)
    row.tick:SetAlpha(canTick and 1 or 0.35)
    row.cls:SetClass(e.class)
    row.name:SetText(nameOf(e))
    local nameW = fitText(row.name, 170 - (e.ninja and 16 or 0))
    row.warn:ClearAllPoints()
    row.warn:SetPoint("LEFT", row, "LEFT", 54 + nameW + 4, 0)
    row.warn:SetShown(e.ninja and true or false)
    row.stars:ClearAllPoints()
    row.stars:SetPoint("LEFT", row, "LEFT", 246, 0)
    row.stars:Set(e.half, e.oneWord)
    local st, d = P:RingStatus(e.id)
    local line = statusLine(st, d, e)
    -- "Unconfirmed" needs the room: it takes the Seen column too
    local wide = st == "unsure" and line ~= "" and not (e.noRing or saidNoAt(e))
    row.seen:ClearAllPoints()
    row.seen:SetPoint("LEFT", row, "LEFT", 322, 0)
    row.seen:SetWidth(96)
    row.seen:SetText((not wide and (e.seen and ("Seen " .. ago(e.seen)) or ((e.level and e.level < 60) and ("Level " .. e.level)))) or "")
    UI:SetTextColor(row.seen, (e.seen and U.Now() - e.seen < 3600) and GOOD or C.dim)
    row.status:ClearAllPoints()
    row.status:SetPoint("RIGHT", row, "LEFT", w - 8, 0)
    row.status:SetWidth(max(60, w - 8 - (wide and 322 or 424)))
    if line ~= "" then
        row.status:SetText(line)
    elseif e.ninja and canTick then
        row.status:SetText(U.Color(e.warn or "Ninja looter", BAD[1], BAD[2], BAD[3]) .. T:Wrap("dim", ", left unticked"))
    elseif not canTick and P:InMyGroup(e.id) then
        row.status:SetText(T:Wrap("faint", "In your group"))
    else
        row.status:SetText(canTick and "" or T:Wrap("faint", "not this time"))
    end
    row:SetAlpha(canTick and 1 or 0.8)
end

local function panelTip(row, e)
    e = P:Get(e.id) or e
    local lines = {}
    if (e.n or 0) > 0 then
        local tc = e.tier.color
        lines[#lines + 1] = { P:StarsText(e.half) .. " stars", U.Color(e.tier.text, tc[1], tc[2], tc[3]) }
        lines[#lines + 1] = { "Votes", P:CountsText(e) }
    end
    local lc = levelClass(e.level, e.class)
    if lc then lines[#lines + 1] = { lc, e.guild and ("<" .. e.guild .. ">") or "" } end
    if e.warn then lines[#lines + 1] = T:Wrap("red", "Tagged " .. e.warn .. ". Tick them yourself if you're sure.") end
    local st, d = P:RingStatus(e.id)
    if st then
        lines[#lines + 1] = { "Pug finder", statusLine(st, d, e) }
        if d and d.text and d.text ~= "" then lines[#lines + 1] = T:Wrap("dim", "\"" .. d.text .. "\"") end
        if st == "unsure" then
            lines[#lines + 1] = T:Wrap("dim", "The game never confirmed it, and they haven't answered. Tick them to try again if you like.")
        end
    end
    local no = saidNoAt(e)
    if e.noRing then
        lines[#lines + 1] = T:Wrap("yellow", "Don't whisper: they told us to stop, or an officer said so.")
    elseif no then
        lines[#lines + 1] = T:Wrap("yellow", "Said no " .. ago(no) .. ". Off the Pug finder for a week.")
    end
    lines[#lines + 1] = " "
    lines[#lines + 1] = T:Wrap("dim", "Click to tick or untick  \194\183  Right-click for more")
    UI:Tip(row, nameOf(e), lines, "ANCHOR_CURSOR")
end

local function panelMenu(e)
    e = P:Get(e.id) or e
    local id = e.id
    local items = { { text = nameOf(e), title = true } }
    items[#items + 1] = { text = "Mark as yes", icon = "check", func = function() P:MarkKeen(id) end }
    items[#items + 1] = { text = "Whisper", icon = "bubble", disabled = not e.name, func = function() UI:Whisper(e.name) end }
    items[#items + 1] = { text = "Invite", icon = "plus", disabled = not e.name, func = function() invite(e) end }
    if isOfficer() then
        items[#items + 1] = { separator = true }
        items[#items + 1] = { text = "Don't whisper", icon = "minus", disabled = e.noRing ~= nil, func = function()
            local ok, reason = P:NoRing(id)
            if not ok then return refused(e.name, reason) end
            if panel then
                panel.ticked[id], panel.canTick[id] = nil, nil
                panel:Refresh()
            end
        end }
        if P.RingAgain and (e.noRing or saidNoAt(e)) then
            items[#items + 1] = { text = "Allow whispers", icon = "bubble", func = function()
                if ringAgain(e) and panel then
                    if ringable(id) then panel.canTick[id], panel.ticked[id] = true, true end
                    panel:Refresh()
                end
            end }
        end
    end
    UI:OpenMenu(nil, items, { width = 170 })
end

--- The list, frozen the moment it opens (or the threshold changes): pugs who can be whispered first,
-- ticked unless they're tagged Ninja looter; the ones already whispered after them, to watch for replies.
local function freeze(f)
    local vf = viewFilters()
    local opts = { role = vf.role, search = vf.search, class = vf.class, min = f.min, lvl60 = f.lvl60, includeRung = true }
    local fresh, done = {}, {}
    for _, e in ipairs(P:RingCandidates(opts)) do
        if ringable(e.id) then fresh[#fresh + 1] = e else done[#done + 1] = e end
    end
    f.items, f.ticked, f.canTick = {}, {}, {}
    f.unsure = f.unsure or {}
    for _, e in ipairs(fresh) do
        f.items[#f.items + 1] = e
        f.canTick[e.id] = true
        -- unconfirmed last time: tickable, but it's the officer's call to go again
        local unsure = P:RingStatus(e.id) == "unsure"
        if unsure then f.unsure[e.id] = true end
        if not e.ninja and not unsure then f.ticked[e.id] = true end
    end
    for _, e in ipairs(done) do
        f.items[#f.items + 1] = e
        -- in my group or offline right now: tickable once that passes
        local _, cause = ringable(e.id)
        if PASSING[cause] then f.canTick[e.id] = true end
    end
    -- the tab's filters come along: say so
    local words = filterWords(vf)
    f.whoLabel:SetText(#words > 0 and ("Who gets it: " .. concat(words, ", ") .. " only") or "Who gets it")
    f.list:SetItems(f.items)
end

--- Why the list's empty, in words: the switches, the tab's filters, everyone's said no, or the ratings.
local function emptyCause(f)
    local vf = viewFilters()
    local hasF = (vf.role or vf.search or vf.class) and true or false
    local function count(o)
        o.min, o.includeRung = f.min, true
        return #P:RingCandidates(o)
    end
    if count({ lvl60 = false }) > 0 then
        local words = concat(filterWords(vf), ", ")
        if f.lvl60 and count({ lvl60 = false, role = vf.role, search = vf.search, class = vf.class }) > 0 then
            return "Nobody at 60 at this bar. Turn off 60s only to see the rest."
        elseif hasF and (not f.lvl60 or count({ lvl60 = true }) > 0) then
            return ("The Pugs tab's filters (%s) leave nobody. Clear them there, then open the Pug finder again."):format(words)
        end
        return ("Nobody at 60 gets past the Pugs tab's filters (%s). Turn off 60s only, or clear the filters."):format(words)
    end
    for _, e in ipairs(P:Book().list) do
        if (e.n or 0) > 0 and e.kudos > e.pleb and e.half and e.half >= f.min then
            return "Everyone at this bar has said no, been crossed off, or is in your group already."
        end
    end
    return "Nobody's rated that high yet. Try a lower bar, or rate more pugs."
end

local function keenIds()
    local out = {}
    for _, e in ipairs(P:Book().list) do
        if P:RingStatus(e.id) == "keen" then out[#out + 1] = e.id end
    end
    return out
end

local function batchLine(f)
    local b = f.batch
    if not b or #b.ids == 0 then return nil end
    local got, out = 0, 0
    for _, id in ipairs(b.ids) do
        local st = P:RingStatus(id)
        if st == "got" or st == "replied" or st == "keen" then got = got + 1
        elseif st == "bounced" then out = out + 1 end
    end
    local s = ("%d sent."):format(#b.ids)
    if got + out == 0 then return s end
    local bits = {}
    if got > 0 then bits[#bits + 1] = got .. " delivered" end
    if out > 0 then bits[#bits + 1] = out .. " offline" end
    return s .. " " .. concat(bits, ", ") .. (got + out < #b.ids and " so far." or ".")
end

--- "1 unconfirmed...": whispers the game never confirmed and nobody's answered. They stay
-- unticked; an echo or a reply that turns up late takes them off the count.
local function quietLine(f)
    local n = 0
    for id in pairs(f.unsure or {}) do
        local st = P:RingStatus(id)
        if st == "unsure" or (st == nil and P:Get(id)) then n = n + 1 else f.unsure[id] = nil end
    end
    if n == 0 then return nil end
    return ("%d unconfirmed. Tick them again to retry."):format(n)
end

local function buildPanel()
    local f = UI:Window("GreenfieldsRingPanel", { width = PANEL_W, height = PANEL_H, title = "Pug finder",
        sub = "Whisper top-rated pugs for raid night. Ratings never go in the message.", icon = "bubble" })
    f:SetPoint("CENTER", UIParent, "CENTER", 0, 40)
    f.x = f.close
    f.min, f.lvl60 = 3, true
    f.items, f.ticked, f.canTick = {}, {}, {}
    local body = f.body

    f.threshold = UI:Segmented(body, THRESHOLDS, function(key)
        f.min = key
        freeze(f)
        f:Refresh()
    end, { height = 24 })
    f.threshold:SetPoint("TOPLEFT", 0, 0)
    f.threshold:Select(3, true)
    f.lvl = UI:Toggle(body, "60s only", {
        get = function() return f.lvl60 end,
        set = function(on)
            f.lvl60 = on and true or false
            freeze(f)
            f:Refresh()
        end,
        tooltip = "Only pugs at 60 (the last time anyone saw).",
    })
    f.lvl:SetPoint("TOPRIGHT", 0, -1)

    f.msgLabel = UI:SectionLabel(body, "The message")
    f.msgLabel:SetPoint("TOPLEFT", 0, -38)
    f.msgLabel:SetPoint("TOPRIGHT", 0, -38)
    f.msg = UI:Input(body, { height = 28, max = 200 })
    f.msg:SetPoint("TOPLEFT", 0, -58)
    f.msg:SetPoint("TOPRIGHT", 0, -58)
    f.hint = UI:Text(body, 11, "faint")
    f.hint:SetPoint("TOPLEFT", 2, -92)
    f.hint:SetPoint("TOPRIGHT", -2, -92)
    f.hint:SetText("{first} turns into each one's first name. One line, 200 letters at most.")

    f.whoLabel = UI:SectionLabel(body, "Who gets it")
    f.whoLabel:SetPoint("TOPLEFT", 0, -116)
    f.whoLabel:SetPoint("TOPRIGHT", -120, -116)
    f.count = UI:Text(body, 11, "dim")
    f.count:SetPoint("TOPRIGHT", 0, -117)
    f.count:SetJustifyH("RIGHT")

    -- the footer: what happened (or why it can't), and the buttons
    f.send = UI:Button(f, "Send", { style = "primary", height = 28, minWidth = 120, onClick = function() PU:RingSend() end,
        tooltip = function()
            return { "Send", { ("Whispers up to %d now, all from this click. Click again for the next batch."):format(P.T.RING_BATCH) } }
        end })
    f.send:SetPoint("BOTTOMRIGHT", -14, 12)
    f.inviteKeen = UI:Button(f, "Invite who said yes", { style = "secondary", height = 28, onClick = function() PU:RingInvite() end,
        tooltip = "Invites everyone who said yes. Invites go, but nobody's in till they accept." })
    f.inviteKeen:SetPoint("RIGHT", f.send, "LEFT", -8, 0)
    f.raid = UI:Button(f, "Make it a raid", { style = "warn", height = 28, onClick = function()
        API.ConvertToRaid()
        f.result = "Asked for a raid. Click Invite again once it's converted."
        f.needRaid = false
        f:Refresh()
    end, tooltip = "Turns your party into a raid (you have to lead it)." })
    f.raid:SetPoint("RIGHT", f.inviteKeen, "LEFT", -8, 0)
    f.raid:Hide()
    f.close = UI:Button(f, "Close", { style = "ghost", height = 28, onClick = function() f:Hide() end })
    f.close:SetPoint("BOTTOMLEFT", 10, 12)
    f.footRule = UI:Hairline(f, "bronze", 0.35, "none")
    f.footRule:SetPoint("BOTTOMLEFT", 12, 50)
    f.footRule:SetPoint("BOTTOMRIGHT", -12, 50)
    f.noteIcon = UI:Icon(f, 14, "warning", "ARTWORK", "yellow")
    f.noteIcon:SetPoint("BOTTOMLEFT", 14, 60)
    f.note = UI:Para(f, 12, "text")
    f.note:SetPoint("BOTTOMLEFT", 34, 59)
    f.note:SetWidth(PANEL_W - 34 - 16)

    f.list = UI:List(body, {
        rowHeight = PANEL_ROW, spacing = 0,
        createRow = panelCreateRow, updateRow = panelUpdateRow,
        onEnter = panelTip,
        onClick = function(e, row, button)
            UI:HideTip()
            if button == "RightButton" then return panelMenu(e) end
            if tickNow(f, e.id) then
                UI.Sound(856)
                f.ticked[e.id] = not f.ticked[e.id] or nil
                f:Refresh()
            end
        end,
    })
    f.list:SetPoint("TOPLEFT", 0, -138)
    f.list:SetPoint("BOTTOMRIGHT", 0, 84)
    f.rows = f.list.rows
    f.empty = UI:Empty(f.list, "Nobody's rated that high yet. Try a lower bar, or rate more pugs.", "star", { width = 400 })
    f.empty:Hide()

    --- The ticked ones that can still be whispered, in list order.
    function f:Ticked()
        local out = {}
        for _, e in ipairs(self.items or {}) do
            if self.ticked[e.id] and ringable(e.id) then out[#out + 1] = e.id end
        end
        return out
    end

    function f:Refresh()
        prune(self)
        self.list:Refresh()
        local items = self.items or {}
        if #items == 0 then self.empty:SetText(emptyCause(self)) end
        self.empty:SetShown(#items == 0)
        local ticked = self:Ticked()
        local n = #ticked
        local tickable = 0
        for _, e in ipairs(items) do if tickNow(self, e.id) then tickable = tickable + 1 end end
        local batch = min(max(1, floor(tonumber(P.T.RING_BATCH) or 1)), n)
        self.count:SetText(("%d ticked of %d"):format(n, #items))
        local ok, reason = P:CanRing()
        if n == 0 then
            self.send:SetText("Send")
        elseif n > batch then
            self.send:SetText(("Send to %d (%d left)"):format(batch, n - batch))
        else
            self.send:SetText(("Send to %d"):format(batch))
        end
        self.send:SetActive(ok and n > 0)
        local keen = keenIds()
        self.keen = keen
        self.inviteKeen:SetText(#keen > 0 and ("Invite who said yes (%d)"):format(#keen) or "Invite who said yes")
        self.inviteKeen:SetActive(#keen > 0)
        self.raid:SetShown(self.needRaid and API.IsGroupLeader("player") and not API.InRaid() or false)
        -- what to say: why it can't send beats how the last lot went
        local note, warn
        if not ok then
            note, warn = why(reason), true
        else
            note = self.result or batchLine(self)
            if self.skipNote then note = (note and (note .. " ") or "") .. self.skipNote end
            local quiet = quietLine(self)
            if quiet then note = (note and (note .. " ") or "") .. quiet end
        end
        if not note then
            if n > 0 then
                note = ("Each whisper goes to their full name, %d a click."):format(batch)
            elseif #items == 0 then
                note = ""    -- the empty list already says why
            elseif tickable == 0 then
                note = "Nobody left to tick: they've been whispered lately, said no, or they're in your group."
            else
                note = "Tick who to whisper. Anyone already whispered shows how it went."
            end
        end
        self.note:SetText(note)
        self.noteIcon:SetShown(warn and true or false)
        self.note:ClearAllPoints()
        self.note:SetPoint("BOTTOMLEFT", warn and 34 or 14, 59)
        self.note:SetWidth(PANEL_W - (warn and 34 or 14) - 16)
        UI:SetTextColor(self.note, warn and "yellow" or "dim")
    end

    -- look again every few seconds while it's up: a fight ending or a zone change lifts the lockdown
    local function poll(token)
        if f.token ~= token or not f:IsShown() then return end
        f:Refresh()
        P.After(RETRY, function() poll(token) end)
    end
    f:SetScript("OnShow", function(self)
        self.token = (self.token or 0) + 1
        local token = self.token
        P.After(RETRY, function() poll(token) end)
    end)
    f:SetScript("OnHide", function(self)
        self.token = (self.token or 0) + 1
        UI:CloseMenu()
    end)
    return f
end

--- The Send click: the next lot of whispers, all from here. Anyone who can't be whispered any more
-- (whispered by someone else, said no, joined the group) is left out, here and in Pugs:Ring.
function PU:RingSend()
    local f = panel
    if not f then return end
    prune(f)
    local ids = f:Ticked()
    f.lastSent, f.skipNote = nil, nil
    local sent, reason, left, skipped = P:Ring(ids, f.msg:GetText())
    sent = tonumber(sent) or 0
    local leftSet, skipSet = {}, {}
    for _, id in ipairs(type(left) == "table" and left or {}) do leftSet[id] = true end
    for _, id in ipairs(type(skipped) == "table" and skipped or {}) do skipSet[id] = true end
    local gone, nSkip, causes = {}, 0, {}
    for _, id in ipairs(ids) do
        if skipSet[id] then
            local _, cause = ringable(id)
            f.ticked[id] = nil
            if not PASSING[cause] then f.canTick[id] = nil end
            nSkip = nSkip + 1
            causes[cause or "rung"] = true
        elseif not leftSet[id] then
            f.ticked[id], f.canTick[id] = nil, nil
            gone[#gone + 1] = id
        end
    end
    if nSkip > 0 then
        f.skipNote = skipLine(nSkip, causes)
        if reason == "none" then reason = nil end    -- the skip line says why
    end
    if sent > 0 then
        f.batch = { ids = f.lastSent or gone }
        f.result = nil
    end
    if reason then
        f.result = (sent > 0 and (batchLine(f) .. " ") or "") .. why(reason)
    elseif sent == 0 and nSkip > 0 then
        f.result = nil
    end
    f:Refresh()
    return sent, reason
end

--- Pugs.lua took some of the last lot back. "blocked" (or an older data side with no cause): the game
-- knocked them back, so they're ticked again. "quiet": no echo and no answer, so they might have gone:
-- tickable but left unticked, the officer's call.
local function undone(f, ids, cause)
    local back, n = {}, 0
    for _, id in ipairs(ids) do
        if type(id) == "string" and not back[id] then back[id], n = true, n + 1 end
    end
    if n == 0 then return end
    local quiet = cause == "quiet"
    local have, added = {}, false
    for _, e in ipairs(f.items or {}) do have[e.id] = true end
    f.unsure = f.unsure or {}
    for id in pairs(back) do
        if not have[id] then
            local e = P:Get(id)
            if e then
                f.items[#f.items + 1] = e
                have[id], added = true, true
            end
        end
        if have[id] then
            f.canTick[id] = true
            if quiet then
                f.ticked[id] = nil
                f.unsure[id] = true
            else
                f.ticked[id] = true
                f.unsure[id] = nil
            end
        end
    end
    if added then f.list:SetItems(f.items) end
    if f.batch then
        local keep = {}
        for _, id in ipairs(f.batch.ids) do
            if not back[id] then keep[#keep + 1] = id end
        end
        f.batch.ids = keep
    end
    -- the quiet ones get their own line (Refresh), and it stays while they're unsure
    if not quiet then f.result = ("%d didn't go through. One at a time from here."):format(n) end
    f:Refresh()
end

--- Invite who said yes: as many as there's room for, all from this click.
function PU:RingInvite()
    local f = panel
    if not f then return end
    local sent, reason, needRaid = P:InviteKeen(f.keen or keenIds())
    sent = tonumber(sent) or 0
    -- an older data side says "full" for a full raid and for solo too: neither can turn into a raid
    if reason == "full" then
        if API.InRaid() then reason, needRaid = "raidfull", false
        elseif not API.InGroup() then reason, needRaid = "solofull", false end
    end
    local s = sent > 0 and ("Invites sent to %d."):format(sent) or nil
    if reason then s = (s and (s .. " ") or "") .. why(reason) end
    f.result = s
    f.needRaid = needRaid and true or false
    f:Refresh()
    return sent, reason, needRaid
end

--- Opens the Pug finder, filtered the way the Pugs tab is. Already up: it comes to the front as
-- it is (the officer's message, ticks and how the last lot went all stay).
function PU:OpenRing()
    if GF.gateShut then return end
    if not panel then panel = buildPanel() end
    local f = panel
    if f:IsShown() then
        if #(f.items or {}) == 0 then freeze(f) end
        f:Raise()
        f:Refresh()
        return f
    end
    f.result, f.batch, f.needRaid, f.skipNote, f.unsure = nil, nil, false, nil, {}
    f.min, f.lvl60 = 3, true
    f.threshold:Select(3, true)
    f.lvl:SetChecked(true)
    local role = viewFilters().role
    f.msg:SetText(P:RingMessage({ role = role }))
    if f.msg.SetCursorPosition then f.msg:SetCursorPosition(0) end
    freeze(f)
    f:Show()
    f:Raise()
    UI:FadeIn(f, 0.15)
    f:Refresh()
    return f
end

function PU:Panel() return panel end

-------------------------------------------------------------------------------
-- Live updates and toasts
-------------------------------------------------------------------------------
local function refreshSoon()
    P.Soon("pugsui-refresh", 0.15, function()
        if view and view:IsVisible() then view:Render(false) end
        if panel and panel:IsShown() then panel:Refresh() end
        if prompt and prompt:IsShown() and prompt.ask and not prompt.answered then
            local had = prompt.more:IsShown()
            moreLine(prompt)
            if had ~= prompt.more:IsShown() then prompt:Layout() end
        end
    end)
end

GF:On("GF_PUGS_CHANGED", refreshSoon)

-- stamps from other officers, a no, a bounce, someone joining: the panel's Refresh unticks them
GF:On("GF_PUG_RING", function(id, status, detail, cause)
    if id == nil and status == "sent" and panel and type(detail) == "table" then panel.lastSent = detail end
    -- one I whispered is offline: tickable again once the bounce wears off (ringable says when)
    if type(id) == "string" and status == "bounced" and panel and panel.canTick then panel.canTick[id] = true end
    if id == nil and status == "undone" and type(detail) == "table" then
        if panel and panel:IsShown() then
            GF:Safe("pugsui:undone", undone, panel, detail, cause)
        elseif #detail > 0 and cause == "quiet" then
            toast("Unconfirmed", ("%d %s may not have sent. Tick them in the Pug finder to retry."):format(
                #detail, U.Plural(#detail, "whisper")), "yellow", "warning", { key = "pug-unsure" })
        elseif #detail > 0 then
            toast("Didn't go through", ("%d %s didn't send. They're back on the Pug finder."):format(#detail,
                U.Plural(#detail, "whisper")), "yellow", "warning", { key = "pug-undone" })
        end
    end
    refreshSoon()
end)

GF:On("GF_PUG_ASK", function(ask) PU:Present(ask) end)

GF:On("GF_PUG_RATED", function(e, v, source)
    if source == "ask" or source == "tags" or type(e) ~= "table" then return end
    local name = e.name or e.id or "them"
    local text = "Your name's on it."
    if (e.n or 0) > 0 and e.tier then text = ("%s stars now: %s."):format(P:StarsText(e.half), e.tier.text) end
    toast(v == 1 and ("Kudos to " .. name) or ("Pleb for " .. name), text, v == 1 and "green" or "red",
        v == 1 and "star_fill" or "skull", { key = "pug-rated-" .. tostring(e.id) })
end)

GF:On("GF_PUG_REFUSED", function(id, reason)
    local e = P:Get(id)
    refused(e and e.name or nil, reason)
end)

GF:On("GF_PUG_REPLIED", function(e, yes)
    if type(e) ~= "table" then return end
    local name = e.name or e.id or "A pug"
    local said = e.replied and e.replied.text
    if not said then
        local _, d = P:RingStatus(e.id)
        said = d and d.text
    end
    local quote = (said and said ~= "") and ("\"" .. said .. "\"") or "They answered."
    local cur = P:Get(e.id) or e
    local no = not yes and (saidNoAt(cur) or cur.noRing)
    toast(name .. ((yes and " said yes") or (no and " said no") or " replied"), quote .. (yes and "  Click to invite." or "  Click to open the Pug finder."),
        yes and "green" or "blue", "bubble", {
            force = true, duration = 12, key = "pug-reply-" .. tostring(e.id),
            onClick = function()
                if yes then invite(e) else PU:OpenRing() end
            end,
        })
end)

GF:On("GF_PUG_RING", function(id, kind)
    if id ~= nil or kind ~= "blocked" then return end
    if panel and panel:IsShown() then return end
    toast("Blocked", why("blocked"), "yellow", "warning", { key = "pug-blocked" })
end)
