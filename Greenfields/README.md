# Greenfields

The guild addon for **Greenfields** on WoW: Forever. Est. Mandurah, WA 6210.

Type `/gf` to open it, or click the green shield on the minimap.

Everything is shared between guildies who run the addon, so get the whole street to install it. Stats, professions and buff info only exist for people running Greenfields.

**Residents only.** From launch, Greenfields only runs for characters in the Greenfields guild. On any other character it stays quiet, and the window just says why. It opens by itself the moment that character joins, with nothing to reload.

---

## The pages

### The Street (home)
- What's on tonight, with your signup status and one-click Yeah / Maybe / Nah.
- Who wears the crowns right now.
- The latest gossip from the Watch, who's online, and a quick camp check for your group.

### Neighbourhood Watch
A guild news feed. It posts things like dings (10, 20 ... 60), epics looted, boss kills, titles changing hands, badges, new residents and 300 professions.

### Raid Nights
- **Officers:** create raids for Barrow Deeps (10), Hyjal Summit (20), Onyxia's Lair (40) or "Other". You can repeat them weekly.
- **Everyone:** sign up as **Yeah / Late / Maybe / Bench / Nah**, pick a role and character, and add a note.
- **Roster builder (officers):**
  - Click a signed-up player, then a group slot to place them.
  - **Auto-fill** balances roles for you.
  - A buff-coverage strip shows what that lineup will be missing.
- **Raid time:**
  - **Invite signed** invites everyone who said Yeah or Late.
  - **Apply groups** sorts the raid into your lineup.
  - **Post lineup** posts the groups to raid chat.
- You get reminders 30 and 5 minutes before raids you're signed up for.

### Soft Res
- The host (an officer or the raid lead) starts a session. Everyone reserves up to the limit, which defaults to 2.
- **Adding a reserve:** pick from loot the guild has seen drop, paste an item link or ID, or shift-click an item into the box.
- **Guildies without the addon:** whisper the host `!sr [item link]`.
- **Import / export:** softres.it-style CSV import and export.
- **+N:** how many weeks in a row someone has reserved the same item without winning it.
- **Loot time:**
  - In group loot you get a popup: "You SR'd [item] - smash NEED" or "X reserved [item]. Pass it."
  - The host gets a **Loot Desk**: announce, run SR / MS / OS rolls, see live rolls, award.

### Loot Log
Who got what, how (SR / MS / OS / roll) and from which boss, plus a **Fiend Watch** leaderboard.

### Roll Call (attendance)
- Recorded automatically when the guild raids. The raid leader's addon records; if the leader doesn't run it, an officer's does.
- Snapshots are taken every 5 minutes and after every boss.
- Tracks attendance %, streaks, late arrivals (15+ minutes after the start time) and flakes (said Yeah, never showed).
- Officers can mark bench players, who count as attended.
- CSV export.

### Hall of Fame (and Shame)
32 titles that change hands as the numbers move. The current leader wears the title, once they've got a small score on it (till then it reads up for grabs); check the "This week" tab too. Some highlights:

| Title | Awarded for |
|---|---|
| **Stands In Fire** | most raid deaths |
| **Loot Fiend** | biggest loot whore |
| **Mandurah Millionaire** / **Centrelink's Favourite** | richest / poorest. The screen only shows the order, never the amount, but the score it shares gives your gold away to within about double. You can opt out in Settings. |
| **Eshay Brah** | most PvP killing blows |
| **Gravity Tester** | deaths from falling |
| **Opening Act** | first to die on a wipe |
| **Durry Break Champion** | most time AFK |
| **Been Up Since Tuesday** | most jumps |
| **Ride Or Die** | best attendance |
| **Said Yeah, Meant Nah** | most flakes |
| **On The Gear** | potions and flasks drunk |

The rest include **Uber Eats Driver**, **Mummy's Boy**, **Absolutely Rotten**, **Blue Manna Crabber** and **Happy Camper**.

Most stats also have milestone badges, and the **Sixty Club** tab lists everyone who's hit 60, in order.

### Most Wanted
When an Alliance player kills one of us, Greenfields puts their face on the poles: a wanted poster with a mugshot that matches their race, class and sex, and a price on their head.
- **Points:** 1 a body, +1 for every different guildie they've done, +1 for every dog act (a kill on someone 10 or more levels under them).
- **Packs:** jumped by a few of them? Everyone who was on you gets a poster and a point for the body: anyone who had you targeted, was your target, or shows up hitting you in the death recap. Someone just walking past doesn't.
- **Put someone up by hand:** got mates on Alliance who've got it coming? **Put someone up** on the Most Wanted page (or `/gf wanted add Name`) opens a little form: **Use my target** fills in their name and face, or type the name (the one over their head) and pick their race, class and sex if you know them, plus what they're wanted for if you like. It's 1 point on their head, the guild's told, and whoever drops them collects it along with anything else they're wanted for. It isn't a body: it doesn't make them your nemesis or count as revenge. Ten of yours up at once (alts count as you), twenty a day, one per person a day; right-click the poster for **Take my poster down**. Picked wrong? Take it down within 15 minutes and put it straight back up. Guildies can't be put up.
- **It asks first:** when you're done over, the poster drops as a question. **Put them up**, or **Fair fight** if you started it. In a pack, click a face to leave them off. Ignore it and it waits at the top of the Most Wanted page. Untick "Ask before putting them up" in Settings to have them go straight up.
- **Snooze:** the Snooze button on the Most Wanted page (or on the question) gives you a break: your deaths ask nothing and wanted faces don't pop a sign. A kill on someone wanted still collects.
- **Battlegrounds and arenas:** Most Wanted sits them out. No posters, no collecting, no sightings.
- **Collecting:** whoever lands the killing blow takes every point since the last time they were sorted out. Revenge on someone who did you is worth 1 more, and anyone else who gets the honourable kill gets 1 for a hand in it. The poster gets stamped and stays up for a week.
- **The page:** Public Enemy No. 1's case file, every other poster on the wall, your nemesis, and the bounty hunters' board. Your resident file shows your points and your nemesis too.
- **In the world:** a poster drops when you're done over, a stamp slams down when you collect, and enemy tooltips show the price on their head. Switch any of it off in Settings.
- **Wanted nearby:** when a wanted face is about (or a guildie spots one in your zone), a small list comes up under the first road sign, one row each. Drag its red bar to move it.
  - **Click a name** to target them and put a raid mark on them: the skull for the first one about, then a cross, a square, a moon. A second click never takes it off. In a raid you need lead or assist for the mark; on your own only you see it.
  - **Right-click** for their poster.
  - **In a fight** the rows stay put: whoever's gone is greyed out until it's over. Someone who turns up mid-fight can be clicked once it's over (the game won't let an addon set up a click mid-fight).
  - Settings: "Sighting alerts" and "Raid-mark wanted players".
- **How it knows:** the game doesn't tell addons who killed you, so Greenfields watches the enemy players around you (nameplates, your target, who's got you targeted) and asks the death recap. It only names someone it has good reason to. If it gets it wrong, click **Wasn't them** on the poster, or right-click it on the page. Officers can tear a poster down for everyone.

### Level 60
Hitting 60 gets a ceremony. The screen goes dark, fireworks go up over the estuary, a fanfare plays and your 60 medal comes down.
- **Your climb:** time played, days on the road, quests handed in, deaths, jumps, a chart of every level from the day Greenfields started watching, where you came in on the street ("2nd in Greenfields to 60"), and your Most Wanted nemesis if you've got one.
- **Buttons:** **Tell the guild** puts a line in guild chat, **Frame it** takes a screenshot without the buttons, **Done** closes it (so does Esc). It never interrupts a fight: it waits until you're out of one, and a fight starting takes it down. `/gf sixty` plays it again any time.
- **Already 60?** If Greenfields saw you ding, you get the ceremony you missed, once, the next time you log in. If you were 60 before you installed it, you're still in the Sixty Club, without a date.
- **The street:** when a guildie hits 60, everyone online gets a banner across the top with fireworks, the first bars of the fanfare and a **Grats** button for guild chat.
- **Settings:** "The fanfare" (off: the game's own ding) and "Fireworks for a guildie's 60" (off: a normal sign).

### Residents
- The guild roster: mains and alts, who's online, rank, titles, attendance, professions, and who runs the addon.
- Click anyone to open their **resident file**: titles, badges, stats, roll call, trades, loot and the buffs they bring.
- **Officers:** the export button in the corner (or `/gf muster`) copies the roster for the guild's raid sign-up site. Paste it into the site's Guild page and it knows which sign-ups are ours and which are pugs. Names, classes, levels, ranks and whose alt is whose go in; notes, zones and who's online don't.

### Pugs (ratings and the Pug finder)
The **Pugs** tab on Residents is the guild's ratings for the pugs we group with.
- **Rating them:** after ten minutes or more in a group with a pug, a **Rate your pugs** card comes up when the group's done. Give each one **Kudos** or **Pleb**, and if you like their role and up to three tags (Knows the fights, Pumps, Brings consumes, Ninja looter, Overpulls, AFK mid-pull and so on). **Kudos all** gives kudos to everyone on the card you haven't picked, and **Done** saves your picks and skips the rest. **Later**, or just ignoring it, leaves it waiting on the tab; **Not today** stops the cards till tomorrow.
- **Stars:** everyone's votes add up to half stars and a tier: SuperPleb (1.5 stars or less), Pleb (2 to 2.5), OK (3), Good (3.5 to 4) and Great (4.5 and up). SuperPleb is kept for the ones to avoid: it takes plebs from at least two of us and next to no kudos. One vote per guildie (your alts count as you), and your name shows on your vote. Guildies can't be rated.
- **The tab:** search by name or guild, filter by stars, role, class or 60s only, and sort. Click a pug for Kudos, Pleb, tags, whisper, invite and who voted. A rated pug's stars also show on their tooltip out in the world.
- **Pug finder** (officers, or whoever's leading or assisting the group): pick a bar (3, 3.5 or 4.5 stars and up), check the message, and **Send** whispers the ticked ones, five a click. Each row then shows **Delivered**, **Offline**, **Unconfirmed** (it may not have sent; tick them for another go) or their reply. Replies like "yep inv" mark them as a yes, and **Invite who said yes** sends the invites; in a full party, **Make it a raid** converts it. The stars never go in the whisper, and anyone tagged Ninja looter starts unticked.
- **Nobody gets pestered:** a "no" keeps them off the Pug finder for a week and a "stop" for six months, for the whole guild. So does an officer's **Don't whisper**, and **Allow whispers** undoes either. Anyone whispered lately is left off for six hours, so two officers won't double up.
- **Officers** can clear a pug's ratings, or one guildie's votes, from the same click menu.
- **Settings:** "Ask me to rate pugs after a group", "Stars on pugs' tooltips", and "Kudos and Pleb on the right-click menu" (off until it's been tried in game).

### Tradies (professions)
- Search "who can make X?" across the whole guild and whisper them in one click.
- Also shows everyone's profession levels and transmute / Mooncloth cooldowns.
- Open each of your profession windows once so your recipes get shared.

### Buff Check
- Shows which raid buffs your group has and which it's missing.
- For each missing buff it works out **who should drop which camp object**, which campfire tier you need, and who should cook it.
  - Example: with one paladin, the paladin does Might and Wisdom, and someone with Fishing drops a Fish Bowl for Kings.
- **Ping** buttons pop a road sign on that person's screen telling them to get their object down.
- A live scan shows who is actually missing what. It only works out of combat, because Forever hides buffs from addons in combat.
- Camp objects can't go down inside instances, so set up camp at the raid entrance.

---

## Installing on Windows
1. Download [GreenfieldsSetup.msi](https://github.com/blazegorex/greenfields-addon/releases/latest/download/GreenfieldsSetup.msi). That link always gets the newest version.
2. Double-click it. It isn't signed, so Windows may say "Windows protected your PC": click **More info**, then **Run anyway**.
3. Click **Next**. It finds your WoW folder by itself; if it can't, click **Browse...** and pick the World of Warcraft folder (the one with `_forever_` inside it).
4. Leave **Also install the Greenfields Updater** and **Turn on auto updates** ticked if you want new versions to arrive by themselves. Click **Install**.

Close WoW first. If it says something's still got hold of Greenfields, close WoW and any Explorer windows showing the Greenfields folder, then click **Try again**.

To remove it: Settings > Apps > Greenfields > Uninstall. Your settings (in WoW's `WTF` folder) stay put.

## Updating
WoW won't let addons update themselves, so use the **Greenfields Updater**. The installer above can put it in your Start menu as **Update Greenfields**. Or get `GreenfieldsUpdater.zip` from the release page:

1. Unblock the zip: right-click > Properties > Unblock.
2. Unzip it somewhere permanent.
3. Double-click **Update Greenfields**. It finds WoW, downloads the latest release, checks it's genuine, and installs it.

**Turn On Auto Updates** keeps it current in the background: it checks at login and every 6 hours. **Turn Off Auto Updates** stops it. Running a newer `GreenfieldsSetup.msi` works too.

**On a Mac, or doing it by hand,** the updater won't help you, so:

1. Download [Greenfields.zip](https://github.com/blazegorex/greenfields-addon/releases/latest/download/Greenfields.zip). That link always gets the newest version.
2. Unzip it, and find the folder with `Greenfields.toc` directly inside it. Windows can put it one folder deeper than you'd think.
3. Drag that folder into `World of Warcraft/_forever_/Interface/AddOns`, replacing any old one.
4. Quit and reopen WoW.

Do the same again each time a new version comes out. `/gf install` gives you these links and a post to paste in Discord, for getting a mate set up.

In game, a yellow **UPDATE** pill and a toast appear when a guildie is running a newer version. After you update, restart WoW and you'll get a "What's new" popup.

## Slash commands
| Command | What it does |
|---|---|
| `/gf` | open / close |
| `/gf show <page>` | open a page (home, raids, softres, loot, attendance, fame, wanted, roster, tradies, buffs, feed, settings) |
| `/gf profile <name>` | open someone's resident file |
| `/gf main <name>` | mark this character as an alt of `<name>` (blank = this is a main) |
| `/gf sync` | force a data sync with guildies |
| `/gf muster` | copy the guild roster for the raid sign-up site |
| `/gf stats` | print your own stats |
| `/gf wanted` | open Most Wanted (`/gf wanted test` shows the poster you'd get, `/gf wanted pack` the one for a gank, `/gf wanted collect` the stamp, `/gf wanted nearby` the list of who's about) |
| `/gf wanted add [name]` | put someone up on the poles by hand: opens the form with the name filled in, or your target if it's an enemy player |
| `/gf wanted snooze [minutes]` | a break from Most Wanted, 60 minutes if you don't say; `/gf wanted wake` ends it |
| `/gf sixty` | play your level 60 ceremony again (`/gf sixty test` shows anyone a preview, `/gf sixty street` a guildie's banner) |
| `/gf pugs` | open the Pugs tab (`/gf pugs test` shows the rating card, `/gf pugs quiet` stops the cards till tomorrow) |
| `/gf pugs find` | open the Pug finder: whisper the top-rated pugs for raid night |
| `/gf doctor` | check what this game client supports (run this on launch day) |
| `/gf update` | is there a newer Greenfields, and how to get it |
| `/gf install` | the download links and a post to paste in Discord, for getting a mate set up |
| `/gf changelog` | what changed in each version |
| `/gf errors` | list any Lua errors the addon caught |
| `/gf report` | errors and details in one box to copy and paste to Spencer; they survive a /reload |
| `/gf mic` | posts one test line to your group and reads one /roll back |
| `/gf comm` | addon-message diagnostics |
| `/gf reset` | reset the window position |
| `/gf servo`, `/gf roast <name>`, `/gf yeahnah` | you'll see |

## Limits worth knowing
- **No damage, healing or fire-damage meters.** Forever blocks addons from reading the combat log, so "stands in fire" is measured by raid deaths.
- **Self-reported.** Stats, professions and buff abilities only exist for people running Greenfields.
- **Not yet verifiable:**
  - Master loot handover: the Loot Desk feature-detects it, and without it the desk announces and records instead.
  - Camp buffs inside raids.
  - Raid lockouts.
  These depend on Forever details that weren't public before launch. Run `/gf doctor` once raids open on Dec 9.
- **Secret values.** In combat and boss encounters the game hides some info from addons, such as names and buffs. Greenfields waits until combat ends rather than guessing.
