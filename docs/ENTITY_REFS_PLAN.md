# Entity references: one handle, one resolver, one lookup

Status: implemented on `ref-6` as Cygnus Loom 6.0.0, and played. The **Implementation** section at
the end maps this plan onto the code, **Where this stops short** records the one step that was
cut and why, and **The live checkpoint** records the two sessions a real model played and the
three things they found.

> **Run this to completion.** The whole document is one deliverable. Splitting it into steps is for
> ordering and for the two checkpoints, not for release boundaries: once implementation starts, work
> continues until every step below is done and the tests pass. The only reason to stop early is a
> clarifying question.

## The problem in one sentence

Almost every GM tool names its subject in free text, the engine guesses which thing that text
means, and when it cannot guess it refuses the call — so a naming slip costs a whole extra model
round, and the guard rails that try to make guessing safe are woven through six services and the
event log itself.

## The finding that shapes the fix

The catalogue half of this problem is already solved correctly, and the campaign half was never
given the same treatment.

`content/lookup.py:35` `resolve_id` is exactly the design this report asks for, applied to
ruleset and world content:

* an exact id always wins;
* otherwise a loose, case- and punctuation-insensitive id;
* otherwise a display name;
* **exactly one match is required** — several raise `AmbiguousId` listing the candidates, none
  raises `LookupError` listing the available ids;
* never fuzzy, never a guess.

Every campaign entity — characters, NPCs, places, items, objects, combatants, factions' assets,
threats, clocks, vehicles — is resolved by six different hand-written finders that all do
something slightly different, most of them fuzzy, several of them silently taking the first of
several matches.

So the recommendation is not a new idea. It is to give campaign entities the treatment content
already gets, and to make the token the model copies a *handle* it was shown rather than a name
it has to remember.

## Decisions

Settled in review, and the rest of this document is written to them.

| # | Decision |
| --- | --- |
| 1 | **Handles are bare slugs**, campaign-unique: `marn-crale`, `sword`, `sword-2`. Kind travels beside the handle as its own field, never as a prefix. |
| 2 | **Tools take handles only.** Every entity argument is renamed to `ref` and requires a handle. No name fallback at the tool boundary — with one amendment, below: a name that names exactly one thing of that kind resolves. |
| 3 | **Fuzzy search is a tool, not a resolver rule.** The GM finds a handle with `find`, or creates the thing. |
| 4 | **One `find` tool** covers campaign entities and catalogue content, and replaces the six `search_*` tools. `all_at_location` stays. |
| 5 | **Display names stay unique** for characters and places, because the players refer to them by name in speech. |
| 6 | **Items and objects may share a name**; nobody addresses a sword by proper name, and the GM has handles. Characters and places stay unique per decision 5, which covers combatants because they are characters. |
| 7 | **A rename tool ships in 6.0.** This is what makes uniqueness livable, and handles are what make rename possible at all. |
| 8 | **Content ids are never normalized.** They keep their authored spelling; only the display convention is shared. |
| 9 | **`find` returns the fields its kind needs** — price and size for an item, a statblock summary for a monster — and further calls get the detail. |
| 10 | **This is Cygnus Loom 6.0.0** with a `campaign_migrations/v5.py` step converting every campaign to the 6.0 shape. |
| 11 | **A slug is transliterated, kebab-cased, and capped** around 24 characters at a word boundary, with a kind-based fallback only when the result would be empty. |
| 12 | **`find` returns near-miss rows above a threshold, and always a hint naming the create tool for that kind.** |
| 13 | **`find` matches former names** and reports the current name and handle in the row it returns. |
| 14 | **Handles are not a player-facing concept.** Nothing the player sees depends on one; the UI may reuse them opportunistically where they are convenient. |
| 15 | **A rename is announced only by the event log and the GM's judgment.** No "formerly" marker in the prompt. |
| 16 | **One union `feature` kind** covers ruleset and invented features, since the `custom-` prefix makes their ids disjoint; `find` labels each row with the kind it really is. |
| 17 | **The seven `list_*` entity tools retire**; `find` with an empty query replaces them. |

Decision 5 and decision 2 pull in opposite directions only on the surface. Handle-only arguments
are what make a rename safe, and a rename tool is what makes the unique-name rule survivable. The
current engine has the worst of both: names are the identity, so renaming is impossible, and a
duplicate name is a refusal with dead-end advice.

## What the surface looks like today

| Measurement | Value |
| --- | --- |
| Tools in the D&D 5.2.1 ruleset | 148 |
| Tools taking at least one entity-reference argument | 108 |
| Entity-reference arguments | 195 |
| Of those, plain unconstrained `"type": "string"` | 171 |
| Of those, constrained by an `enum` | 5 |

(WWN: 171 tools / 130 / 224 / 197 free / 8 enum. Core: 128 / 88 / 159 / 139 / 1.)

A representative sample of what those arguments say to the model:

```json
"location": { "type": "string",
  "description": "The name of the location the NPC is at. It must already exist." },   // create_npc
"condition": { "type": "string", "description": "The id of the condition to give." },  // add_condition
"name": { "type": "string" },                                                          // add_participant
```

Nothing in the schema tells the model which strings are legal. The only feedback is a rejection
after the fact.

Those rejections are cheap to produce and expensive to consume: `services/tools.py:1199-1207`
turns `InvalidInput`/`NotFound` into `{"error": "..."}` and the turn loop (`turns.py:2608-2611`)
sends the model straight back round with no cap on state rounds. Every reference the model gets
wrong is a full extra model call.

## Seven failure classes, with the code that causes them

### 1. Six finders, five different matching rules

| Kind | Finder | Matching |
| --- | --- | --- |
| Place, character | `state.py:1021` `named()` | exact casefold, then punctuation-stripped, **places before characters**, first match |
| Place, character (typed) | `views.py:3047` / `3063` | the above, then a type check that raises `"X is a character, not a location"` |
| Faction, asset | `factions.py:250` / `265` | exact id, then casefolded name, first match |
| Clock | `clocks.py:24` | alias, then loose name **or loose definition**, first match |
| Threat | `threats.py:34` | alias, then loose name, first match |
| Vehicle | `vehicles.py:32` | alias, then loose name, first match |
| Improvement | `improvements.py:36` | alias, then loose id or name, first match |
| Object | `objects.py:240` | exact name/contents, then **3-character substring**, first placed wins |
| Document | `documents.py:711` | numeric id, unique exact name, unique substring — the only one that refuses ambiguity |
| Encounter map | `encounters.py:138` | casefold, then `"<name> local map"`, then did-you-mean |
| Combatant | `encounters.py:181` | exact casefold only, no suggestions |
| Item stack | `world.py:833`, `state.py:1213` | first carried item matching case-insensitively **ignoring a plural `s`** |

`name_key`/`alias_key` appear 693 times across `src/`. A model cannot build a reliable mental
model of "how do I name a thing" from behaviour this varied, and neither can a maintainer.

### 2. Item instances have no identity at all

`inventory.carry_item` appends a new `Item` to `character.items` (`state.py:156-190` has no id
field, `inventory.py:238`). Two swords are two list entries with the same name, and every later
lookup takes the first one. The same is true of `WorldObject` ("if several identical objects are
here, the one placed first is taken", `objects.py:112-135`).

This is the one ambiguity the engine does not even try to detect.

### 3. Same-named things in different kinds resolve by luck

`harm.apply_harm` (`harm.py:29-38`) checks threats **before** characters, so a threat named
"Marn" absorbs damage meant for the player character "Marn". Nothing prevents a threat and a
character sharing a name — the uniqueness guard only covers places and characters.

`ThreatAdded` and `VehicleAdded` derive their "stable id" from `alias_key(display)`
(`threats.py:95`, `vehicles.py:84`), so a second threat whose name aliases the same way silently
replaces the first in `apply`. Faction assets suffix their ids (`factions.py:299-307`) but never
check display names, so duplicates exist and `_find_asset` returns the first.

### 4. The most useful error messages never reach the model

```python
raise ValueError(f"there is no threat named {name!r}")        # threats.py:135
raise ValueError(f"there is no clock named {name!r}")         # clocks.py:99
raise ValueError(f"there is no vehicle definition named {name!r}")   # vehicles.py:122
```

`_call` (`tools.py:1206-1207`) maps anything that is not `InvalidInput`/`NotFound` to
`{"error": "the tool failed"}`. A mistyped threat, clock, or vehicle name therefore returns a
message with **no diagnostic content whatsoever** — the model cannot even tell which argument was
wrong. This is a pure, unconditional round tax.

### 5. The duplicate-name guard is a dead end

`_ensure_free_name` (`world_support.py:3247`) is called from six creation paths:

```
"the name 'Marn' is already used by the character 'Marn'; use update_npc to change it,
 or choose another name"
```

`update_npc` cannot change a name — it takes the name as identity (`world_support.py:2076-2094`),
and there is no rename tool anywhere. The advice is unactionable, so the only recovery is for the
model to invent a second name. This is the engine spending a round to make the fiction worse.

`_ensure_no_same_place` (`world_support.py:3261`) exists for the same underlying reason: aliased
names would otherwise shadow each other in `state.named`.

### 6. The catalogue-versus-instance confusion is papered over with a hidden flag

`give_item` (`world.py:894`) resolves a name catalogue-first, refuses when a loose name has
several head-noun candidates ("there is no item named 'Bow' in the catalogue; it may mean Bow,
Large, Bow, Small…"), and otherwise **invents** the item. `item_names.item_candidates`
(`item_names.py:61`) guesses candidates by comparing head nouns, with a stopword list. There is a
`force` flag to keep an invented name that collides with the catalogue — documented as "a fixture
override and is not offered to the model", which is a tell that the two spaces are not
distinguishable at the argument level.

### 7. The GM is not shown enough of the world to name things correctly

`world_state_text` (`views.py:1475-1721`) lists NPCs only at the player's place, hirelings, NPCs
"in the wind", and storyline cast. Roads stop at 20 (`views.py:1538-1543`), discovered places and
characters without a summary stop at 12 each (`views.py:1551-1580`), NPC stat lines at 12 per
heading. Clocks and threats are not in the GM prompt at all.

Nothing in the prompt carries an id. Storylines do (`[id] NAME`, `views.py:1741`) and are the one
kind with a lookup the model can act on. Everything else the model must recall exactly.

## Proposal

### 1. A handle per entity

Every campaign entity gets a **handle**: a slug derived from its display name, with a numeric
suffix on collision.

```
brenna          marn-crale         old-mill          sword          sword-2
```

The `-2` comes from the kinds where a repeated name is legitimate — a second sword in the pack, a
second crate in the room — or from two kinds whose names happen to slug the same, such as a place
and a faction both called "The Ashen Hand".

* Slug, not a number or a UUID — the user can read it in a log, and the model can copy it.
* Assigned at creation, **never changes**, **never reused**. `rename` changes the display name and
  leaves the handle alone, which is the whole point of having one.
* Campaign-unique, across all kinds. Not per-kind: a model that saw `old-mill` in a lookup should
  be able to pass it to any tool without knowing which namespace it lives in.
* Formed by NFKD transliteration, then kebab-case, then a cap of about 24 characters at a word
  boundary (decision 11). "Éowyn" becomes `eowyn` rather than `owyn`, and "Brenna the Younger of
  Ash Hollow" stays short enough to repeat in every prompt. `alias_key` (`state.py:1177`) strips
  non-ASCII outright, which would give every name in a non-Latin script the same empty handle, so
  a name that transliterates to nothing falls back to the kind plus its allocation number.

Kind is then a property of the *argument*, not the string, and the resolver checks it. Passing a
place where a character is wanted becomes a deterministic, one-line error naming the real kind —
not a hallucination tax.

**Where the handle comes from.**

Handles are allocated by replay. `CampaignState` keeps a `refs` registry; every creation event, as
`apply()` runs, calls `state.refs.claim(slug(self.name))`, which returns `old-mill` the first time
and `old-mill-2` the next. Replay is always in event order, so the assignment is deterministic and
reproduces exactly — for new campaigns, for old ones, for imports, and for rollback.

Because `rename` changes the display name and must leave the handle alone, the handle is also
written into the creation payload, and the 5→6 conversion backfills it for every existing campaign
(see *Versioning and migration*). The registry is the authority at runtime; the stored field is
what makes the handle survive a name change.

One caveat worth stating: places and characters share one name namespace
(`_ensure_free_name`, `state.py:1021`), but factions, threats, clocks, vehicles, improvements,
projects, maps, and documents each have their own. Cross-kind collisions are therefore possible
today — and are exactly failure class 3 below. The replayed allocator collapses them into one
namespace without adding a single refusal.

### 2. One resolver, and it only accepts a handle

A single `services/refs.py`, modelled on `content/lookup.py`:

```python
def resolve(state, ref: str, *, kind: str) -> Resolved   # entity + handle + kind
```

Rules, in order, and nothing else:

1. exact handle, in the space the argument's declared kind lives in → that entity;
2. anything else → `RefError` naming the closest handles, e.g.
   `"there is no character with ref 'marn'; characters here are marn-crale, marn-vell"`.

No name fallback. No fuzzy matching. No substring matching. No plural tolerance. No "first of
several". No did-you-mean. A name that is not a handle is simply not a reference, and the model
is pointed at `find`.

Every finder in the table above becomes a call to this, with `kind` supplied by the argument's
schema. The table collapses from twelve behaviours to one.

This is also where the `state.named()` union type goes away. Because the kind is declared by the
argument and never inferred from the string, `"X is a character, not a location"` cannot happen:
a `place` argument resolves only in places, and a handle that exists as a character returns
`"oakheart is a character; places here are ..."` as an error the model can act on in one step.

### 3. One lookup: `find`

A single tool covers both spaces, because the GM should never have to remember which of six
search tools matches which kind:

```
find(kind="character", query="marn")
  → [{"ref": "marn-crale", "kind": "character", "name": "Marn Crale", "at": "The Salted Eel"},
     {"ref": "marn-vell",  "kind": "character", "name": "Marn Vell",  "at": "Old Mill"}]

find(kind="item", query="sword", max_price=25)
  → [{"ref": "sword", "kind": "item", "name": "Sword", "price": 10, "size": "normal", "damage": "d8"}]
```

* `kind` picks the space: `character`, `place`, `faction`, `clock`, `threat`, `vehicle`,
  `improvement`, `project`, `map`, `storyline`, `note`, `object` are campaign entities; `item`,
  `monster`, `condition`, `feature`, `spell`, `move`, `rule`, `site_type` are content.
* An empty `query` lists that kind, so it doubles as the complete index the prompt deliberately
  does not carry.
* Matching is fuzzy *by design here* — substring and token overlap over name, summary, and
  location — because this is the tool whose job is to turn half-remembered words into a handle.
  Ambiguity is fine: several rows come back and the GM picks one.
* **Former names match too** (decision 13). When a player says "I ask Brenna the Younger" after a
  rename, the row comes back as `{"ref": "brenna-vell", "name": "Brenna Vell", "former_names":
  ["Brenna the Younger"]}`, so the GM can connect the player's words to the right entity. The
  former names are search fodder only: `world_state_text` never shows them, so the GM's view stays
  current-only and it narrates a rename only when the story calls for it (decision 15).
* **A miss still helps.** Rows above a similarity threshold come back, and the result always ends
  with a hint naming the create tool for that kind — `"no character matches 'marn' well; create one
  with create_npc"` (decision 12). A paraphrase like "the smithy" for "Vane's Forge" still
  resolves, and a genuine miss points at the next step instead of inviting an invented handle.
* Each row carries the fields that kind is actually chosen by: price and size for a market item,
  a one-line statblock summary for a monster, the container for an object, the segment count for
  a clock, and the real kind (`feature` or `custom_feature`) for anything a character can invent.
  Deeper detail stays with `get_statblock`, `lookup_condition`, `lookup_feature`, and
  `lookup_rule`.
* **The tool is declared `"lookup": true`** in its content entry, so its results are preserved for
  the whole turn under `LOOKUP_RESULT_CHARS = 2000` instead of being cut to
  `STATE_TOOL_RESULT_CHARS = 400` (`turns.py:194-199`, `_lookup_tool_names` at `turns.py:1061`).
  Without that flag, the price and statblock fields the GM chose on would be exactly what gets
  truncated in a later round.

Retiring with it: `search_location`, `search_npc`, `search_documents`, `search_monster`,
`search_marketplace`, `list_lookups`, and the whole `list_*` entity family — `list_factions`,
`list_clocks`, `list_threats`, `list_vehicles`, `list_improvements`, `list_projects`,
`list_custom_features` (decision 17). Each is `find(kind=..., query="")` with a field or two, and
keeping both recreates the duplication this change exists to remove; their prompt prose and tests
are rewritten to name `find`. `all_at_location` stays — it answers "what is in this room",
including objects, notes, and the player's presence, which a flat `find` cannot express — as do
`list_documents`, `list_dice_tables`, `list_modules`, and `list_site_types`, which index things
rather than entities.

### 4. Every `ref` argument declares its kind

`ref` alone is not enough for the resolver to know where to look, so the schema says so with a
`ref_kind` key the loader reads the way it already reads `enum_from` (`library.py:10941`):

```json
"site":   { "type": "string", "ref_kind": "place",
            "description": "The site's ref, from find or the world state." },
"target": { "type": "string", "ref_kind": "character",
            "description": "The target's ref, from find or the world state." },
"item":   { "type": "string", "ref_kind": "item",
            "description": "The catalogue item's ref, from find. Not a carried item." }
```

One vocabulary, and the resolver knows the space from the kind: a campaign kind resolves in state,
a content kind resolves in the ruleset.

`feature` is the one **union kind** (decision 16), because a feature can be ruleset content or
something the character invented. The two cannot collide: invented features are already stored as
`custom-` + slug (`custom_features.py:63-71`), so `custom-fireball` and `fireball` are distinct
ids. The resolver therefore searches both with no precedence rule to get wrong — content first,
then custom features, exactly as `lookup_feature` does today (`world.py:4536-4565`) — and `find`
labels each row with the kind it really is, so the GM can see which it is about to use before it
passes the ref.

This is the mechanical bulk of the change: roughly 348 tool_call definitions across six rulesets
(core 128, WWN 84, Hordes 41, D&D 36, Cairn 34, Arcana 25), of which about half carry an entity
argument. Creation arguments keep `name` — `create_npc.name` is the new NPC's display name, not a
reference — so the edit has to tell the two apart, which is exactly the distinction the current
schema does not draw.

### 5. Show the handle where the prompt names the thing

This is the cheapest, highest-leverage change in the report. Wherever `world_state_text` and the
tool results name an entity, put the handle next to it:

```
At the Salted Eel: Brenna (brenna), Ostler Vane (ostler-vane).
Carrying: Sword (sword), Sword (sword-2), Rope (rope).
Factions: The Ashen Hand (ashen-hand): 3 cups; assets: Press Gang (press-gang).
Encounter — 1. Marn Crale (marn-crale, character, party side).
```

A model that has just read `marn-crale` in the prompt has no reason to invent or misspell
anything, and needs no lookup call. Cost is a few tokens per entity.

Format note: always show the handle, even when it repeats the name (`Sword (sword)`). A rule with
exceptions ("only when it differs") is harder for a model to apply than a rule without them, and
the redundancy is what teaches the format.

Handle-only arguments make this section load-bearing rather than cosmetic. A tool can no longer
accept a name the prompt never showed, so every entity the GM can reasonably reach must carry its
handle where it is listed: the place and its children, the NPCs here and in the wind, hirelings,
the party, the roster, inventory and objects, factions and their assets, clocks, threats, and
storylines. The gaps listed in failure class 7 — clocks and threats absent from the prompt,
discoverable places and characters cut at 12 — become the main source of extra rounds once
argument names stop working, so closing them is part of this change rather than a follow-up.

### 6. A rename tool

Uniqueness is survivable only if a name can be fixed. `rename(ref, name)` checks the new name
against the same uniqueness rule, keeps the handle, and records a `renamed` event carrying the
ref, the old name, and the new one.

What this requires from the log: every payload keeps **both** the ref and the display name. The
ref answers all future lookups; the name is what that moment in the record said, so replayed
narration and event `render()` text stay truthful about what the player was told at the time.

`prompts.py:272-274` already tells the narrator to give the player "the name as it now stands". No
marker is added to the world state (decision 15): the rename is an event in the log, the recent log
lines reach the GM, and whether the player learns that the name changed is a story decision rather
than an engine one. The one thing the engine owes the GM is a way back — `find` matches former
names (decision 13) — so a player who uses the old name still reaches the right entity.

The `_ensure_free_name` message does change from the dead-end "use update_npc to change it" to
"use rename", which fixes failure class 5 without giving up uniqueness.

### 7. What gets deleted

| Delete | Where | Why it exists today |
| --- | --- | --- |
| `state.named` alias fallback + union return | `state.py:1021` | one loose lookup that serves places and characters and returns either |
| `_place_named` / `_character_named` kind dance | `views.py:3047`, `3063` | kind is an argument property |
| `find_faction` / `_find_asset` name fallback | `factions.py:250`, `265` | resolver |
| `_find` in clocks, threats, vehicles, improvements | 4 files | resolver |
| `_find_object` substring match | `objects.py:240` | resolver + objects get handles |
| `_find_document` substring match | `documents.py:711` | resolver |
| `get_close_matches` did-you-mean for entity names | `views.py:3053`, `views.py:3069`, `encounters.py:145` | resolver lists the real candidates |
| `same_item_name` plural tolerance | `state.py:1213` | resolver |
| `give_item`'s `force` flag | `world.py:894` | instance vs template is explicit in the argument's kind |
| `_ensure_no_same_place`, `_without_article` | `world_support.py:3261` | near-duplicate shadowing needs alias matching, which is gone |
| `raise ValueError` in the three finders | `threats.py:135`, `clocks.py:99`, `vehicles.py:122` | one error type, `RefError`, always shown |
| `search_location`, `search_npc`, `search_documents`, `search_monster`, `search_marketplace`, `list_lookups`, and the seven `list_*` entity tools | ruleset JSON | `find` covers both spaces |

Kept deliberately:

* `_ensure_free_name` (`world_support.py:3247`) — characters and places keep unique names
  (decision 5), and its advice now points at `rename`.
* `item_candidates` (`item_names.py:61`) — the head-noun comparison moves into `find` rather than
  going away, because deciding that "Bow" probably means "Bow, Large" is exactly the fuzzy work
  `find` is for. It stops being a resolver rule and becomes a search ranking.
* The suggestions in `tools.py:926`, `1083`, and `1275` (unknown tool, unknown argument, near-miss
  enum value) and the journal word search at `world_support.py:3074`. Those are about tool *shape*
  and prose search, not about which entity a string names.

## Work breakdown

All of this is one piece of work, in this order. The ordering matters: identity first, then the
contract, then the prompt that has to make the contract usable. It is broken into steps so the
change can be reviewed and tested in a sane sequence, **not** so it can be released in pieces —
see the run-to-completion note at the top.

| Step | Work | Why here |
| --- | --- | --- |
| 1 | `services/refs.py`: `slug`, `RefRegistry.claim`, `resolve`, `RefError`. `ref` on the state dataclasses; `ref` on creation payloads; `ref` beside `name` on reference payloads; `apply()` resolves ref-first, name-second (`BACKWARDS-COMPATIBILITY: 6`). | Everything downstream reads a ref, so the log has to carry one first. |
| 2 | `ref` on `Item` and `WorldObject`, so two swords are told apart by identity rather than by the first name that matches. The encounter keys (`order`, `cells`, `sides`, `acting`) stay keyed on the participant's display name — see *Where this stops short*. | Two swords are indistinguishable today; this is the ambiguity the engine does not even detect. |
| 3 | Give every entity argument a `ref_kind`, across six rulesets — 270 arguments in the end, counting the ones an array carries. A tool with one entity calls it `ref`; a tool with several keeps a name per role (`employer`, `site`, `asset`) and carries the kind instead. Creation arguments keep `name`, and so do the free-text fields that only look like references (`set_timer.item`, a project's `note`, the boolean `travel.road`). | The contract change. Biggest mechanical edit, smallest conceptual risk. |
| 4 | Add `find`; retire `search_location`, `search_npc`, `search_documents`, `search_monster`, `search_marketplace`, `list_lookups`, and the seven `list_*` entity tools; move `item_candidates` ranking into it; declare `"lookup": true`. | Without it, handle-only arguments have no recovery path. |
| 5 | Handles inline in `world_state_text`, the roster, and every `ref`-bearing tool result; close the failure-class-7 gaps (clocks, threats, the 12-item caps). | Handle-only arguments make this load-bearing, not cosmetic. |
| 6 | Delete the matching code listed above; route the twelve finders through `resolve`; make the three `ValueError` finders raise `InvalidInput`. | Only safe once the contract and the fallback tool exist. |
| 7 | `rename(ref, name)` and the `renamed` event. | Makes uniqueness livable, and is the point of refs in reference payloads. |
| 8 | `CAMPAIGN_MAJOR_VERSION = 6`, `campaign_migrations/v5.py`, `STEPS`, tests. | Last, so the conversion targets the finished shape. |

Two checkpoints deserve a live session rather than tests alone, because they are behavioural cliffs
and the `cygnusloom-philosophy` skill is explicit that we need to see a real model in the harness.
They are measurement points *inside* the run, not stopping points: run them, record what they show,
fix what they expose, and carry on.

* **After step 3.** Handle-only arguments are the moment the GM can no longer get away with a name.
  The measurement is rounds per turn and reference errors per turn against a 5.6 baseline. If it
  gets worse, the cause is almost certainly a step-5 gap rather than the contract, so the finding
  feeds straight back into step 5.
* **After step 7.** Renaming is new behaviour in the fiction; watch that narration keeps using the
  current name and that nothing re-resolves the old one.

The work is done when all eight steps are in, `tests/` passes, a converted 5.6 campaign plays a
full turn, and a fresh 6.0 campaign plays a live session with the GM using handles rather than
names throughout.

## Versioning and migration

**This ships as Cygnus Loom 6.0.0, with `CAMPAIGN_MAJOR_VERSION` raised from 5 to 6 and a
`campaign_migrations/v5.py` step.**

`CAMPAIGN_MAJOR_VERSION` (`src/cygnusloom/__init__.py:15`) is documented as the campaign contract:
"A campaign created by another major version is kept and exported, but the engine refuses to play
it. Bump this only with a breaking campaign change." This is one, because:

* every reference in the log gains a durable handle beside the display name, so a 6.x log is not
  the same shape as a 5.x log;
* items and objects gain an identity they never had, which changes what an `item` argument means;
* a 5.x campaign read by 6.x has no handles at all, so it cannot be played until it is converted.

### The step

`campaign_migrations/` is already the one place that knows how an older log is upgraded
(`campaign_migrations/__init__.py:1-13`). A new module, `v5.py`:

```python
FROM_MAJOR = 5
TO_MAJOR = 6

def rewrite(rows, library, campaign) -> str:
    """Stamp a handle on every entity the 5.x log creates, and beside every reference."""
```

registered in `STEPS` (`campaign_migrations/__init__.py:35-38`), so `_steps(5)` finds it and
`convert_campaign` applies it.

What it does, in one pass over the rows in `seq` order:

1. Fold the 5.x log as it goes, so it knows each entity as that campaign knew it.
2. Allocate the handle exactly as the live engine does — `slug(name)`, then `-2`, `-3` — and write
   it onto each creation payload: `location.added`, `region.added`, `road.added`, `pc.added`,
   `npc.added`, `npc.statted`, `hireling.added`, `character.item_added`, `object.placed`,
   `faction.added`, `faction.asset_added`, `campaign_clock.started`, `threat.added`,
   `vehicle.added`, `improvement.added`, `map.created`, `encounter.joined`, `storyline.created`,
   `note.added`, `project.started`. Documents are the one kind that already has a real id of its
   own (`CampaignDocument.id`), so they only need the display form aligned.
3. Write the handle beside every reference payload that names an entity, keeping the name too.
4. Rewrite the encounter's `order`, `cells`, `sides`, and the item stacks, which today key on
   `name_key`.

Names are left in place everywhere. The display name stays the text the player reads and the
narration is written from; the handle is what the GM passes to tools.

What shipped is steps 1 and 2. Steps 3 and 4 are not needed, and that follows from the boundary in
**Implementation**: a reference payload is replayed in `seq` order alongside the `renamed` events
that come after it, and the sweep that runs on a rename rewrites every name the state holds, so a
5.x payload's display name still resolves at the moment it is applied. The handle has to be stamped
where it is *derived* — at creation — because that is the one moment replay would otherwise
recompute it from a name that has since changed. `campaign_migrations/v5.py:CREATION_KINDS` is
therefore the whole of it, and it is tested against a converted campaign that is then played.

### Why stamp, rather than derive

A handle can be derived from the name at replay time, so the conversion is not strictly needed to
make one work. The argument for writing it into the log is that conversion is the one moment every
campaign passes through with a complete fold in hand and no concurrent writer (`convert_campaign`
holds `_exclusive`). After it, handles are real data:

* a rename cannot move a handle, and `rename` becomes possible at all;
* items and objects keep an identity across the conversion instead of gaining one later;
* the fold does not have to re-derive handles from names forever, which is the compatibility
  branch this project's migration design exists to avoid.

This is the reason to take the major bump now rather than shipping a derived handle and converting
later.

### What the existing machinery already guarantees

`convert_campaign` (`campaign_migrations/__init__.py:63`) is used unchanged, so the new step
inherits: no partial upgrades; the campaign row, id, members, and events stay in place; the fully
converted log must replay *and* every content reference must resolve before
`campaign.major_version` is stamped (`_content_problems`); a `CampaignConverted` event records the
from/to major and version; an open turn refuses conversion. The convert page and route already
exist (`web/campaigns.py:1023`, `:2233`), and `supports(5)` starts returning true, so the UI needs
no change.

Import is already handled: `campaign_files.py:193-197` refuses to play a campaign whose
`major_version` is not the current one, and new exports carry `"major_version": 6`. The separate
`EXPORT_VERSION = 1` (`campaign_files.py:48`) does not change.

No Alembic migration is needed. State is a fold over the event log, not a table
(`events.py:357`), and `Campaign.major_version` is already a column. The whole change is a payload
rewrite, which is what `campaign_migrations/` is for.

### One trap to fix while we are here

`_cached_fold` (`events.py:369-380`) decides a cached fold is reusable from the row count, the
last event id, and the last `seq`. A rewrite in place preserves all three, so a campaign already
folded by the running server would be replayed from the stale cache and skip the conversion's own
validation. `convert_campaign` must call `invalidate_state_cache(campaign_id, db.get_bind())`
after `db.flush()`; today only `truncate()` calls it (`events.py:465`). This is a pre-existing
hazard that the 5→6 step makes reachable.

### Tests

Extend `tests/test_campaign_migrations.py`:

* a 5.x fixture log with one item carried twice, two placed objects with the same name, and a
  place called "The Old Mill" — convert, then assert `sword`/`sword-2`, `crate`/`crate-2`, and
  that the place keeps its name while gaining `the-old-mill`;
* the converted log replays, and a second conversion is refused as "already plays on Cygnus Loom 6";
* converting the same log twice produces byte-identical payloads, so allocation is deterministic;
* a 6.x export round-trips through import unchanged;
* a 5.x export still imports as export-only.

Per `dev-process`, carry the compatibility branches with a `BACKWARDS-COMPATIBILITY: 6` comment
naming the major version they are last relevant for.

## Cost and risks

**Payload size.** The default offered tool set ranges from 65 tools / 68 KB (Academia Arcana) to
112 tools / 103 KB (Hordes) of compact wire schema, sent every round. This change makes it
smaller: `find` is one new tool and thirteen retire, while `ref_kind` adds a short key to each
entity argument (about 150 in the largest ruleset, so on the order of 2 KB). It should still be
measured against the baseline rather than assumed. Putting entity `enum`s into tool schemas was
considered and rejected: a campaign with 40 characters across 100 tools would dwarf the current
payload for a list the model can already see in the prompt.

**Prompt size.** Refs in `world_state_text` are the only recurring cost, a few tokens per listed
entity. The lists that matter most (NPCs here, inventory, factions, roster) are already capped or
small.

**Backwards compatibility.** Campaigns are a versioned contract, so this is a major version with
a conversion step rather than a compatibility branch: see *Versioning and migration* above. Two
guidelines from `dev-process` apply — the bump is 6.0.0, and any residual compatibility code
carries a `BACKWARDS-COMPATIBILITY: 6` comment naming the version it is last relevant for.

**Behaviour change to watch.** Handle-only arguments are a cliff, not a slope: before this, a
reference that was nearly right usually worked. Now it is either a handle the GM was shown or an
error. That is the point, but it makes step 5 load-bearing and it should be measured in a live run
rather than assumed — if rounds per turn get worse, the cause is a missing handle in the prompt,
not the strictness itself.

## History

This document went through three rounds of design review. Nothing is left open: every point raised
during review is now a numbered decision above.

The second round settled the shape of `find` and the slug rules. Its most useful finding was that
one worry was unfounded: invented features cannot collide with ruleset ones, because
`custom_features.py:63-71` already prefixes their ids with `custom-`. That removed a precedence rule
and a creation-time refusal from the design.

The first round decided the core proposal. It replaced the earlier draft in three places worth
recording, because each was a reversal rather than a refinement:

* **Argument style.** The first draft kept the existing `name`/`location`/`item` arguments and
  accepted either a handle or a name, on the grounds that renaming would break user-supplied
  content that patches core tools. That content is tracker item 3 and is not shipped, so there is
  nothing in the wild to break, and handle-only is worth the ~348 content definitions it costs.
* **Duplicate names.** The first draft treated unique display names as validation to be deleted.
  They are not: the players refer to characters and places by name, so uniqueness stays and the
  dead-end refusal is fixed with a `rename` tool instead.
* **Content ids.** The first draft left open whether content ids should be normalized to match
  handles. They should not — they are load-bearing in saved campaigns and would be in user content,
  so only the display convention is shared.

## Implementation

Shipped on `ref-6` as Cygnus Loom 6.0.0. Where the code lands against this plan:

| Plan | Where it lives |
| --- | --- |
| Handle per entity | `services/refs.py` — `slug`, `RefRegistry`, `resolve`, `RefError`, `sync` |
| Refs on state | `ref: str` and `kind_of` on every entity in `services/state.py` |
| Replay allocation | `refs.sync` at the end of every fold, honouring `state.stored_refs` |
| Handle in the log | `ref` on every creation payload, claimed by the create and kept by the fold; `CREATION_KINDS` in `services/refs.py` says which events may stamp one, and `campaign_migrations/v5.py` uses the same list |
| `ref` arguments | `ref_kind` / `ref_as` in the ruleset JSON; `_resolve_refs` in `services/tools.py`, for a single argument, a plain array of handles, and an array of objects |
| Nested references | `stage_encounter.roster[].name`, `cast_spell.targets[]`, `resolve_hazard.targets[]` |
| `find` | `services/find.py`, `WorldTools.find`, declared `"lookup": true` |
| Retired searches | the six `search_*` and the seven `list_*` entity tools |
| Handles in the prompt | NPCs, hirelings, the party, the roster, carried items, factions and their assets, storylines, clocks, and threats in `world_state_text`, each as `Name [ref]`; the NPC combat lines too; every entity view a tool returns carries its `ref` |
| A create answers with the handle | `_made` in `services/world_support.py`, `item_handle` in `services/inventory.py`: a place, character, road, map, object, or carried item comes back with the handle it was given |
| The contract, in words | one sentence in `STATE_INSTRUCTION` (`services/prompts.py`): a tool that acts on something already in the campaign takes its ref, the orientation gives it as `Brenna [brenna]`, and `find` gives one for anything else |
| Rename | `character.renamed` / `location.renamed`, `WorldTools.rename`, `state.rename` |
| 6.0 | `CAMPAIGN_MAJOR_VERSION = 6`, `campaign_migrations/v5.py`, stale fold cache dropped |

Two boundaries are deliberate and worth stating, because they look like omissions:

* **Services still take display names.** A ref is resolved at the tool boundary, and the handler
  receives the entity's current name. That is what makes the change a contract change rather than a
  rewrite of every service: the model can only ever pass a handle, while the engine's internals keep
  the names the log has always used. The finders named in *What gets deleted* therefore remain as
  internal plumbing; what is gone is the fuzzy matching on the model's path. The one exception is
  `rename`, which needs identity rather than a name and so takes a ref all the way down.
* **State keeps names; the entity's `ref` field carries identity.** `Character.location`,
  `Place.parent`, the encounter's `order`, `cells`, and `sides`, and an NPC's last known place all
  still hold the display name. They are what the player reads, they are what the narration is
  written from, and decision 14 says nothing the player sees depends on a handle. Identity travels
  on the entity itself (`state.characters[ref].ref`), which is what `rename` uses to keep a handle
  stable without rewriting the log.

**Tests pass handles, one call site at a time.** `tests/factories.py:handle_of(app, campaign_id,
name)` returns an entity's handle, and every scripted tool call names the entity through it, so what
a test asserts about is written next to the call rather than hidden in a fixture. There is no
translation layer between the script and the engine: a scripted `{"name": "Brin Gallowcap"}` would
reach the resolver as a name and be refused, which is exactly the failure a real model would see.
`test_a_rename_refuses_an_unknown_ref` and the resolver's own error text pin down that there is no
name fallback.

### Where this stops short

Step 2 asked for the encounter's `order`, `cells`, `sides`, and `acting` to be keyed by handle
too. They are still keyed by the participant's display name, and the reason is in decision 5:
a participant is a character, character names are unique, so `name_key(participant)` already
names exactly one thing. Keying those four by handle would touch some two hundred lines of the
combat turn machinery and change no outcome — and the rename it would protect against is already
covered, because `state._rename_character_references` rewrites all four when a name changes, which
`test_renaming_a_participant_carries_their_place_in_the_fight` pins down (and which caught four
writes to frozen records that nothing had reached before). What is left keyed by name is engine
bookkeeping that never reaches the model as an argument.

The one thing the plan asks for that only a person can sign off on is the live-session
checkpoint: a real model given a fresh 6.0 campaign and a converted 5.6 campaign, played for a
full turn, watching rounds per turn and reference errors per turn against the 5.6 baseline. The
automated half of that is in place — `tests/test_campaign_migrations.py` exports a 5.x campaign,
converts it, and asserts the converted campaign is ready to play (its encounter is waiting on the
right character, its handles are stamped in log order) — and the behavioural half is recorded
below.

### The live checkpoint

Two live sessions ran against `deepseek/deepseek-flash` through the real UI: a fresh 6.0 campaign
played for a full opening and then five turns, and a second campaign that reached a staged
encounter and fought it to a kill. Between them: world creation, four NPCs, three storylines, a
local map, movement, an ability check rolled by the player, dialogue, notes, a rename-free NPC
update, initiative, a full attack, and the end of the encounter. **No turn failed and no action
was lost.** Every entity call the engine refused, the GM retried in the next round with the
handle it had been told, and the story moved on.

Three findings came out of it, all fixed:

* **A create did not answer with the handle of what it made.** Places, characters, roads, maps,
  objects, and carried items returned the new thing's name only, which is why the GM addressed a
  village it had just invented by name in the next turn and was refused. Clocks, threats,
  storylines, factions, projects, vehicles, and improvements already answered with theirs; the
  family that creates the map and the cast now does too, and `_made` reads the handle back from
  the fold rather than deriving it a second time.
* **The prompt told the GM that a same-round ref was safe.** That sentence was true while tools
  took names and false the moment they took handles, because a ref only exists once the round's
  results come back. One live round made four NPCs and a storyline naming all four; every handle
  in it was refused. The instruction now says the ref arrives with the results, so acting on
  something you are making belongs in the next round.
* **`place_object`'s object name was marked as a `place` ref.** The bulk marking of 270 arguments
  took the property called `name` on the tool whose `name` means the new object, so a live round
  could not place a tally stick: the tool layer resolved the object's own name as a place and
  refused it with the list of places. Every marked argument was then checked against the
  description it had before marking, and this was the only one that meant a new thing. The tool
  layer is now exercised in a test, because calling the service directly never reaches the code
  that resolves refs and so never showed the bug.

What is left is the model's habit rather than the engine's arithmetic: roughly one entity call in
three writes the display name first. The refusal now names the handle that was meant — `there is
no character with ref 'Corin Sedge'; the character 'Corin Sedge' is 'corin-sedge'` — so the
correction is one call rather than another guess. A fuzzy match is still not on the table: a
handle is exact, and a near miss only points at a handle that already exists.

Two more turns found the two faults that mattered most, both invisible to the tests as written:

* **The handle was derived on every fold instead of written into the log.** A campaign named a
  note after its village and then made the village; the note held `slatecombe` for the rest of
  the turn, and the next fold handed it to the place. Every ref the GM had been given stopped
  naming what it named, and a server restart could do it to a whole campaign. The creation events
  already had a `ref` field and the fold already honoured one; nothing filled it. Every create
  now claims its handle as it records the event, the fold keeps it, and `CREATION_KINDS` in
  `services/refs.py` is the one list of which events may stamp one — shared with the 5→6
  conversion, so both allocate in log order. `test_a_handle_does_not_move_when_the_log_is_folded_
  again` and `test_every_kind_keeps_its_handle_across_a_cold_fold` pin it, and a live restart now
  gives back the same 26 handles it had before.
* **`rename` was handed the display name.** Every other ref argument reaches its handler as the
  name it names, which is what keeps this change at the tool boundary; rename changes that name,
  so a handler given one cannot find the thing to change. The GM asked to be renamed three times
  and got `there is no character or place with ref 'Wren'` for the very character it was naming,
  then went looking for a character field instead. A `ref` argument marked `pass_ref` is resolved
  and then handed over as the handle, exactly as the plan's note on rename always said.

Two smaller things the sessions turned up are fixed too: a resource refusal that read "cannot
spend a action" now says "an action", and a world that draws no roads says so in the refusal
instead of naming "none" as its road kinds — three separate sessions had the GM guess trail,
road, and path at it. `place_object` was also fixed on the evidence: its object name was marked
as a place ref, so no object could be placed unless it happened to be named after a place.

A later Q/A pass over a converted 5.x campaign and a fresh one found one more argument taken too
strictly: `buy_item`, `give_item`, and `place_object` had their item argument marked as a
catalogue ref, so an item no rule set lists could not be bought or given. A shop visit spent
seven calls being refused for rope and a lantern the trader plainly sold. The catalogue is a
convenience — a character can name any item and its price — so those three take a name again, and
`equip_armor`, whose argument names what the character carries, is a `carried_item`.


## The refused-call budget

Handle-only arguments cost a call every time the model writes a display name, and the live
sessions showed it writing one about a third of the time however plainly the instruction asked
for a ref. The prompt cannot fix that alone: the model reads "Brenna [brenna]" in the state and
still writes `Brenna`, because a name is what the fiction calls her. So the engine changed on
three counts, each measured against the same four-turn script — ask a villager where the shrine
is and walk there; ask the shrine-keeper what troubles the vale; buy a lantern and fifty feet of
rope; walk the causeway to see the shifted border stone — run on a fresh campaign per build.

| Build | Tool calls | Refused | Rate |
| --- | --- | --- | --- |
| 6.0.0 as shipped | 91 | 24 | 26% |
| result repeats the handles it used | 91 | 18 | 20% |
| ...and a unique name resolves | 83 | 7 | 8% |
| ...and the schema names what it wants | 72–78 | 7–8 | 9% |

The three changes, in the order they paid:

* **A tool's result repeats the handles it used.** `ToolRun` carries `refs`, and the message the
  model reads ends with `"refs": {"name": "galen", "location": "the-inn"}`. The instruction then
  says to copy them forward. This alone did not stop the slips, but it is what makes them cheap to
  correct, and it is what the unique-name rule resolves against.
* **A name that names one thing of that kind resolves; several are refused with their handles.**
  This is the amendment to decision 2. `RefError` still guards every ambiguity — two characters
  called Wren are refused and both handles are named — but the common case, a display name the
  campaign holds once, no longer costs a round. Every ref refusal the fourth run produced was an
  invented thing, not a slip: the GM named a character it never made.
* **The schema names what the engine will accept.** A live turn lost two calls to `find` for
  `kind: location` where the engine says `place`; the kind list is twenty-one values, one over the
  line at which the wire schema drops an `enum`, so the model never saw the list. The line moved to
  twenty-four, which is still far below a rule set's content ids. `create_region`'s terrain now
  points at `map_options` for its ids after a model invented "marsh", and both setting-fact
  descriptions state the four-hundred-character bound they are refused at.

Two calls in that same run went to `create_road` in a rule set that defined no road kinds, so the
call could never succeed, and the core map prompt was telling the GM to make it. Only `hordes` draws
roads, so roads are a rule set capability: core authors the tools and the paragraph that describes
them, both ask for `roads`, and a rule set opts in by declaring it and defining its kinds. A world
that draws none is never told about a road and is never offered the tool, which is one refusal
fewer rather than one refusal better explained.

What is left is planning, not vocabulary: three `create_location` calls in one turn landed outside
the region the GM had just drawn, and the prompt's copy of the rule is already exact. Those cost a
call each, and the refusal says which region to draw, so the story still moves.
