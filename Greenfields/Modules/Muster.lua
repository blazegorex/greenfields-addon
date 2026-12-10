--[[ Greenfields - Modules/Muster.lua
     The roster as text, for the guild's raid sign-up site (Muster). An addon can't reach the
     internet, so somebody copies this out of the game and pastes it into the site's Guild page.
     The site then knows which characters are ours and which are pugs.

       GF.Muster:RosterText() -> text, read, total    or nil, "noguild" | "empty"
       GF.Muster:ShowRoster() -> shown                 the copy box, or a toast saying why not
       GF.Muster.FORMAT                                the format's version

     One thing a line, fields split by ";". Free text (the guild's name, a rank's, a full name) is
     always the last field on its line, so a ";" in one can't shift the rest:

       GREENFIELDS-ROSTER;1
       guild;<guild name>
       by;<who copied it>
       at;<server time, epoch seconds>
       rank;<index>;<rank name>
       char;<key>;<CLASSFILE>;<level>;<rank index>;<main's key, or nothing>;<name as the roster spells it>
       end;<char lines>;<how many the client says the guild has>

     <key> is the addon's player key (a first name on Forever). Notes, zones and who's online
     never go in. The site's reader is server/roster.ts over there: change the two together. ]]

local _, GF = ...
local API, U, UI = GF.API, GF.Util, GF.UI
local concat, sort, format = table.concat, table.sort, string.format
local type, ipairs, pairs, tostring = type, ipairs, pairs, tostring

local Muster = GF:NewModule("Muster")
GF.Muster = Muster
Muster.FORMAT = 1

-- one line each: line breaks and the game's colour codes have no business in a name
local function flat(s)
    s = U.StripCodes(type(s) == "string" and s or "")
    return U.Trim((s:gsub("%c", " ")))
end

-- a field that isn't the last on its line can't carry the separator
local function field(s)
    return (flat(s):gsub(";", ","))
end

-- GF.API has the rows it could read, not how many the guild has, and the gap is what says a copy
-- is short (offline residents hidden, or rows gone secret in a fight).
local function guildTotal()
    local f = rawget(_G, "GetNumGuildMembers")
    if type(f) ~= "function" then return nil end
    local ok, total = pcall(f)
    if not ok then return nil end
    return API.CleanNumber(total)
end

--- The roster as text. read = rows written, total = what the client says the guild has (never
-- under read). nil, "noguild" on a character with no guild; nil, "empty" before the game's
-- handed a roster over.
function Muster:RosterText()
    if API.NoGuild() then return nil, "noguild" end
    local R = GF.Roster
    local rows, seen, ranks = {}, {}, {}
    for _, m in ipairs(API.GuildMembers()) do
        local name = flat(m.name)
        -- a full name only ever belongs to one person, so the same one twice is one row read twice
        if m.key and name ~= "" and not seen[name] then
            seen[name] = true
            local main
            -- namesakes share a key, so whose main it'd be is anyone's guess: leave it out
            if R and not R:Clash(m.key) then
                local mainKey = R:MainOf(m.key)
                if mainKey and mainKey ~= m.key and not R:Clash(mainKey) and R:IsMember(mainKey) then main = mainKey end
            end
            local rank = type(m.rankIndex) == "number" and m.rankIndex ~= 99 and m.rankIndex or nil
            if rank and ranks[rank] == nil and flat(m.rankName) ~= "" then ranks[rank] = flat(m.rankName) end
            rows[#rows + 1] = {
                key = m.key, name = name, class = type(m.class) == "string" and m.class or "",
                level = type(m.level) == "number" and m.level or 0, rank = rank, main = main,
            }
        end
    end
    if #rows == 0 then return nil, "empty" end
    sort(rows, function(a, b)
        if a.key ~= b.key then return a.key < b.key end
        return a.name < b.name
    end)

    local gname = API.GuildInfo()
    local lines = {
        "GREENFIELDS-ROSTER;" .. Muster.FORMAT,
        "guild;" .. flat(gname),
        "by;" .. flat(API.MyKey()),
        "at;" .. tostring(API.ServerTime() or 0),
    }
    local order = {}
    for index in pairs(ranks) do order[#order + 1] = index end
    sort(order)
    for _, index in ipairs(order) do
        lines[#lines + 1] = format("rank;%d;%s", index, ranks[index])
    end
    for _, r in ipairs(rows) do
        lines[#lines + 1] = concat({
            "char", field(r.key), field(r.class), tostring(r.level), r.rank and tostring(r.rank) or "",
            r.main and field(r.main) or "", r.name,
        }, ";")
    end
    local total = guildTotal()
    if not total or total < #rows then total = #rows end
    lines[#lines + 1] = format("end;%d;%d", #rows, total)
    return concat(lines, "\n"), #rows, total
end

--- The copy box for it. A short copy says so, and what to do about it.
function Muster:ShowRoster()
    local text, read, total = self:RosterText()
    if not text then
        UI:Toast({
            title = "No roster to copy",
            text = read == "noguild" and "This one isn't in a guild."
                or "The game hasn't handed the roster over yet. Give it a few seconds and have another go.",
            icon = "export", style = "yellow", key = "muster-roster",
        })
        return false
    end
    local help
    if total > read then
        help = format("Only %d of %d residents could be read. In a fight or a raid? Try again outside. Otherwise tick Show Offline Members on the guild roster and copy it again.", read, total)
    else
        help = format("%d %s. Ctrl+C to copy, then paste it into the raid sign-up site: Guild page, Game roster. An officer over there has to do the pasting.",
            read, U.Plural(read, "resident"))
    end
    UI:CopyBox("Roster for the raid site", text, nil, help)
    return true
end

GF:RegisterSlash("muster", function() Muster:ShowRoster() end, "copy the guild roster for the raid sign-up site")
