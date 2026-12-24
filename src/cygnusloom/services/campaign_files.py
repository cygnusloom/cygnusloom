"""Portable campaign files: one zstandard-compressed JSON document for everything a campaign
owns.

A campaign is its row plus its event log. Characters, maps, notes, objects, summaries, and
pending turns all live in that log, so an export is the row and every event, and an import
rebuilds them under a new owner. Event ids are local to a database, so an import allocates new
ones and rewrites the few payload fields that refer to another event.

An export is zstandard-compressed JSON named `*.json.zst`, which shrinks a big log by roughly
fifty times. Imports also accept the plain `*.json` files older versions wrote.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import MISSING, dataclass, fields
from datetime import datetime
from typing import Any

import zstandard
from sqlalchemy import Engine, select

from cygnusloom import CAMPAIGN_MAJOR_VERSION, __version__
from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import (
    ContentLibrary,
    effective_table_genres,
    effective_table_tones,
)
from cygnusloom.db.models import Campaign, CampaignDocument, Event, utcnow
from cygnusloom.services import custom_content
from cygnusloom.services import documents as documents_service
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.campaigns import (
    MAX_MODEL,
    MAX_NAME,
    MAX_SETTING,
    _exclusive,
    get_owned_campaign,
)
from cygnusloom.services.common import Conflict, InvalidInput, session_scope
from cygnusloom.services.events import EVENT_TYPES, Channel, GameEvent, load_state
from cygnusloom.services.names import next_campaign_label
from cygnusloom.services.sessions import as_utc

EXPORT_FORMAT = "cygnusloom.campaign"
EXPORT_VERSION = 1
EXPORT_SUFFIX = ".json.zst"
EXPORT_COMPRESSION_LEVEL = 10
MAX_IMPORT_EVENTS = 500_000
MAX_EXPORTED_DOCUMENTS = 32
MAX_COLUMN = 64
_SLUG = re.compile(r"[^a-z0-9]+")
_CHANNELS = {channel.value for channel in Channel}
# The zstandard frame magic. A file that starts with it is decompressed before parsing.
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


@dataclass(frozen=True)
class ImportResult:
    campaign: Campaign
    model_replaced: str = ""
    model_used: str = ""
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Entry:
    source_id: int
    seq: int
    kind: str
    payload: dict[str, Any]
    created_at: datetime
    channel: str
    # None for an event from another major version: the payload is kept verbatim but cannot be
    # decoded by this engine.
    cls: type[GameEvent] | None


def export_filename(campaign: Campaign) -> str:
    slug = _SLUG.sub("-", campaign.name.lower()).strip("-")[:40] or "campaign"
    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    return f"cygnusloom-{slug}-{stamp}{EXPORT_SUFFIX}"


def export_campaign(engine: Engine, owner_id: int, campaign_id: int) -> tuple[str, bytes]:
    """The campaign's file name and compressed bytes. Refused while its GM is still writing."""
    campaign = get_owned_campaign(engine, owner_id, campaign_id)
    with _exclusive(campaign_id), session_scope(engine) as db:
        rows = list(
            db.execute(
                select(Event).where(Event.campaign_id == campaign_id).order_by(Event.seq)
            ).scalars()
        )
        document_rows = list(
            db.execute(
                select(CampaignDocument)
                .where(CampaignDocument.campaign_id == campaign_id)
                .order_by(CampaignDocument.id)
            ).scalars()
        )
    events: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row.payload)
        except ValueError as exc:
            raise InvalidInput(f"event {row.id} has a malformed payload") from exc
        events.append(
            {
                "seq": row.seq,
                "id": row.id,
                "kind": row.kind,
                "channel": row.channel,
                "created_at": as_utc(row.created_at).isoformat(),
                "payload": payload,
            }
        )
    try:
        genres = json.loads(campaign.table_genres) if campaign.table_genres else []
    except ValueError:
        genres = []
    if not isinstance(genres, list):
        genres = []
    try:
        tones = json.loads(campaign.table_tones) if campaign.table_tones else []
    except ValueError:
        tones = []
    if not isinstance(tones, list):
        tones = []
    source_documents = []
    for row in document_rows:
        exported: dict[str, Any] = {
            "name": row.name,
            "kind": row.kind,
            "characters": row.characters,
            "sections": [section.as_dict() for section in documents_service.document_sections(row)],
            "text": row.text,
            "created_at": as_utc(row.created_at).isoformat(),
        }
        index = documents_service.document_index(row)
        if index.ready or index.error:
            exported["index"] = index.as_dict()
        source_documents.append(exported)
    document = {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": utcnow().isoformat(),
        "app_version": __version__,
        "source": {
            "campaign_id": campaign.id,
            "event_count": len(events),
            "last_event_id": events[-1]["id"] if events else 0,
        },
        "campaign": {
            "name": campaign.name,
            "world_template": campaign.world_template,
            "rule_set": campaign.rule_set,
            "rule_set_bundle": _snapshot_export(campaign.rule_set_bundle),
            "world_bundle": _snapshot_export(campaign.world_bundle),
            "major_version": campaign.major_version,
            "model": campaign.model,
            "setting": campaign.setting,
            "table_genres": genres,
            "table_tones": tones,
            "use_inventory_space": campaign.use_inventory_space,
            "use_survival_needs": campaign.use_survival_needs,
            "start_level": campaign.start_level,
            "follow_owner_level": campaign.follow_owner_level,
            "allow_respec": campaign.allow_respec,
            "gm_plays_hirelings": campaign.gm_plays_hirelings,
            "created_at": as_utc(campaign.created_at).isoformat(),
        },
        "documents": source_documents,
        "events": events,
    }
    payload = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = zstandard.ZstdCompressor(level=EXPORT_COMPRESSION_LEVEL).compress(payload)
    return export_filename(campaign), compressed


def import_campaign(
    engine: Engine,
    library: ContentLibrary,
    allowed_models: Iterable[str],
    default_model: str,
    owner_id: int,
    data: bytes,
) -> ImportResult:
    """Rebuild a campaign from an exported file, compressed or plain, under `owner_id`."""
    document = read_export(data)
    campaign_data, entries, major_version, source_documents = _read_document(document)
    config = _read_campaign(campaign_data, library)
    allowed = set(allowed_models)
    model = config["model"]
    model_replaced = ""
    warnings: list[str] = []
    if major_version != CAMPAIGN_MAJOR_VERSION:
        warnings.append(
            f"this campaign was made for Cygnus Loom {major_version}; it can be exported "
            f"but not played by Cygnus Loom {CAMPAIGN_MAJOR_VERSION}"
        )
    if model not in allowed:
        if default_model:
            model_replaced, model = model, default_model
        elif model:
            warnings.append(
                f"the model {model} is not configured on this server; add it before playing"
            )
        else:
            raise InvalidInput("the campaign has no model and this server has no default model")
    with session_scope(engine) as db:
        existing = set(
            db.execute(select(Campaign.name).where(Campaign.owner_id == owner_id)).scalars()
        )
        name = config["name"]
        if not name:
            world_names = list(
                db.execute(
                    select(Campaign.name).where(
                        Campaign.owner_id == owner_id,
                        Campaign.world_template == config["world_template"],
                    )
                ).scalars()
            )
            template = library.world_templates[config["world_template"]]
            name = next_campaign_label(template.name, world_names)
        campaign = Campaign(
            owner_id=owner_id,
            name=_unique_name(name, existing),
            world_template=config["world_template"],
            rule_set=config["rule_set"],
            rule_set_bundle=config["rule_set_bundle"],
            world_bundle=config["world_bundle"],
            major_version=major_version,
            model=model,
            setting=config["setting"],
            table_genres=json.dumps(list(config["table_genres"])),
            table_tones=json.dumps(list(config["table_tones"])),
            use_inventory_space=config["use_inventory_space"],
            use_survival_needs=config["use_survival_needs"],
            start_level=config["start_level"],
            follow_owner_level=config["follow_owner_level"],
            allow_respec=config["allow_respec"],
            gm_plays_hirelings=config["gm_plays_hirelings"],
            created_at=config["created_at"],
        )
        db.add(campaign)
        db.flush()
        if campaign.id is None:
            raise RuntimeError("the imported campaign was not assigned an id")
        rows: list[Event] = []
        for index, entry in enumerate(entries):
            rows.append(
                Event(
                    campaign_id=campaign.id,
                    seq=index + 1,
                    channel=entry.channel,
                    kind=entry.kind,
                    payload=json.dumps(entry.payload, ensure_ascii=False, separators=(",", ":")),
                    created_at=entry.created_at,
                )
            )
        db.add_all(rows)
        db.flush()
        new_by_seq = {
            seq: event_id
            for event_id, seq in db.execute(
                select(Event.id, Event.seq).where(Event.campaign_id == campaign.id)
            ).all()
        }
        old_to_new = {entry.source_id: new_by_seq[index + 1] for index, entry in enumerate(entries)}
        opaque = major_version != CAMPAIGN_MAJOR_VERSION
        for row, entry in zip(rows, entries, strict=True):
            changed = False
            # A foreign-major event whose kind still exists gets its known references remapped
            # too. Its log is not replayed now, but an upgrade later must not inherit ids from
            # the source database; unknown kinds keep their payload verbatim.
            event_class = entry.cls or EVENT_TYPES.get(entry.kind)
            if event_class is not None:
                for field_name in event_class.id_refs:
                    if field_name not in entry.payload:
                        continue
                    target = entry.payload[field_name]
                    if type(target) is not int:
                        continue
                    if not opaque or target in old_to_new:
                        entry.payload[field_name] = old_to_new[target]
                        changed = True
                # Account ids do not travel between servers. Every character and message in an
                # imported campaign belongs to the account importing it, which can share it again.
                if (
                    entry.kind in ("pc.added", "hireling.promoted", "turn.opening", "chat.player")
                    and entry.payload.get("player_id") != owner_id
                ):
                    entry.payload["player_id"] = owner_id
                    changed = True
            if changed:
                row.payload = json.dumps(entry.payload, ensure_ascii=False, separators=(",", ":"))
                db.add(row)
        db.flush()
        for document_name, prepared, index_data in source_documents:
            documents_service.store_document(db, campaign.id, prepared, document_name, index_data)
        state = None
        if not opaque:
            try:
                state = load_state(db, campaign.id)
            except Exception as exc:
                raise InvalidInput(f"the campaign log could not be replayed: {exc}") from exc
            if campaign.follow_owner_level:
                # The imported account owns every character now, so its own character is the
                # level later joiners follow.
                effective = custom_content.rule_set_for_campaign(library, campaign, state)
                if effective is not None:
                    level = level_up_service.owner_pc_level(state, effective)
                    if level is not None:
                        campaign.start_level = level
        db.commit()
        db.refresh(campaign)
    return ImportResult(
        campaign=campaign,
        model_replaced=model_replaced,
        model_used=model,
        warnings=tuple(warnings),
    )


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidInput(f"the file repeats the key {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError(f"{value} is not valid JSON")


def read_export(data: bytes) -> dict[str, Any]:
    """The JSON object a campaign file holds, decompressing a `*.json.zst` file first."""
    payload = _uncompress(data)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInput("the file is not valid UTF-8") from exc
    try:
        document = json.loads(
            text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant
        )
    except RecursionError as exc:
        raise InvalidInput("the file is nested too deeply") from exc
    except ValueError as exc:
        raise InvalidInput(f"the file is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise InvalidInput("the file must contain a JSON object")
    return document


def _uncompress(data: bytes) -> bytes:
    """The JSON bytes of a file, which is zstandard-compressed when it starts with the magic.

    Older exports are plain JSON, so a file without the magic is returned unchanged.
    """
    if data[:4] != _ZSTD_MAGIC:
        return data
    try:
        decompressor = zstandard.ZstdDecompressor().decompressobj()
        payload = decompressor.decompress(data)
    except zstandard.ZstdError as exc:
        raise InvalidInput(f"the campaign file is not valid zstandard data: {exc}") from exc
    if not decompressor.eof:
        raise InvalidInput("the campaign file is a truncated zstandard file")
    if decompressor.unused_data:
        raise InvalidInput("the campaign file has data after its zstandard frame")
    return payload


def _read_document(
    document: dict[str, Any],
) -> tuple[
    dict[str, Any],
    list[_Entry],
    int,
    list[tuple[str, documents_service.DocumentText]],
]:
    if document.get("format") != EXPORT_FORMAT:
        raise InvalidInput("that is not a Cygnus Loom campaign file")
    version = document.get("version")
    if type(version) is not int or version != EXPORT_VERSION:
        raise InvalidInput(f"campaign file version {version!r} is not supported")
    campaign_data = document.get("campaign")
    events_data = document.get("events")
    if not isinstance(campaign_data, dict):
        raise InvalidInput("the file has no campaign details")
    if not isinstance(events_data, list):
        raise InvalidInput("the file has no event list")
    source_documents = _read_exported_documents(document)
    major_version = campaign_data.get("major_version", 3)
    if type(major_version) is not int or major_version < 1:
        raise InvalidInput("the campaign's major_version must be a positive whole number")
    source = document.get("source")
    if isinstance(source, dict):
        declared = source.get("event_count")
        if declared is not None and declared != len(events_data):
            raise InvalidInput("the file's event count does not match its event list")
    entries = _read_entries(events_data, opaque=major_version != CAMPAIGN_MAJOR_VERSION)
    if isinstance(source, dict):
        declared_last = source.get("last_event_id")
        last = entries[-1].source_id if entries else 0
        if declared_last is not None and declared_last != last:
            raise InvalidInput("the file's last event id does not match its event list")
    return campaign_data, entries, major_version, source_documents


def _read_exported_documents(
    document: dict[str, Any],
) -> list[tuple[str, documents_service.DocumentText, str]]:
    """The source documents an export carries, such as the adventure the campaign was built
    from. They are optional: an older export has none."""
    raw = document.get("documents", [])
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("the campaign's source documents must be a list")
    if len(raw) > MAX_EXPORTED_DOCUMENTS:
        raise InvalidInput(f"the campaign has more than {MAX_EXPORTED_DOCUMENTS} source documents")
    exported: list[tuple[str, documents_service.DocumentText, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise InvalidInput("a source document must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise InvalidInput("a source document has no name")
        prepared = documents_service.restore(
            entry.get("text"),
            entry.get("kind", "text"),
            entry.get("sections"),
            entry.get("pages", 0),
        )
        index_data = ""
        raw_index = entry.get("index")
        if isinstance(raw_index, dict):
            index = documents_service.parse_document_index(json.dumps(raw_index))
            if index.ready or index.error:
                index_data = documents_service.index_json(index)
        exported.append((documents_service.document_name(name), prepared, index_data))
    return exported


def _read_entries(events_data: list[Any], *, opaque: bool = False) -> list[_Entry]:
    if len(events_data) > MAX_IMPORT_EVENTS:
        raise InvalidInput(f"the file has more than {MAX_IMPORT_EVENTS} events")
    entries: list[_Entry] = []
    seen_ids: set[int] = set()
    previous_seq = 0
    for index, raw in enumerate(events_data, start=1):
        where = f"event {index}"
        if not isinstance(raw, dict):
            raise InvalidInput(f"{where} must be an object")
        seq = raw.get("seq")
        if type(seq) is not int or seq <= 0:
            raise InvalidInput(f"{where}: seq must be a positive whole number")
        if seq <= previous_seq:
            raise InvalidInput(f"{where}: seq values must strictly increase")
        previous_seq = seq
        source_id = raw.get("id")
        if type(source_id) is not int or source_id <= 0:
            raise InvalidInput(f"{where}: id must be a positive whole number")
        if source_id in seen_ids:
            raise InvalidInput(f"{where}: event id {source_id} appears twice")
        seen_ids.add(source_id)
        kind = raw.get("kind")
        if not isinstance(kind, str) or (not opaque and kind not in EVENT_TYPES):
            raise InvalidInput(f"{where}: unknown event kind {kind!r}")
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            raise InvalidInput(f"{where}: payload must be an object")
        channel = raw.get("channel") or Channel.LOG.value
        if channel not in _CHANNELS:
            raise InvalidInput(f"{where}: unknown channel {channel!r}")
        cls = None if opaque else EVENT_TYPES[kind]
        if cls is not None:
            _check_required(cls, payload, where)
        created_at = _read_time(raw.get("created_at"), where)
        entries.append(_Entry(source_id, seq, kind, payload, created_at, channel, cls))
    if not opaque:
        _check_references(entries)
    return entries


def _check_required(cls: type[GameEvent], payload: dict[str, Any], where: str) -> None:
    try:
        declared = fields(cls)
    except TypeError:
        return
    for field in declared:
        if not field.init or field.name in payload:
            continue
        if field.default is MISSING and field.default_factory is MISSING:
            raise InvalidInput(f"{where}: {cls.kind} is missing {field.name}")


def _check_references(entries: list[_Entry]) -> None:
    index_by_id = {entry.source_id: index for index, entry in enumerate(entries)}
    for index, entry in enumerate(entries):
        if entry.cls is None:
            continue
        for field_name, target_kinds in entry.cls.id_refs.items():
            if field_name not in entry.payload:
                continue
            target = entry.payload[field_name]
            target_index = index_by_id.get(target) if type(target) is int else None
            if target_index is None or target_index >= index:
                raise InvalidInput(
                    f"event {index + 1}: {field_name} must refer to an earlier event"
                )
            target_kind = entries[target_index].kind
            if target_kind not in target_kinds:
                raise InvalidInput(
                    f"event {index + 1}: {field_name} must refer to "
                    f"{', '.join(target_kinds)}, not {target_kind}"
                )


def _read_time(value: Any, where: str) -> datetime:
    if value is None:
        return utcnow()
    if not isinstance(value, str):
        raise InvalidInput(f"{where}: created_at must be an ISO 8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInput(f"{where}: created_at is not a valid timestamp") from exc
    return as_utc(parsed)


def _text(data: dict[str, Any], key: str, limit: int) -> str:
    value = data.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise InvalidInput(f"{key} must be text")
    value = value.strip()
    if len(value) > limit:
        raise InvalidInput(f"{key} must be at most {limit} characters")
    return value


def _snapshot_export(raw: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _read_snapshot(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise InvalidInput(f"{key} must be valid JSON") from exc
        value = parsed
    if not isinstance(value, (dict, list)):
        raise InvalidInput(f"{key} must be a snapshot object")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _read_campaign(data: dict[str, Any], library: ContentLibrary) -> dict[str, Any]:
    world_template = _text(data, "world_template", MAX_COLUMN)
    rule_set = _text(data, "rule_set", MAX_COLUMN)
    rule_set_bundle = _read_snapshot(data, "rule_set_bundle")
    world_bundle = _read_snapshot(data, "world_bundle")
    if rule_set_bundle:
        try:
            rules = custom_content.rule_set_from_snapshot(library, rule_set, rule_set_bundle)
        except ContentError as error:
            raise InvalidInput(f"the campaign's copied rule set is not valid: {error}") from error
    elif rule_set in library.rule_sets:
        rules = library.rule_sets[rule_set]
    else:
        raise InvalidInput("that rule set is not available on this server")
    family = set(rules.family())
    if world_bundle:
        try:
            template = custom_content.world_template_from_snapshot(
                library, world_template, world_bundle
            )
        except ContentError as error:
            raise InvalidInput(f"the campaign's copied world is not valid: {error}") from error
    else:
        module = library.modules.get(world_template)
        if module is not None:
            if module.kind != "campaign" or module.world_template is None:
                raise InvalidInput("that file names a mini module as its campaign")
            if module.rule_set is not None and module.rule_set not in family:
                raise InvalidInput("that campaign module is built for another rule set")
            if module.recommended_rule_sets and family.isdisjoint(module.recommended_rule_sets):
                raise InvalidInput("that campaign module is not built for that rule set")
            template = module.world_template
        else:
            if world_template not in library.world_templates:
                raise InvalidInput("that world template is not available on this server")
            template = library.world_templates[world_template]
    if template.rule_set is not None and template.rule_set not in family:
        required = library.rule_sets.get(template.rule_set)
        required_name = (
            required.name
            if required is not None
            else (rules.name if template.rule_set == rules.id else template.rule_set)
        )
        raise InvalidInput(f"that world only works with the {required_name} rule set")
    try:
        library.world_content_for_rule_set(template, rules)
    except ContentError as error:
        raise InvalidInput(f"that world does not work with that rule set: {error}") from error
    if "table_genres" in data:
        raw_genres = data.get("table_genres")
        if raw_genres is None:
            raw_genres = []
        if isinstance(raw_genres, str):
            try:
                raw_genres = json.loads(raw_genres)
            except ValueError as exc:
                raise InvalidInput("table_genres must be a list of strings") from exc
        if not isinstance(raw_genres, list) or any(
            not isinstance(item, str) for item in raw_genres
        ):
            raise InvalidInput("table_genres must be a list of strings")
        # Files from before the vocabulary was standardized may name categories this
        # release no longer has. Keep the valid ones, and use the rule set's defaults when
        # none remain, just as a stored campaign selection does.
        genres = effective_table_genres(json.dumps(raw_genres), rules)
    else:
        genres = rules.table_genres
    if "table_tones" in data:
        raw_tones = data.get("table_tones")
        if raw_tones is None:
            raw_tones = []
        if isinstance(raw_tones, str):
            try:
                raw_tones = json.loads(raw_tones)
            except ValueError as exc:
                raise InvalidInput("table_tones must be a list of strings") from exc
        if not isinstance(raw_tones, list) or any(not isinstance(item, str) for item in raw_tones):
            raise InvalidInput("table_tones must be a list of strings")
        # A tone this release no longer offers is treated the same way, so an older
        # export still imports and falls back to the rule set's tones when necessary.
        tones = effective_table_tones(json.dumps(raw_tones), rules)
    else:
        tones = rules.table_tones
    # A file exported before the option existed keeps the rule set's limits, as the campaign it
    # came from did.
    use_inventory_space = data.get("use_inventory_space", True)
    if not isinstance(use_inventory_space, bool):
        raise InvalidInput("use_inventory_space must be true or false")
    use_survival_needs = data.get("use_survival_needs", True)
    if not isinstance(use_survival_needs, bool):
        raise InvalidInput("use_survival_needs must be true or false")
    start_level = data.get("start_level", 1)
    if not isinstance(start_level, int) or isinstance(start_level, bool):
        raise InvalidInput("start_level must be a whole number")
    level_rules = level_up_service.start_level_rules(rules)
    if level_rules is None:
        start_level = 1
    elif not 1 <= start_level <= level_rules.max_level:
        raise InvalidInput(f"start_level must be from 1 to {level_rules.max_level}")
    follow_owner_level = data.get("follow_owner_level", True)
    if not isinstance(follow_owner_level, bool):
        raise InvalidInput("follow_owner_level must be true or false")
    # A file exported before the option existed keeps its characters as they are.
    allow_respec = data.get("allow_respec", False)
    if not isinstance(allow_respec, bool):
        raise InvalidInput("allow_respec must be true or false")
    # A file exported before the option existed keeps the player playing the hirelings' turns.
    gm_plays_hirelings = data.get("gm_plays_hirelings", False)
    if not isinstance(gm_plays_hirelings, bool):
        raise InvalidInput("gm_plays_hirelings must be true or false")
    created_at = _read_time(data.get("created_at"), "campaign")
    return {
        "name": _text(data, "name", MAX_NAME),
        "world_template": world_template,
        "rule_set": rule_set,
        "rule_set_bundle": rule_set_bundle,
        "world_bundle": world_bundle,
        "model": _text(data, "model", MAX_MODEL),
        "setting": _text(data, "setting", MAX_SETTING),
        "table_genres": genres,
        "table_tones": tones,
        "use_inventory_space": use_inventory_space,
        "use_survival_needs": use_survival_needs,
        "start_level": start_level,
        "follow_owner_level": follow_owner_level,
        "allow_respec": allow_respec,
        "gm_plays_hirelings": gm_plays_hirelings,
        "created_at": created_at,
    }


def _unique_name(name: str, existing: set[str]) -> str:
    if name not in existing:
        return name
    for attempt in range(1, 1000):
        suffix = " (imported)" if attempt == 1 else f" (imported {attempt})"
        candidate = f"{name[: MAX_NAME - len(suffix)].rstrip()}{suffix}"
        if candidate not in existing:
            return candidate
    raise Conflict("there are too many campaigns with that name")
