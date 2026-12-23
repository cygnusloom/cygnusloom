"""People: NPCs, hirelings, monsters, and the queries that read them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cygnusloom.content.character import (
    choice_options,
)
from cygnusloom.services import hireling_levels
from cygnusloom.services.character_fields import (
    MAX_FIELD_TEXT,
    MAX_PRONOUNS,
    is_pronouns_detail,
    reserved_detail,
)
from cygnusloom.services.common import (
    InvalidInput,
    bounded_text,
    session_scope,
)
from cygnusloom.services.events import (
    CharacterFieldSet,
    CharacterPronounsSet,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.inventory import tracks_inventory
from cygnusloom.services.peoples import majority_species_name, npc_species
from cygnusloom.services.views import (
    _place_named,
    get_statblock,
    speaker_profile,
)
from cygnusloom.services.world_support import *


class PeopleMixin:
    def create_npc(
        self,
        name: str,
        location: str,
        description: str,
        personality: str | None = None,
        accent: str | None = None,
        quirks: Sequence[str] | None = None,
        character: Mapping[str, Any] | None = None,
        force: bool = False,
        hp_tier: str | None = None,
        pronouns: str | None = None,
        important: bool = False,
        armor: int | None = None,
        attacks: Sequence[Mapping[str, Any]] | None = None,
        summary: str | None = None,
        species: str | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            people = ""
            if species is not None:
                people = npc_species(self.species, species)
            else:
                # An NPC is of the place's majority people unless the GM says otherwise.
                where = _place_named(load_state(db, self.campaign_id), location)
                people = majority_species_name(
                    self.species, where.majority_species or ""
                )
            result = create_npc(
                db,
                self.campaign_id,
                self.tables,
                self.rng,
                self.character,
                name,
                location,
                description,
                personality,
                accent,
                quirks,
                character,
                monsters=self.monsters,
                force=force,
                plus=self.plus,
                npc_hp=self.npc_hp,
                npc_hp_stat=self.npc_hp_stat,
                hp_tier=hp_tier,
                pronouns=pronouns,
                important=important,
                species=people,
                template=template,
            )
            if result["statblock"] is None:
                self._initialize_generated_defense(db, name)
            if armor is not None or attacks is not None:
                update_npc(
                    db,
                    self.campaign_id,
                    self.character,
                    self.rng,
                    name,
                    armor=armor,
                    attacks=attacks,
                    armor_max=self.combat.armor_max if self.combat else 0,
                    defense_base=self.combat.defense_base if self.combat else 0,
                    plus=self.plus,
                )
                result["armed"] = True
            if summary is not None:
                describe_character(db, self.campaign_id, name, summary)
                result["summary"] = summary
            db.commit()
            return result

    def hire_hireling(
        self,
        name: str,
        employer: str,
        wage: int,
        description: str,
        personality: str | None = None,
        accent: str | None = None,
        quirks: Sequence[str] | None = None,
        character: Mapping[str, Any] | None = None,
        pronouns: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = hire_hireling(
                db,
                self.campaign_id,
                self.tables,
                self.rng,
                self.character,
                name,
                employer,
                wage,
                description,
                personality,
                accent,
                quirks,
                character,
                pronouns=pronouns,
                plus=self.plus,
                level_ups=self.level_ups,
                avoid_repeats=self.starting_party,
            )
            self._initialize_generated_defense(db, name)
            db.commit()
        hireling_levels.sync_employer(self, employer)
        return result

    def hire_existing_npc(
        self,
        name: str,
        employer: str,
        wage: int,
        character: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = hire_existing_npc(
                db,
                self.campaign_id,
                self.character,
                self.rng,
                name,
                employer,
                wage,
                character,
                plus=self.plus,
                level_ups=self.level_ups,
            )
            self._initialize_generated_defense(db, name)
            db.commit()
        hireling_levels.sync_employer(self, employer)
        return result

    def set_hireling_wage(self, name: str, wage: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return set_hireling_wage(db, self.campaign_id, name, wage)

    def promote_hireling(self, name: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return promote_hireling(db, self.campaign_id, name)

    def dismiss_hireling(self, name: str, cause: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return dismiss_hireling(db, self.campaign_id, name, cause)

    def update_npc(
        self,
        name: str,
        description: str | None = None,
        personality: str | None = None,
        accent: str | None = None,
        quirks: Sequence[str] | None = None,
        character: Mapping[str, Any] | None = None,
        armor: int | None = None,
        attacks: Sequence[Mapping[str, Any]] | None = None,
        species: str | None = None,
        pronouns: str | None = None,
        hp_tier: str | None = None,
    ) -> dict[str, Any]:
        people = None if species is None else npc_species(self.species, species)
        with session_scope(self.engine) as db:
            result = update_npc(
                db,
                self.campaign_id,
                self.character,
                self.rng,
                name,
                description,
                personality,
                accent,
                quirks,
                character,
                armor,
                attacks,
                armor_max=self.combat.armor_max if self.combat else 0,
                defense_base=self.combat.defense_base if self.combat else 0,
                plus=self.plus,
                species=people,
                pronouns=pronouns,
                hp_tier=hp_tier,
                npc_hp=self.npc_hp,
                npc_hp_stat=self.npc_hp_stat,
            )
            if result["statted"] and armor is None:
                self._initialize_generated_defense(db, name)
            db.commit()
            return result

    def update_npc_knowledge(
        self,
        name: str,
        description: str | None = None,
        personality: str | None = None,
        accent: str | None = None,
        quirks: Sequence[str] | None = None,
        pronouns: str | None = None,
        relationship: str | None = None,
        location: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return update_npc_knowledge(
                db,
                self.campaign_id,
                name,
                description=description,
                personality=personality,
                accent=accent,
                quirks=quirks,
                pronouns=pronouns,
                relationship=relationship,
                location=location,
            )

    def describe_character(self, name: str, summary: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return describe_character(db, self.campaign_id, name, summary)

    def set_character_field(
        self, name: str, field: str, value: str, force: bool = False
    ) -> dict[str, Any]:
        """Set one of the rule set's character fields, such as a student's College, or the
        character's pronouns. `force` allows a field the rule set does not define, for a
        story-only label; it never lets a label shadow a detail the engine stores itself."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            wanted = field.strip()
            found = self.character.fields.get(wanted)
            if found is None:
                found = next(
                    (
                        entry
                        for entry in self.character.fields.values()
                        if entry.name.casefold() == wanted.casefold()
                    ),
                    None,
                )
            field_id = found.id if found is not None else wanted
            label = found.name if found is not None else wanted
            text = bounded_text(value, "value", MAX_FIELD_TEXT).strip() if value else ""
            if is_pronouns_detail(field_id, label):
                text = bounded_text(text, "pronouns", MAX_PRONOUNS) if text else ""
                record(
                    db,
                    self.campaign_id,
                    CharacterPronounsSet(name=character.name, pronouns=text),
                )
                db.commit()
                return {"character": character.name, "field": "pronouns", "value": text}
            if found is None:
                reserved = reserved_detail(self.character, field_id, label)
                if reserved:
                    # A story-only label may not shadow an engine detail such as the
                    # description, a counter, or a stat. A field the rule set defines is
                    # allowed even when it shares a name: WWN's player Personality and Accent
                    # fields are the character's own, not the NPC's traits.
                    raise InvalidInput(f"{label!r} is not a character field; {reserved}")
                if not force:
                    raise InvalidInput(
                        f"there is no character field named {field!r}; use one of "
                        f"{sorted(self.character.fields)}"
                    )
            record(
                db,
                self.campaign_id,
                CharacterFieldSet(
                    name=character.name,
                    field=field_id,
                    label=label,
                    value=text,
                ),
            )
            db.commit()
            return {"character": character.name, "field": field_id, "value": text}

    def delete_npc(self, name: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return delete_npc(db, self.campaign_id, name)

    def create_monster(
        self,
        name: str,
        location: str,
        description: str | None = None,
        template: str | None = None,
        stats: Mapping[str, int | None] | None = None,
        armor: int | None = None,
        attacks: Sequence[Mapping[str, Any]] | None = None,
        force: bool = False,
        detachment: bool | None = None,
        rules: Sequence[str] | None = None,
        attacks_per_action: int | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return create_monster(
                db,
                self.campaign_id,
                self.monsters,
                self.character,
                name,
                location,
                description,
                template,
                stats or {},
                armor,
                attacks,
                armor_max=self.combat.armor_max if self.combat else 0,
                force=force,
                detachment=detachment,
                rules=rules,
                attacks_per_action=attacks_per_action,
            )

    def search_monster(self, query: str) -> dict[str, list[dict[str, Any]]]:
        return search_monster(self.monsters, query)

    def search_npc(self, query: str) -> dict[str, list[dict[str, Any]]]:
        with session_scope(self.engine) as db:
            return search_npc(load_state(db, self.campaign_id), query)

    def get_statblock(self, name: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return get_statblock(
                load_state(db, self.campaign_id),
                name,
                self.character,
                self.combat,
                self.conditions,
                self.inventory,
                self.hooks,
                self.counters,
                track_inventory=tracks_inventory(db, self.campaign_id),
                currency=self.marketplace.currency if self.marketplace else "",
                monsters=self.monsters,
            )

    def character_options(self, field: str | None = None) -> dict[str, Any]:
        return choice_options(self.character, field)

    def speaker_profile(self, name: str) -> str:
        with session_scope(self.engine) as db:
            return speaker_profile(load_state(db, self.campaign_id), name, self.character)

    def speaker_at_player(self, name: str) -> bool:
        with session_scope(self.engine) as db:
            return speaker_at_player(load_state(db, self.campaign_id), name)
