# D&D (SRD 5.2.1) Live Playtest Report

**Date:** 2026-12-24  
**Version:** `v6.1.0` (`699a14aa`)  
**Model:** `deepseek/deepseek-flash` (default)  
**Rule set / World:** `dnd-srd-2024` (`SRD 5.2.1 (5E compatible)`) / `unwritten-world`  
**Source PDF tested:** `dist/D&D 2024 Eberron Forge of the Artificer.pdf` (54.7 MB, 114 pages, 340,850 chars)  
**Mode:** Live HTTP playthroughs on a throwaway SQLite database with four concurrent player accounts — zero source-code peeking, zero meta-knowledge, zero code changes.

---

## Campaigns Played

| ID | Campaign | Account | Source Doc | Setting Brief | Leveling / Options | Turns | Export Size |
|---|---|---|---|---|---|---|---|
| **C1** (`#4`) | *The Brass Apothecary of Sharn* | `brass@example.com` | Forge PDF (at `/campaigns/new`) | Sharn Lower Dura noir apothecary & thunderstorm | XP, Start Lv 3, Respec ON, Survival ON | 21 | 333 KB |
| **C2** (`#3`) | *The Sky-Ship Mutiny* | `skyship@example.com` | Forge PDF (via Settings `POST /documents`) | Mid-action sky-pirate airship boarding in glass desert | Milestone, Start Lv 3, Survival OFF, Inventory ON | 16 | 282 KB |
| **C3** (`#1`) | *Unwritten World #1* | `wilds@example.com` | None (pure SRD 5.2.1) | **Blank** (pure AI worldgen) | XP, Start Lv 1, Respec ON, Survival ON | 19 | 168 KB |
| **C4** (`#2`) | *The Sunken Choir* | `choir@example.com` | None (pure SRD 5.2.1) | Flooded gothic cathedral town, silence tax, drowned choir | Milestone, Start Lv 1, Respec ON, Survival ON | 16 | 160 KB |

**Total:** 72+ live turns across 4 concurrent campaigns, 2 full PDF indexing runs (simultaneous), 4 starting hirelings, 1 mid-campaign respec, 2 character/reply edits, multiple multi-round encounters, short/long rests, shopping, travel, and zstd exports. **Zero HTTP 500s on web routes.**

---

## Cross-Campaign Top Issues (Executive Summary)

1. **Every NPC saving throw applies a `-10` modifier** across all 4 campaigns and every stat (DEX, WIS, STR).
2. **`find` tool crashes with `AttributeError: 'WorldObject' object has no attribute 'location'`** (`services/find.py:153`) — hit twice live (C1, C2).
3. **PDF indexing hides import failures behind `failed_options: 0`** — server logs recorded 11 import failures on C1 and 3 on C2 while `/documents/status` reported `failed_options: 0`.
4. **Non-deterministic, broken Artificer/Eberron PDF extraction** — C2 got **1 Level 1 spell slot instead of 3** (blocking `Grease`) and Lv 5/19 features at Lv 3; both C1 & C2 produced hollow House backgrounds (`lyrandar`, `orien`, `sivis`), missing feats/gear grants, duplicate `-2` Dragonmark feats, and missing Artificer spells (`Mending`, `Thorn Whip`, non-SRD Eberron spells).
5. **Single player `1d20` roll reused across multiple checks/attacks in the same batch** — hit in C1 (`Action Surge`: two Javelin nat 20s), C3 (two checks both `6`, then Perception+Survival both `20`), and C4 (Investigation+Perception both `17`).
6. **`Fire Bolt` damage dice wrong at Level 3** — C2 rolled `4d10` on a crit instead of `2d10`; C1 rolled `2d10` on a **non-crit** (modified total `20`, not nat `20`).
7. **Advantage silently downgraded to a single `1d20`** — hit 4× in C1 (`Faerie Fire` + Champion `Remarkable Athlete`) and 3× in C2.
8. **4.6–6.6 MB inline HTML payloads on every campaign page load** (entire compendium embedded inline via `data-compendium-text`).
9. **137–147 raw `"The GM defines custom ..."` lines flood the visible transcript** at the start of PDF-backed campaigns (C1, C2).
10. **Combat & spell state bugs**: `Arcane Recovery` spent without restoring a slot (C4), `Shield of Faith` didn't raise AC or show concentration (C4), `Faerie Fire` failed to attach (C3), negative `Graze` damage (`-2`, C2), `Bardic Inspiration` started at `1/4` instead of `4/4` (C3), typing `"end my turn"` deadlocked combat (C3), pending player message silently dropped with HTTP 200 (C2), and `respec` left all Level 1 spells `unprepared` (C4).

---

## 1. Blocking & Severe Bugs

| # | Area | Campaigns | Issue & Evidence |
|---|---|---|---|
| **S1** | Rules / Engine | **C1, C2, C3, C4** | **NPC saving throws always apply `-10` modifier.** Observed across DEX, WIS, and STR regardless of actual stats/initiative:<br>• C1 (T10): `Grey-Coat rolls 17 on a DEX save of 14 and fails` (hidden log: `17 - 10 = 7 against DC 14`).<br>• C3 (T6): Kell DEX `4 - 10 = -6 vs DC 14`; Tebb DEX `17 - 10 = 7 vs DC 14`. (T11): Kell WIS `1 - 10 = -9 vs DC 14`. (T15): Kell WIS `3 - 10 = -7 vs DC 14`. (T16): Tebb STR `14 - 10 = 4 vs DC 14` (exact tie failed!).<br>• C4 (T13): Brother Ammon Vell (Initiative `-1`) DEX `16 - 10 = 6 against DC 14 (failure)`. |
| **S2** | Engine Crash | **C1, C2** | **`find` tool raises `AttributeError` in server logs.** Hit at `01:38:49` (C2) and `02:11:06` (C1):<br>`File "src/cygnusloom/services/find.py", line 153, in _rows`: `_row("object", entity.ref, entity.name or entity.contents, contents=entity.contents, at=entity.location)` → `AttributeError: 'WorldObject' object has no attribute 'location'`. |
| **S3** | Doc Indexing | **C1, C2** | **`/documents/status` reports `failed_options: 0` when imports actually failed.** Server logs emitted `WARNING cygnusloom.services.document_options`:<br>• C1 (doc 1): **11 failures** — `doc-artificer` (`unknown feature 'doc-feature-spell-storing-item-2'`), `doc-background-deneith-heir` (`unknown feature 'doc-feat-mark-of-sentinel-3'`), and **9 Greater Mark feats** (`pick 'asi' a pattern is longer than 'count'`).<br>• C2 (doc 2): **3 failures** — `doc-class-artificer` (`unknown feature 'doc-feature-artificer-subclass-2'`), `doc-feature-armor-model` (`an option pick needs a 'table'`), `doc-species-shifter` (`unknown feature 'doc-feature-shifter-darkvision'`). |
| **S4** | Rules / Extraction | **C2** | **Artificer Level 3 only got `1` Level 1 spell slot instead of `3`.** Statblock showed `Level 1: 1 slot` (`0` after `Faerie Fire`). Even after the GM agreed in OOC (*"Three first-level slots, not one"*), the engine refused `Grease` on T13 (`"Vexira's sheet shows Level 1 Spell Slots 0 of 1 — the engine refused Grease"`). *(C1's extraction got the correct 3 slots.)* |
| **S5** | Rules / Extraction | **C1, C2** | **3 Eberron House backgrounds extracted as hollow shells (`data-feature-grants='[]'`).** `doc-background-lyrandar-heir`, `doc-background-orien-heir`, and `doc-background-sivis-heir` lacked ASI selects, skills, starting equipment grants, and Dragonmark feats (`Mark of Storm`, `Passage`, `Scribing`). In C2, Vexira received **no** background skills, tools, ASI, feat, or starting gear. |
| **S6** | Rules / Extraction | **C2** | **Wrong level gating on extracted Artificer features.** Vexira (Artillerist 3) had passive **`Epic Boon`** (Lv 19) and **`Arcane Firearm`** (Lv 5) at Level 3, while `Artillerist Spells` (`Shield`, `Thunderwave`) were missing and `Eldritch Cannon` was absent from Actions. |
| **S7** | Rules / Engine | **C1, C3, C4** | **Single player `1d20` roll reused across chained checks / attacks.**<br>• C1 (T9, `Action Surge`): Rivet's single pending `1d20` (`20`) was reused for **both** Javelin throws, causing two crits (`[3,5]+2=10` and `[2,4]+2=8`).<br>• C3 (T17): Foraging and beacon-edge checks both used `1d20 5 +1 Wisdom = 6`. (T18): Aldous rolled `1d20 20` on Perception **and** reused `1d20 20 (the player's roll)` on Survival.<br>• C4 (T1): Single `kind=roll` (`17`) applied verbatim to both Investigation (`17+2+3=22`) and Perception (`17+2+1=20`). *(Separate-actor batches in C4 T11/T16 correctly prompted separately.)* |
| **S8** | Rules / Engine | **C4** | **`Arcane Recovery` spent its use without restoring a spell slot.** T8 logged `Vespera Noll's Arcane Recovery goes from 1 to 0` and narrated returning one 1st-level slot, but her sheet remained `Level 1 0 slots`. |
| **S9** | Rules / Engine | **C4** | **`Shield of Faith` failed to update AC or show caster concentration.** T6 spent Bramwell's slot (`2 -> 1`) and logged `Bramwell Holt concentrates on Shield of Faith` (`cast_spell` called 3×), yet Vespera stayed `Armor Class 11` (should be `13`) and Bramwell had no `Concentrating Shield of Faith` chip. |
| **S10** | Rules / Engine | **C4** | **Mid-campaign `respec` leaves all Level 1 spells `unprepared`.** After Wizard/Sage → Warlock/Acolyte respec, Vespera's sheet showed `Healing Word unprepared`, `Hellish Rebuke unprepared`, `Hex unprepared` and quick actions showed only cantrips until the GM manually ran `prepare_spells` on T12 (`Healing Word` remained unprepared). |
| **S11** | Combat Flow | **C2** | **Player message silently dropped when an NPC turn is pending.** Sending C2 T14 via `POST /campaigns/3/messages/stream` while `Start Pim Nackle's turn` was pending returned `HTTP 200` with no story entry and no error. |
| **S12** | Combat Flow | **C3** | **Typing `"end my turn"` in chat deadlocks encounter tracker.** On T8–T10, the GM narrated 3 rounds as if Kell acted and Aldous was up next while the tracker stayed frozen on Vespera (`hireling_attack` in T9 and `player_attack` in T10 failed silently until `POST /campaigns/1/encounter/turn/end` was called). |
| **S13** | Performance | **C1, C2, C3, C4** | **Massive 4.6–6.6 MB HTML payloads on every campaign page load.** The entire compendium is embedded inline:<br>• C1: `6.00 MB` pre-index → `6.60 MB` post-index; play `5.12–5.35 MB` (`2,670` `data-compendium-text` attrs = `2.03 MB`).<br>• C2: setup `6.57 MB`, lobby `4.88 MB`, play `5.16 MB` (`4.85 MB` is `view-compendium` with 2,664 entries).<br>• C3: `4.6–6.0 MB` (`section-abilities` 1.35 MB, `section-items` 1.51 MB, `section-bestiary` 0.86 MB).<br>• C4: pre-start `4.63 MB`, `?party=add` `5.99 MB`, post-start `4.81 MB`, `?respec=` `6.00 MB`. |
| **S14** | UI / UX | **C1, C2** | **Raw custom-feature log spam before opening narration.** C1 dumped **147** `"The GM defines custom feature doc-feature-..."` lines and C2 dumped **137** `"The GM defines custom ..."` lines into the visible player transcript at start. |

---

## 2. Rules & Engine Bugs

### Character Creation, Feats, Spells & Kits
- **Sage `Magic Initiate` is not locked server-side (C4):** Radio button only sets client-side `data-feature-choice-defaults='{"feat-magic-initiate": {"list": ["wizard"]}}'` (no `disabled`/`readonly` on `<select>`). Submitting `template-background=sage` with `list=cleric` and `Fire Bolt` returned `HTTP 400` saying `"'Fire Bolt' is not on the chosen spell list for 'Magic Initiate'"` — validating against the **submitted** `cleric` list instead of enforcing Sage's `wizard` list. Also, the Magic Initiate cantrip `<select>` lists all 27 cantrips including Warlock-only `spell-eldritch-blast`, and the static `<select>` in C3 listed all 57 level-1 spells across all classes.
- **`Magic Initiate` spell counts against class prepared limit (C3, C4):**
  - C3: `Bless` counted against Bard's 4 prepared spells, leaving `Faerie Fire` unprepared; preparing `Faerie Fire` mid-combat left `Bless` unprepared.
  - C4: Vespera (Wizard 1) had 3 Wizard + 1 MI = 4 prepared (`Shield`, `Sleep`, `Thunderwave` unprepared); Bramwell (Cleric 1) had 3 Cleric + 1 MI = 4 prepared (`Guiding Bolt` unprepared). SRD 5.2.1 keeps MI's spell always prepared separately.
- **Infinite stat reroll farming on GET (C1, C3, C4):** Re-fetching `GET /campaigns/{id}`, `?party=add`, or `?respec=...` silently rolls a brand-new stat array every time (e.g., C4 respec jumped from `{10,6,15,12,16,12}` to `{11,18,11,14,13,11}`; C1 `?party=add` dropped Rivet from `18/14/14/11/10/9` to `14/14/13/10/9/9`).
- **`Bardic Inspiration` initialized to `1` instead of CHA mod `4` (C3):** Action tray showed `1/4`; T8 spent `1 -> 0`; T19 Long Rest correctly restored `0 -> 4`.
- **Missing `Thaumaturgy` cantrip on Tiefling (C3):** Vespera had `Tiefling: Otherworldly Presence` passive feature, but cantrips listed only `Fire Bolt, Guidance, Minor Illusion, Sacred Flame, Vicious Mockery`.
- **`Alert` feat missing `+2` PB on Initiative (C3):** Aldous rolled `1d20 10 +1 Initiative = 11` instead of `+3 = 13`.
- **Fighter Kit A granted `8` Javelins (`8 slots`) instead of `4` (C1, C2, C3):** Immediately filled `20/30` inventory slots at creation.
- **Identical items consume separate inventory slots (C2):** 8 Javelins counted as 8 separate slots. Inventory cap is also fixed at `30 slots` regardless of STR (`STR 4` Vespera vs `STR 18` Aldous in C3).
- **`Cannith Heir` grant loss (C1):** Advertised `Artisan's Tools, Crowbar, Fine Clothes, 2 Pouches, 17 GP`; granted only `Crowbar`, `1 Pouch`, `170 silver`.
- **Respec leftover background tool (C4):** `Calligrapher's Supplies Tool` remained in pack after `Sage -> Acolyte` respec.
- **`Eldritch Invocation Picks 1` shown as a resource pool (C4)** instead of a Warlock creation/respec pick.
- **Starting gold silently converted to silver (C1, C2, C3, C4):** E.g., `270 Silver Pieces`, `180 Silver Pieces`, log text `"gains 80 silver from starting silver"`.
- **Milestone mode leaks XP awards on starting hirelings (C2, C4):** C2 logged `"Barnaby Coalbeard's Experience goes from 0 to 900 (starting at level 3)."`; C1's advancement UI claims hirelings *"do not earn experience of their own"* yet logged `Rivet's Experience goes from 0 to 900`.

### Combat, Dice & Conditions
- **`Fire Bolt` damage dice wrong at Level 3 (C1, C2):**
  - C2 (T2b): Crit `Fire Bolt` (`20+4=24`) rolled **`4d10` = 20** (`"2d10 doubled for the natural 20"`) instead of `2d10`.
  - C1 (T12): **Non-crit** `Fire Bolt` (modified total `14+6=20`, not nat 20) rolled **`2d10: 1, 1 = 2`** instead of `1d10`.
- **Negative `Graze` mastery damage (C2, T14a):** `Barnaby Coalbeard's Greatsword misses Captain Ilsa Vantreight (1d20 10 +2 Proficiency Bonus -2 Strength = 10 vs AC 15). Graze still deals -2 harm.` (STR modifier not clamped to `>= 0`).
- **Advantage silently ignored / single d20 rolled (C1, C2):**
  - C1: Prompts requested Advantage from `Faerie Fire` on T11 (`Greatsword`), T12 (`Fire Bolt`), T14 (`Fire Bolt`) and Champion `Remarkable Athlete` Initiative (T6), yet buttons issued `Roll 1d20` and rolled a single die.
  - C2: T2b `Fire Bolt`, T7 Pim axe, and T9 Force Ballista (`"roll two d20s if possible"`) each showed only one d20.
- **Pending roll prompt target mismatch (C2, T9):** Prompt asked for **Force Ballista**, but clicking `Roll 1d20` resolved **`Fire Bolt`** instead.
- **`Eldritch Cannon` action economy wrong (C2, T2b):** Conjuring the Tiny Force Ballista (an Action) was allowed as a Bonus Action alongside `Fire Bolt`; on T13 Force Ballista spent a bonus action with no roll; on T9 its kill didn't apply the 5 ft push.
- **Dead vs. Unconscious contradiction (C4, T15):** Logged `Brother Ammon Vell is dead.` → immediately `gains the condition unconscious` → note said `"lies unconscious ... (0 HP)"`.
- **`Faerie Fire` condition failed to attach silently (C3, T6):** Neither Aldous's OA (T12) nor Greatsword (T13) got Advantage.
- **Missing `Faerie Fire` save logs (C2).**
- **`blinded` condition persisted past `"end of his next turn"` (C3, T14).**
- **Out-of-reach grapple allowed (C3, T16):** Aldous grappled Tebb from `(7,5)` to `(6,3)` (10 ft diagonal, outside 5 ft reach).
- **`cast_spell` blocked `Vicious Mockery` (action spent) yet GM still ran `roll_save` (C3, T11).**
- **Wrong modifier on generic hireling roll (C4, T2):** Rolled `1d20+2: 7 = 9` for Bramwell listening/watching Cissa, ignoring WIS 18 (`+4`) / Insight (`+6`).
- **`Help` action applied `helped` to enemy and expired too early (C4):** Bramwell applied `helped` to `Brother Ammon Vell` (`"giving an opening"`), which expired at Round 2 start before Vespera could attack.
- **Out-of-turn enemy movement & missing OA (C1, C2):**
  - C2 (T2a): GM moved all 3 enemies during Pim's turn; (T12c) Pim moved away from Vantreight without Disengage or OA.
  - C1 (T6–T7): Grey-Coat moved narratively in T6 *before* her turn button ran in T7 (effective double move); in T17 she rolled `Athletics 16` while spending her action on `Ready`.
- **Tiny/odd NPC statblocks (C2, C4):**
  - C4: Named crypt boss `The Lampman` had only **`2` max HP** (`HP 0/2`).
  - C2: `Captain Ilsa Vantreight` logged `"armor is now 8"` then showed `AC 15`, `HP 44/44`, `PB 1`, `DEX 7`, `Cutlass 1d8+3` (attacking at `+1`); `Pim Nackle` had `HP 3/3` and `STR 17` (`Boarding axe 1d6+1`).
- **Missing `Prestidigitation` log line (C4, T11)** despite narrated frost/inkwell freeze.

### Rests, Survival Needs & Shopping
- **Wasted Hit Point Die on full-HP hireling (C1, T20):** Rivet (`31/31 HP`) spent 1 Hit Point Die (`3 -> 2`) for `0 HP` during Short Rest.
- **Contradictory Short Rest Hit Point Die log (C1, C4):** Both logged `goes from X to Y` followed immediately by `Hit Point Dice are restored.` (wrong order/wording for a spend).
- **Survival needs friction / not surfaced (C1, C3):**
  - C3: `rest` did not auto-consume food/water/firewood; GM tried `use_item` (3 silent failures) then used `drop_item` (1 ration for 2 PCs; `Waterskin` never decremented).
  - C1: `use_survival_needs=1` enabled, yet zero hunger/thirst/fatigue badges appeared across 21 turns / 9 hours.
- **`buy_item` silent failures (C3, T5):** Ran 4 times silently before falling back to `give_item` + `change_currency`.
- **Respec event log delayed into next turn's message block (C4, T9).**

---

## 3. Source Document & Extraction Issues (`Forge of the Artificer.pdf`)

- **Excerpt truncation retries:** Excerpts 2 (`Artificer Subclasses`) and 4 (`Artillerist`) triggered truncation warnings and retried in sub-chunks (both succeeded eventually, though C1 took 113.6s).
- **Inconsistent extraction across two runs of the same PDF:**
  - C1 got **3** Lv 1 Artificer spell slots; C2 got **1**.
  - C1 failed `doc-artificer`, `doc-background-deneith-heir`, and 9 Greater Mark feats; C2 failed `doc-class-artificer`, `doc-feature-armor-model`, and `doc-species-shifter`.
  - C2 summary text claimed *"six subclasses"* while only **5** exist (`Alchemist`, `Armorer`, `Artillerist`, `Battle Smith`, `Cartographer`).
- **Missing Artificer mechanics/spells (C1, C2):**
  - Missing cantrips: `Mending`, `Thorn Whip`.
  - Missing non-SRD Eberron/Artificer spells (`Tasha's Caustic Brew`, `Catapult`, `Absorb Elements`, `Pyrotechnics`, `Vortex Warp`, `Kinetic Jaunt`, `Ashardalon's Stride`).
  - No `Replicate Magic Item` plan picker.
  - Subclass bonus spells (`Alchemist`: `Healing Word`, `Ray of Sickness`; `Artillerist`: `Shield`, `Thunderwave`) were not auto-prepared/present.
- **Broken Eberron backgrounds (C1, C2):**
  - Hollow shells: `lyrandar-heir`, `orien-heir`, `sivis-heir`.
  - Missing equipment `grant-*` selects: `inquisitive` (C1), `cannith`/`deneith`/`ghallanda` (C2).
  - Missing Dragonmark feats: `deneith-heir` (missing `doc-feat-mark-of-sentinel`), `mark-of-handling` (missing feat + misnamed `"Mark of Handling Background"`).
  - Duplicate `-2` Dragonmark feat IDs (`mark-of-detection-2`, `-finding-2`, `-healing-2`, `-hospitality-2`, `-making-2`, `-shadow-2`, `-warding-2`) coexist with originals; backgrounds point to `-2` copies.
- **Raw slug leaks & broken placeholder grammar:**
  - Logs printed `"Doc-Artificer spell"`, `"(doc-feature-alchemist level 3)"` (C1).
  - Choice placeholders: `"Choose a two of: deception, insight, intimidation,"` and `"Choose a choose one: acrobatics, athletics, intimi"` (C2).
  - Subclass descriptions inconsistently populated (`Alchemist`/`Armorer` vs `Artillerist`/`Battle Smith`/`Cartographer`, C1).
  - Pre-creation `doc-artificer` card showed `Hit Points +7, Proficiency Bonus +1` (C1).
- **Global compendium missing custom PDF entries (C2):** `GET /compendium?campaign=3` does not show extracted Eberron entries — only the in-page `view-compendium` does.

---

## 4. AI GM & Server Pipeline Issues

### Server-side Warnings Observed in Logs
- **`journal tool replace_in_journal failed` (frequent across C1–C4):** Repeatedly tripped the 200-word-per-day cap (`202`, `209`, `210`, `212`, `230`, `236`, `265` words) and missed `old_text` exact matches.
- **`journal tool append_journal failed` (C4):** `text must be 1 to 2000 characters`.
- **`journal step refused <tool>: not a journal tool`:** Attempted `search_log`, `describe_character`, and `speak` inside the journal step (3× across campaigns).
- **`state step ended without calling finish_state_step`:** Hit twice in server logs.
- **Repeated dialogue-pass latency (C3):** `"Writing dialogue for ..."` ran **3×** for Hesta (T4), **5×** for Kell (T5), and **3×** for Tebb (T16) inside single turns.
- **`gm_plays_hirelings` stalling / passivity:**
  - C2 (T4): Barnaby spent **84.2s** shuffling `7,4 → 6,5 → 5,6 → 6,6` without attacking (later fired Shortbow cleanly in R2, calling the arrow a *"bolt"*).
  - C3: Toggling `gm_plays_hirelings=1` yielded zero autonomous Aldous dialogue/action.

### Narration, Continuity & State Desync
- **HP & round desync (C2):** Claimed Vexira had **`5/27 HP`** (double-subtracted 11; engine was `16/27`); claimed `"it's Round 5"` while header showed `Round 4`; T11 narrated boarder dead, T12 he attacked Pim and GM re-narrated Barnaby's T11 shot.
- **Duplicate NPC created (C1, T21):** Created `Halden Vex` (AC 11) alongside existing `Auditor Halden Vex` (AC 10) after Long Rest.
- **Bribe & purchase contradictions (C1):**
  - T2: Engine transferred `20 SP` to Vex while prose claimed he refused it and left it on the counter.
  - T19/T21: Hidden note & Journal claimed Sizzle owed **500 SP** for a healing potion never purchased.
- **Hallucinations & stale text:**
  - C1 (T19–T20): Uninjured Warforged Rivet (`31/31 HP`) narrated as bleeding from his shin; T3 claimed `"last spell slot spent"` with 1 remaining; T21 Journal claimed *"more than a day ahead"* after 8 hours; Pell pronoun flipped (`his` → `her`).
  - C3 (T9): 3rd retract draft hallucinated casting `Faerie Fire` (cast 3 turns earlier); invented *"She carries a letter of teaching"* in bio; `Tebb` bio stayed *"held by the shoulder"* after release; `Feed (per day)` given instead of `Rations` (T2).
  - C4: Turn 0 Journal **spoiled** unreleased mystery clues (`"skiff-and-eye mark and the numeral nine"`, `"collector named Halloran"`, `"six-toed will return"`) before Turn 1; T6 claimed Vespera *"struck at him with Fire Bolt"* before her turn; T12 bell-rope notes contradicted each other; T16 Journal called Ammon dead while Storyline called him unconscious; post-respec summary still called Vespera a *"high elf wizard"*; Ammon said *"an archivist's eyes"* before introductions.
- **Spatial / Map glitches:**
  - C4: Indoor/underground locations (`The Sink-Stairs`, `The Seep-Crypts`) placed `0.6–1.34 km` away from `Undermere` as top-level world pins.
  - C1: `Viaduct Walk` outside the shop door placed `0.4 km east, 0.3 km south`; `The Upper Span` `1.4 km east`; party moved to `Attic Crawlspace` while tokens stayed on shop floor; encounter churn in T5 (`117s + 80s`, started/ended/rebuilt/restarted, dropping Vex & Nib).
  - C3: `map-roads` rendered `0` `<path>` elements across 6 discovered places.
  - Raw grid coordinates leaked into prose (`column 4, row 3`, `column 14, row 5`) in C1 & C2.
- **Stitched/repeated prose & clock quirks:**
  - C1 (T13–T14): Missing space/duplicated prose on misses (`"next.Rivet brings..."`, `"next.Sizzle Copperwick circles..."`); Ondra echoed player quote verbatim (T20).
  - C1 (T0–T3): Midnight thunderstorm scene labeled `Day 1, Morning, hour 2 of 6`.
  - C1 (T0): `roll_creative` rolled pastoral mountain/peat-bog tables for Sharn noir (GM sensibly ignored them).
  - C2 (T10): Extra narrative paragraph appended after dedicated OOC reply.
  - C3 (T2): Jumped a full 6-hour watch for a doorway conversation.

---

## 5. UI, UX & API Issues

- **Pre-play Settings & document upload missing (C2):** Before starting the game, `/campaigns/3` has no file upload form (`name="file"` absent) and no Settings tab; `GET /campaigns/3/settings` returns `HTTP 405` (`Allow: POST`). (Note: `#view-settings` works cleanly after start.)
- **Unfriendly error handling & leaking internals:**
  - C2: HTTP 400 on `/creation` reset `campaign-leveling` to `Experience` and cleared `name`/`template-class`; leaked `"skill pick 'class_skills' cannot raise 'athletics' above level 2"`.
  - C4: Every HTTP 400 rendered duplicate `role="alert"` banners; Acolyte ASI leaked `"argument 'feature_choices.background-asi-acolyte:scores[1]' must be one of: int, wis, cha"`.
  - C3: `GET /compendium?q=Fire+Bolt` ignores `q` without `rule_set`; `GET /campaigns/1/character/edit?name=...` returns `404` (expects `?character=`); `POST /campaigns/1/encounter/turn/end` without `name` returns `400`; `POST /campaigns/1/pending/stream` while busy returns HTTP `200` NDJSON with `"status": 409`; `FINAL_MESSAGES_EDIT_IDS` duplicates `['2827', '2827']`.
  - `GET /register` returns `404` (expected when OIDC/test login is configured, noted for completeness).
- **Misleading combat buttons & labels:**
  - C2 (T1): Button still read `Start Pim Nackle's turn` after Pim already acted.
  - C4 (T6): Button read `Start The Lampman's turn` when narration said Vespera was next.
  - Advantage prompts still label the button `Roll 1d20` (C1, C2).
  - Sky-ship deck map used `['Stone floor', 'Wooden floor']` with `aria-label="Wall"` borders (no open-air/chasm terrain, C2).
- **No sheet UI to toggle prepared spells (C4).**
- **Respec form still shows `Starting kit` dropdown (C4)** even though respec properly ignores kits.
- **D&D vocabulary, grammar & log polish:**
  - Cairn term leak: `"takes 3 harm"` instead of `"damage"` (C2, C4).
  - Grammar: `"spends a action."` (C1, C2, C3, C4), `"A Intelligence check to arcana."` (C1, C4), `"Encounter begins at The Toll-Yard, The Toll-Yard."` (C3), `"westernlane"` (C3), `"Barbaby Coalbeard"` (C2).
  - Dice/save formatting: `(1d6+1 2 = 3)`, `"rolls 19 on a CON save of 10"` instead of `"against DC 10"` (C4); save logs hide modifiers/totals in public lines (C1, C3); pending prompts sometimes leak `(DC 12)`/`(DC 13)` (C1) or omit ability/skill (C2 T2, C3 T1/T3/T4).
  - Redundant log pairs: `gains <name>` + `takes <long description>` (C1, C4); noisy `dnd-healed-clears-death-saves` on NPC heal (C2); duplicate CON save line (C2); `"no longer has the condition prone (ended by time)"` (C2); `About Aldous Grimsby` prints Appearance twice (C3); `"Replying out of character..."` shown during in-game opening (C3).
  - Resource label inconsistency: `"Slot 1"` / `"Hit Dice"` vs `"Level 1 Spell Slots"` / `"Hit Point Dice"` (C1); no-op `"maximum Attack Bonus goes from 2 to 2"` (C1).
  - `reroll` JSON leaks legacy fields (`hp`, `attack_bonus`, `save_*`) (C3).
  - Marketplace shows `0 services, 0 hirelings` (C1).
  - Folded paper clues take `1/30` inventory slot each (C4, whereas cuff scrap took `no slots`).
  - Default `table_tones` checks all 5 tones simultaneously (C1).
  - `Magic Initiate` list descriptions falsely claim fixed abilities (`"is Wisdom"`/`"is Intelligence"`) despite SRD 5.2.1's choice dropdown (C4); Sage summary says `"80 silver"` while kit dropdown says `"8 GP"` (C4).
  - Every turn renders its own rollback form (`18+` on page by Round 4, C2).
  - Respec confirmation mentions `"experience"` under `Milestone` (C4).

---

## 6. What Worked Impressively Well

- **Extraordinary Setting Fidelity & Roleplay:** All four openings nailed their briefs (or invented original settings from scratch): Sharn's Lower Dura apothecary noir with Auditor Halden Vex & Nib Gutterby (C1); mid-action sky-cutter boarding with tilting deck and fire elemental core (C2); pure AI-generated chalk downland *The Bleachdowns* with 3 interlocking factions/storylines (C3); eerie flooded gothic *Undermere* with silence tax, dream-lantern nine, and *Ivo Kell*'s impossible drowning date (C4).
- **PDF Indexing Pipeline:** Both upload paths (`/campaigns/new` quote+upload and Settings `POST /campaigns/{id}/documents`) ran concurrently, auto-retried truncated excerpts, and extracted playable Artificer + all 5 Eberron subclasses + all 5 Eberron species + most Dragonmark backgrounds cleanly into campaigns.
- **Core SRD 5.2.1 Combat & Magic:** Accurate HP/AC calculations (including Warforged Integrated Protection AC 18!), PB, `Experimental Elixir` `d6` table (`5 = Flight`), ritual `Detect Magic` (0 slots), concentration switching (`Detect Magic -> Fog Cloud`), auto-triggered DC 10 CON concentration saves on damage (C1, C2, C4), voluntary concentration drop, legal **Opportunity Attacks + Reactions** (C2, C3), `Help` action, `Dodge`/`Ready` expiry, dead-combatant skipping in initiative (C3), ammo tracking (`Arrows 20 -> 19`), `Graze` on hit/miss (when STR ≥ 0), and clean **atomic refusal** on impossible stunts (C2 T8, C4 T4) preserving slots/actions.
- **Dedicated OOC Mode (C2 T10):** Honestly caught and corrected its own double-doubled crit, restored +10 HP, and explained Milestone criteria.
- **Currency, Edits & Respec Invariants:** Exact payer/payee transfers with zero double-charges (`130 -> 102 SP` in C4; `330 -> 320 SP` in C1; `500 SP` Healing Potion refusal in C1); flavor field edits & last-reply edits honored seamlessly on the very next turn (even awarding XP for the edited clue in C3!); mid-campaign Respec preserved identity, pronouns, bio, level, inventory, currency, and quest items with zero kit/gold duplication (C4).
- **Rests, Chronicle, Compendium & Exports:** Long Rests accurately restored slots, Hit Dice, and Bardic Inspiration; Survival needs OFF explicitly honored in C2; `view-journal`, `Characters` (`Fallen` section), `/statblock`, `/inventory/item`, and zstd `/export` (`160–333 KB`) all worked smoothly.

---

## 7. Retest Addendum (2026-12-24, after fixes)

Automated suite: **3,761 tests passed**, `ruff check .` clean. Live DeepSeek retest on a fresh throwaway DB re-ran the four setups (two Artificer PDF uploads, two vanilla SRD worlds) with focused verification passes:

**Verified fixed live:** NPC saves use printed/ability modifiers instead of `-10`; `find` no longer raises `AttributeError`; Artificer L3 slots are 3 and Lv5/19 features stay gated; player rolls in one turn prompt separately and are consumed after their tool runs; Faerie Fire/Help advantage rolls two d20s and keeps the better; typed `end my turn` advances the tracker; Shield of Faith gives +2 AC and concentration while it lasts, then restores AC; Arcane Recovery restores a slot; respec leaves leveled spells prepared; the `Save prepared spells` sheet form works; campaign pages are ~200–370 KB and load the compendium lazily on demand; raw custom-feature transcript spam is hidden; Magic Initiate's spell is always prepared and outside the class prepared limit; Sage's Magic Initiate list is locked server-side; long rest consumes Rations/Waterskin and shows Hunger/Thirst badges when missing.

**Fixed after the live retest exposed them:** GM-written statblocks that pass raw save bonuses (e.g. `save_dex: 2`) are read as bonuses instead of `2 - 11`; Faerie Fire's failed-save condition is tracked with concentration and removed when concentration ends; `use_class_resource("arcane_recovery")` also restores slots; Magic Initiate cantrips that are also on the caster's class list use the class spellcasting ability; a typed end-turn message no longer leaves an unfinished-reply banner in the UI; rest prompt tells the GM the engine spends rations and water automatically.

**Remaining known issues (not fixed in this pass):** starting packs are granted as one pack item, so their internal Rations/Waterskin are not spent by the rest hook until unpacked or added as items; extracted Artificer training/always-prepared subclass spells and some PDF spell/feature gaps remain extraction-dependent; duplicate spell/cantrip pick counters can still be extracted on the Artificer template; NPC save log lines omit the modifier in the player-visible summary line; extractor fallbacks that repair failures still report `failed_options: 0`.
