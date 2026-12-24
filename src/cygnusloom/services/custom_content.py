"""JSON content the GM invents for one campaign.

A campaign may add any data-only content definition the rule set's loaders understand: a
feature, item, condition, move, monster, vehicle, species, table, rule, and so on. Definitions
live in the campaign event log, keyed ``type:id``, and layer over the campaign's rule set for
every GM turn, view, lookup, and compendium. Standard content keeps its id; a custom definition
must use a new one. ``content.custom_guides`` is the GM-facing documentation for these types.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import Session

from cygnusloom.content import custom_guides
from cygnusloom.content.definitions import ContentError, Definition
from cygnusloom.content.library import ContentLibrary, RuleSet, WorldContent
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    CustomContentRemoved,
    CustomContentSaved,
    FeatureLearned,
    load_state,
    name_key,
    record,
)

META_KEYS = frozenset({"extends", "patch", "remove", "disabled"})
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _kind(kind: object) -> str:
    """The canonical custom content type, or an InvalidInput explaining what is unavailable."""
    if not isinstance(kind, str) or not kind.strip():
        raise InvalidInput("a definition needs a non-empty string 'type'")
    guide = custom_guides.guide(kind)
    if guide is not None:
        return guide.kind
    detail = custom_guides.describe_text(kind)
    raise InvalidInput(detail)


def _identifier(value: object) -> str:
    """A non-empty content id that is safe as half a state key."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput("a definition needs a non-empty string 'id'")
    ident = value.strip()
    if not ID_PATTERN.fullmatch(ident):
        raise InvalidInput(
            f"the id {ident!r} must use letters, digits, hyphens, underscores, or dots, and "
            "start with a letter or digit"
        )
    return ident


def _json_copy(data: Mapping[str, Any], label: str) -> dict[str, Any]:
    """A deep, JSON-safe copy of a definition."""
    try:
        encoded = json.dumps(data, allow_nan=False)
        copied = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"{label}: the definition must be plain JSON: {exc}") from exc
    if not isinstance(copied, dict):
        raise InvalidInput(f"{label}: the definition must be a JSON object")
    return copied


def normalize_definition(definition: object) -> tuple[str, str, dict[str, Any]]:
    """Validate the definition envelope and return its canonical type, id, and JSON data."""
    if not isinstance(definition, Mapping):
        raise InvalidInput("a custom content definition must be a JSON object")
    kind = _kind(definition.get("type"))
    ident = _identifier(definition.get("id"))
    label = f"custom {kind} {ident!r}"
    data = _json_copy(definition, label)
    # Normalize capitalization of the type to the guide's canonical form.
    data["type"] = kind
    data["id"] = ident
    meta = sorted(set(data) & META_KEYS)
    if meta:
        names = ", ".join(repr(name) for name in meta)
        raise InvalidInput(
            f"{label}: custom definitions cannot use {names}; create a new definition "
            "with a new id instead"
        )
    return kind, ident, data


def _definition_key(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def definitions_from_state(state: Any) -> list[Definition]:
    """Every campaign custom definition in the folded state, sorted by type and id."""
    definitions: list[Definition] = []
    for key in sorted(getattr(state, "custom_content", {})):
        data = state.custom_content[key]
        if not isinstance(data, Mapping):
            continue
        kind, ident = data.get("type"), data.get("id")
        if not isinstance(kind, str) or not isinstance(ident, str):
            continue
        definitions.append(Definition(type=kind, id=ident, data=copy.deepcopy(dict(data))))
    definitions.sort(key=lambda item: (item.type, item.id))
    return definitions


def encode_rule_set_snapshot(rule_set: RuleSet) -> str:
    """A campaign-column JSON snapshot of a library rule set's resolved definitions."""
    return json.dumps(
        {
            "definitions": [dict(definition.data) for definition in rule_set.definitions],
            "lineage": list(rule_set.family()),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def encode_world_snapshot(definitions: Sequence[Definition]) -> str:
    """A campaign-column JSON snapshot of a library world's definitions."""
    return json.dumps(
        {"definitions": [dict(definition.data) for definition in definitions]},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_snapshot(raw: str) -> tuple[list[Definition], tuple[str, ...]]:
    """Parse a campaign snapshot column into definitions and a rule-set lineage."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ContentError(f"the snapshot is not valid JSON: {exc}") from exc
    lineage: tuple[str, ...] = ()
    if isinstance(data, Mapping):
        raw_definitions = data.get("definitions", [])
        raw_lineage = data.get("lineage", [])
        if isinstance(raw_lineage, list):
            lineage = tuple(str(item) for item in raw_lineage if str(item).strip())
    else:
        raw_definitions = data
    if not isinstance(raw_definitions, list):
        raise ContentError("a snapshot must hold a definitions list")
    definitions: list[Definition] = []
    for item in raw_definitions:
        if not isinstance(item, Mapping):
            raise ContentError("a snapshot definition must be an object")
        kind, ident = item.get("type"), item.get("id")
        if not isinstance(kind, str) or not isinstance(ident, str) or not kind or not ident:
            raise ContentError("a snapshot definition needs string type and id")
        definitions.append(Definition(type=kind, id=ident, data=dict(item)))
    return definitions, lineage


def rule_set_from_snapshot(library: ContentLibrary, rule_set_id: str, raw: str) -> RuleSet:
    """Build a campaign's copied rule set from its snapshot column."""
    definitions, lineage = _decode_snapshot(raw)
    return library.rule_set_snapshot(rule_set_id, definitions, lineage)


def world_template_from_snapshot(library: ContentLibrary, world_id: str, raw: str) -> Any:
    """Build a campaign's copied world template from its snapshot column."""
    definitions, _lineage = _decode_snapshot(raw)
    return library.world_template_snapshot(world_id, definitions)


def campaign_rule_set_base(library: ContentLibrary, campaign: Any) -> RuleSet | None:
    """The campaign's base rule set: its copied snapshot, or the bundled rule set by id."""
    raw = getattr(campaign, "rule_set_bundle", "") or ""
    if raw:
        try:
            return rule_set_from_snapshot(library, campaign.rule_set, raw)
        except ContentError:
            return None
    return library.rule_sets.get(campaign.rule_set)


def setting_template_for_campaign(library: ContentLibrary, campaign: Any) -> Any:
    """The campaign's world or module template, using its copied snapshot when present."""
    raw = getattr(campaign, "world_bundle", "") or ""
    if raw:
        return world_template_from_snapshot(library, campaign.world_template, raw)
    return library.setting_template(campaign.world_template)


def effective_rule_set(library: ContentLibrary, campaign: Any, state: Any) -> RuleSet:
    """The campaign's rule set with its custom definitions layered over it."""
    resolved = rule_set_for_campaign(library, campaign, state)
    if resolved is None:
        raise InvalidInput("that campaign's rule set is no longer available")
    return resolved


def rule_set_for(
    library: ContentLibrary,
    rule_set_id: str,
    state: Any,
    *,
    base_rule_set: RuleSet | None = None,
) -> RuleSet:
    """A base rule set with a campaign state's custom definitions layered over it."""
    base = base_rule_set if base_rule_set is not None else library.rule_sets[rule_set_id]
    return library.rule_set_with_base(base, definitions_from_state(state))


def rule_set_without_custom(
    library: ContentLibrary, effective: RuleSet, state: Any
) -> RuleSet:
    """Recover the base rule set from an effective one by dropping state custom definitions."""
    custom_keys = {(item.type, item.id) for item in definitions_from_state(state)}
    if not custom_keys:
        return effective
    remaining = tuple(
        definition
        for definition in effective.definitions
        if (definition.type, definition.id) not in custom_keys
    )
    if not remaining:
        return effective
    try:
        return library.rule_set_snapshot(effective.id, remaining, effective.family())
    except ContentError:
        return effective


def effective_world_content(
    library: ContentLibrary,
    campaign: Any,
    state: Any,
    rule_set: RuleSet | None = None,
) -> WorldContent:
    """The campaign's world content checked against its effective rule set."""
    template = setting_template_for_campaign(library, campaign)
    if rule_set is None:
        rule_set = rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        raise InvalidInput("that campaign's rule set is no longer available")
    return library.world_content_for_rule_set(template, rule_set)


def rule_set_for_campaign(
    library: ContentLibrary,
    campaign: Any,
    state: Any | None = None,
    *,
    db: Session | None = None,
) -> RuleSet | None:
    """A campaign's effective rule set, or None when its base rule set is gone."""
    base = campaign_rule_set_base(library, campaign)
    if base is None:
        return None
    if state is None:
        if db is None:
            raise InvalidInput("a campaign state or database session is required")
        state = load_state(db, campaign.id)
    return rule_set_for(library, campaign.rule_set, state, base_rule_set=base)


def world_content_for_campaign(
    library: ContentLibrary,
    campaign: Any,
    state: Any | None = None,
    *,
    db: Session | None = None,
    rule_set: RuleSet | None = None,
) -> WorldContent:
    """A campaign's world content checked against its effective rule set."""
    if state is None:
        if db is None:
            raise InvalidInput("a campaign state or database session is required")
        state = load_state(db, campaign.id)
    if rule_set is None:
        rule_set = rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        raise InvalidInput("that campaign's rule set is no longer available")
    return library.world_content_for_rule_set(
        setting_template_for_campaign(library, campaign), rule_set
    )


def _standard_keys_for(rule_set: RuleSet) -> set[tuple[str, str]]:
    return {(definition.type, definition.id) for definition in rule_set.definitions}


def _standard_keys(
    library: ContentLibrary,
    rule_set_id: str,
    *,
    base_rule_set: RuleSet | None = None,
) -> set[tuple[str, str]]:
    base = base_rule_set if base_rule_set is not None else library.rule_sets[rule_set_id]
    return _standard_keys_for(base)


def _validate_effective(
    library: ContentLibrary,
    rule_set_id: str,
    definitions: Sequence[Definition],
    label: str,
    *,
    base_rule_set: RuleSet | None = None,
) -> RuleSet:
    base = base_rule_set if base_rule_set is not None else library.rule_sets[rule_set_id]
    try:
        return library.rule_set_with_base(base, definitions)
    except ContentError as exc:
        raise InvalidInput(f"{label}: {exc}") from exc


def _saved_view(kind: str, ident: str, data: dict[str, Any], created: bool) -> dict[str, Any]:
    name = data.get("name") or data.get("label") or data.get("text") or ident
    return {
        "type": kind,
        "id": ident,
        "name": name,
        "created": created,
        "definition": copy.deepcopy(data),
        "note": (
            f"The campaign now has custom {kind} {ident!r}; every GM lookup, view, and "
            "compendium entry sees it."
        ),
    }


def create_custom_content(
    db: Session,
    campaign_id: int,
    library: ContentLibrary,
    rule_set_id: str,
    definition: object,
    *,
    base_rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Add one new custom definition for the campaign."""
    kind, ident, data = normalize_definition(definition)
    key = _definition_key(kind, ident)
    state = load_state(db, campaign_id)
    if key in state.custom_content:
        raise InvalidInput(
            f"this campaign already has custom {kind} {ident!r}; use update_custom_content "
            "to change it"
        )
    if (kind, ident) in _standard_keys(library, rule_set_id, base_rule_set=base_rule_set):
        raise InvalidInput(
            f"a standard {kind} named {ident!r} already exists in the rule set; choose a new "
            "id so the custom definition does not collide with standard content"
        )
    definitions = [*definitions_from_state(state), Definition(type=kind, id=ident, data=data)]
    _validate_effective(
        library,
        rule_set_id,
        definitions,
        f"custom {kind} {ident!r}",
        base_rule_set=base_rule_set,
    )
    record(db, campaign_id, CustomContentSaved(definition=data, created=True))
    db.commit()
    return _saved_view(kind, ident, data, True)


def update_custom_content(
    db: Session,
    campaign_id: int,
    library: ContentLibrary,
    rule_set_id: str,
    definition: object,
    *,
    base_rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Replace an existing campaign custom definition with a revised one."""
    kind, ident, data = normalize_definition(definition)
    key = _definition_key(kind, ident)
    state = load_state(db, campaign_id)
    if key not in state.custom_content:
        if (kind, ident) in _standard_keys(library, rule_set_id, base_rule_set=base_rule_set):
            raise InvalidInput(
                f"{kind} {ident!r} is standard content, not a campaign custom definition; "
                "create a new definition with a new id instead"
            )
        raise InvalidInput(
            f"this campaign has no custom {kind} {ident!r}; use create_custom_content first"
        )
    definitions = [
        Definition(type=item.type, id=item.id, data=item.data)
        for item in definitions_from_state(state)
        if (item.type, item.id) != (kind, ident)
    ]
    definitions.append(Definition(type=kind, id=ident, data=data))
    _validate_effective(
        library,
        rule_set_id,
        definitions,
        f"custom {kind} {ident!r}",
        base_rule_set=base_rule_set,
    )
    record(db, campaign_id, CustomContentSaved(definition=data, created=False))
    db.commit()
    return _saved_view(kind, ident, data, False)


def delete_custom_content(
    db: Session,
    campaign_id: int,
    library: ContentLibrary,
    rule_set_id: str,
    kind: str,
    ident: str,
    *,
    base_rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Remove one campaign custom definition."""
    canonical = _kind(kind)
    ident = _identifier(ident)
    key = _definition_key(canonical, ident)
    state = load_state(db, campaign_id)
    existing = state.custom_content.get(key)
    if existing is None:
        raise InvalidInput(f"this campaign has no custom {canonical} {ident!r}")
    if canonical == "feature":
        holders = sorted(
            character.name for character in state.characters.values() if ident in character.features
        )
        if holders:
            raise InvalidInput(
                f"{', '.join(holders)} still knows {existing.get('name') or ident!r}; "
                "update the feature instead of deleting it"
            )
    if canonical == "template":
        holders = sorted(
            character.name
            for character in state.characters.values()
            if ident in character.templates.values()
        )
        if holders:
            raise InvalidInput(
                f"{', '.join(holders)} still uses {existing.get('name') or ident!r}; "
                "update the template instead of deleting it"
            )
    remaining = [
        Definition(type=item.type, id=item.id, data=item.data)
        for item in definitions_from_state(state)
        if (item.type, item.id) != (canonical, ident)
    ]
    _validate_effective(
        library,
        rule_set_id,
        remaining,
        f"removing custom {canonical} {ident!r}",
        base_rule_set=base_rule_set,
    )
    record(
        db,
        campaign_id,
        CustomContentRemoved(content_type=canonical, content_id=ident),
    )
    db.commit()
    name = existing.get("name") or existing.get("label") or existing.get("text") or ident
    return {
        "type": canonical,
        "id": ident,
        "name": name,
        "removed": True,
    }


def resolve_import_batch(
    library: ContentLibrary,
    base_rule_set: RuleSet,
    existing: Sequence[Definition],
    definitions: Sequence[object],
) -> tuple[
    list[tuple[str, str, dict[str, Any]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Normalize and validate a batch of custom definitions against a base rule set.

    Returns the accepted ``(type, id, data)`` definitions, skipped entries, and failed entries.
    This is the shared validation used by campaign event imports and library compilation."""
    existing_custom = {(item.type, item.id) for item in existing}
    standard = _standard_keys_for(base_rule_set)
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    pending: list[tuple[str, str, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for raw in definitions:
        guessed = raw if isinstance(raw, Mapping) else {}
        raw_kind = str(guessed.get("type", ""))
        raw_id = str(guessed.get("id", ""))
        try:
            kind, ident, data = normalize_definition(raw)
        except InvalidInput as exc:
            failed.append({"type": raw_kind, "id": raw_id, "error": str(exc)})
            continue
        key = (kind, ident)
        if key in existing_custom:
            skipped.append({"type": kind, "id": ident, "reason": "already in this campaign"})
            continue
        if key in standard:
            skipped.append({"type": kind, "id": ident, "reason": "standard content"})
            continue
        if key in seen:
            skipped.append({"type": kind, "id": ident, "reason": "duplicate in this batch"})
            continue
        seen.add(key)
        pending.append((kind, ident, data))

    accepted: list[tuple[str, str, dict[str, Any]]] = []
    remaining = pending
    if remaining:
        combined = [
            *existing,
            *(Definition(type=kind, id=ident, data=data) for kind, ident, data in remaining),
        ]
        try:
            library.rule_set_with_base(base_rule_set, combined)
            accepted = list(remaining)
            remaining = []
        except ContentError:
            remaining = list(remaining)
    last_errors: dict[tuple[str, str], str] = {}
    accepted_defs = list(existing)
    while remaining:
        progressed = False
        deferred: list[tuple[str, str, dict[str, Any]]] = []
        for kind, ident, data in remaining:
            trial = [*accepted_defs, Definition(type=kind, id=ident, data=data)]
            try:
                library.rule_set_with_base(base_rule_set, trial)
            except ContentError as exc:
                last_errors[(kind, ident)] = str(exc)
                deferred.append((kind, ident, data))
                continue
            accepted.append((kind, ident, data))
            accepted_defs.append(Definition(type=kind, id=ident, data=data))
            progressed = True
        if not progressed:
            for kind, ident, _data in deferred:
                failed.append(
                    {
                        "type": kind,
                        "id": ident,
                        "error": last_errors.get((kind, ident), "invalid definition"),
                    }
                )
            break
        remaining = deferred
    return accepted, skipped, failed


def import_custom_definitions(
    db: Session,
    campaign_id: int,
    library: ContentLibrary,
    rule_set_id: str,
    definitions: Sequence[object],
    *,
    base_rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Add many custom definitions in one atomic batch, skipping duplicates and collecting
    validation errors instead of failing the whole batch.

    Each definition is validated against the campaign's effective rule set together with the
    others, so a template can reference features imported in the same batch. Invalid
    definitions are left out and reported; accepted definitions are recorded as one commit of
    ``CustomContentSaved`` events. Existing standard and custom definitions are never replaced.
    Returns ``added``, ``skipped``, and ``failed`` lists of compact result objects."""
    state = load_state(db, campaign_id)
    existing = definitions_from_state(state)
    base = base_rule_set if base_rule_set is not None else library.rule_sets[rule_set_id]
    accepted, skipped, failed = resolve_import_batch(library, base, existing, definitions)
    for kind, ident, data in accepted:
        record(db, campaign_id, CustomContentSaved(definition=data, created=True))
    if accepted:
        db.commit()
    added = [
        {
            "type": kind,
            "id": ident,
            "name": str(data.get("name") or data.get("label") or ident),
        }
        for kind, ident, data in accepted
    ]
    return {"added": added, "skipped": skipped, "failed": failed}


def list_custom_content(db: Session, campaign_id: int, kind: str = "") -> dict[str, Any]:
    """Every custom definition for the campaign, optionally narrowed to one type."""
    state = load_state(db, campaign_id)
    wanted = ""
    if kind.strip():
        guide = custom_guides.guide(kind)
        wanted = guide.kind if guide is not None else kind.strip()
    rows: list[dict[str, Any]] = []
    for key in sorted(getattr(state, "custom_content", {})):
        data = state.custom_content[key]
        if not isinstance(data, Mapping):
            continue
        if wanted and str(data.get("type", "")).casefold() != wanted.casefold():
            continue
        rows.append(copy.deepcopy(dict(data)))
    return {"count": len(rows), "definitions": rows}


def get_custom_content(db: Session, campaign_id: int, kind: str, ident: str) -> dict[str, Any]:
    """One campaign custom definition by type and id."""
    canonical = _kind(kind)
    ident = _identifier(ident)
    state = load_state(db, campaign_id)
    found = state.custom_content.get(_definition_key(canonical, ident))
    if found is None:
        raise InvalidInput(f"this campaign has no custom {canonical} {ident!r}")
    return {
        "type": canonical,
        "id": ident,
        "definition": copy.deepcopy(dict(found)),
    }


def grant_custom_feature(
    db: Session, campaign_id: int, character_name: str, feature: str
) -> dict[str, Any]:
    """Teach a character one of the campaign's custom feature definitions."""
    state = load_state(db, campaign_id)
    character = state.characters.get(name_key(character_name))
    if character is None:
        raise InvalidInput(f"there is no character named {character_name!r}")
    wanted = feature.strip()
    found: dict[str, Any] | None = None
    ident = ""
    for key in sorted(getattr(state, "custom_content", {})):
        data = state.custom_content[key]
        if not isinstance(data, Mapping) or data.get("type") != "feature":
            continue
        candidate_id = str(data.get("id", ""))
        candidate_name = str(data.get("name", ""))
        if (
            candidate_id.casefold() == wanted.casefold()
            or candidate_name.casefold() == wanted.casefold()
        ):
            found = dict(data)
            ident = candidate_id
            break
    if found is None:
        raise InvalidInput(
            f"this campaign has no custom feature named {feature!r}; create one with "
            "create_custom_content type feature first"
        )
    if ident in character.features:
        raise InvalidInput(f"{character.name} already knows {found.get('name') or ident}")
    record(
        db,
        campaign_id,
        FeatureLearned(
            name=character.name,
            feature=ident,
            feature_name=str(found.get("name") or ident),
            cause="custom content",
        ),
    )
    db.commit()
    return {
        "character": character.name,
        "feature": ident,
        "name": found.get("name") or ident,
        "learned": True,
        "note": "The character knows this custom feature now.",
    }


def custom_content_summary(state: Any) -> list[dict[str, str]]:
    """A compact list of the campaign's custom definitions for the GM's orientation."""
    rows: list[dict[str, str]] = []
    for key in sorted(getattr(state, "custom_content", {})):
        data = state.custom_content[key]
        if not isinstance(data, Mapping):
            continue
        kind, ident = str(data.get("type", "")), str(data.get("id", ""))
        name = data.get("name") or data.get("label") or data.get("text") or ident
        rows.append({"type": kind, "id": ident, "name": str(name)})
    return rows


__all__ = [
    "create_custom_content",
    "custom_content_summary",
    "definitions_from_state",
    "delete_custom_content",
    "effective_rule_set",
    "effective_world_content",
    "get_custom_content",
    "grant_custom_feature",
    "import_custom_definitions",
    "list_custom_content",
    "normalize_definition",
    "rule_set_for",
    "rule_set_for_campaign",
    "update_custom_content",
    "world_content_for_campaign",
]
