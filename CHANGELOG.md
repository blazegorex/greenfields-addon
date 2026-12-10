# Greenfields changelog

Add notes under **Unreleased** as you go; `tools/release.py` moves them under the new version. The in-game What's new shows the first 12 notes of a version, so merge rather than go over: the harness fails if you do.

## Unreleased

## 1.6.0 - 2026-12-10

- Residents: officers get an export button (or `/gf muster`) that copies the roster for the guild's raid sign-up site. Paste it into the site's Guild page and it can tell our sign-ups from the pugs'. Names, classes, levels, ranks and whose alt is whose go in. Notes, zones and who's online stay home.

## 1.5.1 - 2026-12-05

- Pugs: sharing a first name with someone else on the guild roster (usually one of your own alts) no longer stops you giving kudos or plebs. Your votes were never at risk of mixing with theirs.

## 1.5.0 - 2026-12-01

- New: Pugs, the guild's ratings for the pugs we group with. After ten minutes or more in a group with a pug, a card asks how they went: Kudos or Pleb, plus their role and up to three tags (Knows the fights, Brings consumes, Ninja looter, AFK mid-pull and the rest). Everyone's votes add up to a star rating: SuperPleb, Pleb, OK, Good or Great. SuperPleb is kept for the ones to avoid: it takes plebs from at least two of us and next to no kudos. Ignore the card and it waits for you.
- Residents has a Pugs tab: every pug we've rated, with their stars, tags, who voted what and where they were last seen. Search by name or guild, filter by stars, role, class or 60s only, and sort how you like. Mouse over a rated pug out in the world to see their stars.
- The Pug finder, for raid night: an officer, or whoever's leading or assisting the group, picks a bar (3, 3.5 or 4.5 stars and up) and whispers the ticked pugs, five a click, with a message you can change. The panel shows who it was delivered to, who's offline and who said yes, and Invite who said yes does the rest. The stars never go in the whisper, and anyone tagged Ninja looter is left unticked.
- Nobody gets pestered: a "no" keeps them off the Pug finder for a week, a "stop" or an officer's Don't whisper for six months, and two officers whispering at once won't double up. Guildies can't be rated. `/gf pugs test` shows you the card, `/gf pugs find` opens the Pug finder, and Settings has switches for the card and the tooltip line.
- Most Wanted: put someone up by hand. Got mates on Alliance who've got it coming? Hit Put someone up on the Most Wanted page (or `/gf wanted add Name`), use your target or type the name, pick their race, class and sex if you know them, and say what they're wanted for. It's one point on their head, and whoever drops them collects. Picked wrong, or changed your mind? Right-click the poster and take yours down.
- Every page sits in its own light now. The colours of its banner fall down the window in soft pools: purple under the pawn shop on Loot Log, firelight on Buff Check, that sick green on Settings. Panels near the top catch it and the sidebar gets a bit too. The pixel art's cleaner as well (the banners, crest and Hall of Fame pictures were being stretched unevenly), and your nemesis on Most Wanted keeps their write-up inside the box.

## 1.4.1 - 2026-11-15

- Wanted faces nearby are one small list now, not a road sign each: a pack of five used to fill the screen. The list sits under the first sign and drags anywhere by its red bar. Click a name to target them and put a raid mark on them: the skull for the first one about, then a cross, a square, a moon. Right-click for their poster. In a fight a click can't be set up for someone new, so they're clickable once it's over; until then the skull's your friend. `/gf wanted nearby` shows you one.
- Automatic updates check with no window now. The black box popping up every few hours had people thinking they'd been hacked. Already got auto updates on? It sorts itself out within a check or two.

## 1.4.0 - 2026-11-14

- Hitting 60 is a moment now. The screen goes dark, fireworks go up over the estuary, a fanfare plays and your 60 medal comes down. Then your climb: time played, days on the road, quests, deaths, jumps, a chart of every level, where you came in on the street, and whoever put you down the most on the way. Tell the guild, Frame it for a screenshot without the buttons, or Done. A fight takes it down; `/gf sixty` plays it again.
- Already 60? If Greenfields saw you ding, you get the ceremony you missed, once, the next time you log in.
- When a guildie hits 60, everyone online gets a banner across the top with fireworks, the first bars of the fanfare and a Grats button for guild chat. It waits until you're out of a fight. Settings has switches for the fanfare and the fireworks.
- The Hall of Fame has a Sixty Club tab: everyone who's made it, in order, with the date, days on the road and time played, and who's next through the door.

- Most Wanted asks first now. When you're done over, the poster drops as a question: Put them up, or Fair fight if you started it. Jumped by a pack? Click a face to leave them off. Ignore it and it waits on the Most Wanted page for you to answer later. Settings has "Ask before putting them up" if you'd rather they went straight up.
- Snooze: an hour off from the question, or 30 minutes to two hours from the Snooze button on the Most Wanted page. While it's snoozed your deaths ask nothing and wanted faces don't pop a sign, but a kill on someone wanted still collects. `/gf wanted snooze` and `/gf wanted wake` do it too.
- Most Wanted sits out battlegrounds and arenas entirely: no posters, no collecting, no sightings.

- Most Wanted: get jumped by a pack and they all go on the poles, not just whoever landed the blow. Everyone who had you targeted, was your target, or shows up hitting you in the death recap gets a poster and a point. Someone just walking past doesn't. The poster that drops shows the rest of the pack underneath. `/gf wanted pack` shows you one.

## 1.3.0 - 2026-11-13

- Most Wanted: when an Alliance player does one of us over, their mugshot goes up on every pole in Greenfields with a price on their head. There's a mugshot for every Alliance race, class and sex. A point a body, more for doing different locals and for dog acts on lowbies. Drop them and the points are yours; revenge is worth one more and a hand in the kill is worth one.
- The Most Wanted page has Public Enemy No. 1's case file, your nemesis and the bounty hunters' board, and your resident file shows your points and who's got your number.
- A poster drops when you're done over ("Wasn't them" takes it down if the addon got it wrong), a stamp slams on when you collect, enemy tooltips show the price on their head, and you get a sign when a wanted face is near you or a guildie spots one in your zone. Switch any of it off in Settings.
- The Watch has a Wanted tab, and a bounty collected pops a sign for the whole street.
- New Windows installer, GreenfieldsSetup.msi: it finds WoW by itself, installs Greenfields and the updater, and can turn auto updates on. No zips to unblock. `/gf install` hands it out first.
- The updater's "in use" message now says to close Explorer windows showing the Greenfields folder too.

## 1.2.1 - 2026-11-03

- Pixel-art street: every page banner, all 32 Hall of Fame portraits, the crest and the minimap button are redrawn as pixel art. The window, signs and menus stay as they were.
- Small touches: buttons and the sidebar light up and fade smoothly, Soft Res and Roll Call glow when they want you, saying Yeah gets a green burst, and crowns and boss kills go off in gold on their sign.
- The soft-res sign's item name is easier to read (an epic's purple was lost on the green), and the 25-deaths badge is now Graveyard Regular, so Frequent Flyer only means flight paths.

## 1.2.0 - 2026-11-02

- New look, after dark: a new painted night on every page and a new crest, and the art and the jokes moved closer to where we actually came from. Three titles got new names to match: Been Up Since Tuesday, Loot Fiend and On The Gear.
- Residents only: from the moment Forever goes live, Greenfields only runs for characters in the Greenfields guild. On any other character it stays quiet and the window says why. It opens by itself when you join, with nothing to reload. It also only listens to people who've been on the guild roster, and only hands guild data to people on it.
- The richest and poorest boards now share a much rougher score. The amount stays hidden on screen, and the score only gives your gold away to within about double. Same-band ties go by name.
- First login on a character prints three lines on what the addon needs from you: open your profession windows, set a main, and how the wealth boards work.
- Who's Home now lists people near your level first, then people in your zone. Right-click anyone on it for the full menu, including invite.
- New installs learn who has the addon within seconds, not half an hour: hello replies now reach people. Invites now go to the full name, and Invite the signed says invites are on the way, not that anyone's in.
- Opening the world map no longer counts as an emote, one death can't count twice, and the weekly boards turn over at the same moment for everyone: Wednesday midnight in Mandurah.
- Crown changes now go in the Watch without a sign, and a crown takes a small score to claim, so launch night doesn't hand them round for one jump. Parties under 60 aren't marked out of 100 any more, and buffs nobody can learn yet don't count as missing. Raids are graded as before.
- Two guildies with the same first name: the addon can't tell them apart, so that name gets no officer or GM rights, whispers or invites until one of them's gone. The GM gets told in chat and `/gf doctor` warns about it.
- New `/gf install`: the download links and a post to paste in Discord, for getting a mate set up. It works on any character, and the links always get the newest version. On a Mac, or don't want the updater? `/gf update` and the README now have steps for doing it by hand.
- New `/gf report`: errors now survive a /reload, and it puts them in a box with everything else Spencer needs, ready to copy and paste. `/gf doctor` no longer gives up halfway and answers more questions, and new `/gf mic` posts one test line to your group and reads one /roll back.
- Smaller things: jokes go through the whole pile before repeating, even across logins, and the Watch's loot, moving-in and moving-out reports have a few lines each. Roll call no longer sticks on "still loading" after being kicked and reinvited. The addon keeps working if Blizzard renames the client, and through the next small patch (1.60.2).

## 1.1.2 - 2026-10-22

- Sidebar back to the clean line icons (gold for the page you're on): the painted pictures were too loud for a menu. The painted art stays on the page banners, header, crest and Hall of Fame.

## 1.1.1 - 2026-10-22

- Bigger sidebar icons: the menu rows now grow to fill the sidebar (icons up to 34px, sharper textures), shrinking only when the window is small.
- Fixed the changelog / What's New box not fitting its text (it measured the text before the box had a width, so the words could spill out past the edges).

## 1.1.0 - 2026-10-22

- Painted art everywhere: a hand-painted banner for every page, a Mandurah-at-dusk header, 32 custom Hall of Fame/Shame title portraits (Stands In Fire, Durry Break Champion, the loot-raiding ibis and the rest), new sidebar icons, and the Greenfields crest on the window, minimap button and addon list.

## 1.0.4 - 2026-10-21

- Fixed "No player named ... is currently playing" spam in chat: Forever needs the full "Name Surname" to whisper someone, so the addon's whispers (sync, `!sr` replies, camp pings and the Whisper buttons) now use it, skip offline guildies, and quietly hide any bounce from the addon's own whispers.

## 1.0.3 - 2026-10-21

- Fixed guild syncing on WoW Forever: the guild roster names people with their surname ("Kaghul Doomskull") but addon messages don't ("Kaghul"), so guildies' professions, stats and profiles were being ignored.

## 1.0.2 - 2026-10-21

- /gf doctor now reports guild and sync details (how the game names addon senders, which guildies' data arrived or was ignored) to track down profession sync.

## 1.0.1 - 2026-10-21

- Built-in update checks: a yellow UPDATE pill and toast when a guildie runs a newer version, /gf update, and a "What's new" popup after updating.
- Wider sidebar so long page names no longer clip.
- Warcraft makeover: gold-framed window with ornate corners, leather and slate textures, Morpheus and Friz Quadrata fonts in game gold, gold-rimmed buttons, and real game icons in the sidebar.
- Hall of Fame titles now look like achievements: framed title art, a shine on hover, and gems on the titles you hold.
- Framed icons and bronze-rimmed panels across Buff Check, Tradies, Raid Nights, Roll Call, Soft Res and the Loot Desk.

## 1.0.0 - 2026-10-21

- First release. Welcome to the neighbourhood.
