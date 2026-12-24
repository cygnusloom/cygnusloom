"""Private account library content: reusable documents, definition packs, rule sets, and worlds.

A library belongs to one account and is never visible to another account. JSON assets are
validated with the same definition parser and content loaders as bundled content. A library
document stores its extracted text and can compile one variant per rule set; a variant carries the
document index and generated custom definitions so adding the document to another campaign reuses
the work. Rule sets and worlds chosen at campaign creation are copied into the campaign row.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, select
from sqlmodel import Session

from cygnusloom.content.definitions import (
    ContentError,
    Definition,
    read_bundle,
)
from cygnusloom.content.library import ContentLibrary
from cygnusloom.db.models import UserLibraryItem, UserLibraryVariant
from cygnusloom.services import custom_content
from cygnusloom.services.common import InvalidInput, session_scope
from cygnusloom.services.documents import (
    DocumentIndex,
    DocumentSection,
    DocumentText,
    parse_document_index,
)

ITEM_DOCUMENT = "document"
ITEM_DEFINITIONS = "definitions"
ITEM_RULE_SET = "rule_set"
ITEM_WORLD = "world"
ITEM_KINDS = (ITEM_DOCUMENT, ITEM_DEFINITIONS, ITEM_RULE_SET, ITEM_WORLD)
JSON_KINDS = (ITEM_DEFINITIONS, ITEM_RULE_SET, ITEM_WORLD)
VARIANT_ACTIVE = ("pending", "working")


@dataclass(frozen=True)
class LibraryVariantView:
    """One compiled document variant for the library page and campaign pickers."""

    id: int
    item_id: int
    rule_set_id: str
    rule_set_name: str
    model: str
    status: str
    error: str
    index_data: str
    definitions_json: str
    created_at: datetime
    updated_at: datetime

    @property
    def index(self) -> DocumentIndex:
        return parse_document_index(self.index_data)

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return parse_json_data(self.definitions_json)

    @property
    def topics(self) -> int:
        return len(self.index.entries)

    @property
    def options(self) -> int:
        return len(self.index.options)

    @property
    def definition_count(self) -> int:
        return len(self.definitions)

    @property
    def ready(self) -> bool:
        return self.status == "ready" and not self.error

    @property
    def active(self) -> bool:
        return self.status in VARIANT_ACTIVE


@dataclass(frozen=True)
class LibraryItemView:
    """One private library entry with its document variants."""

    id: int
    user_id: int
    name: str
    kind: str
    content_id: str
    rule_set_id: str
    document_kind: str
    characters: int
    text: str
    sections_json: str
    json_data: str
    created_at: datetime
    updated_at: datetime
    variants: tuple[LibraryVariantView, ...] = ()

    @property
    def is_document(self) -> bool:
        return self.kind == ITEM_DOCUMENT

    @property
    def is_json(self) -> bool:
        return self.kind != ITEM_DOCUMENT

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return parse_json_data(self.json_data)

    @property
    def sections(self) -> tuple[DocumentSection, ...]:
        return _sections_from_json(self.sections_json)

    def variant_for(self, rule_set_id: str) -> LibraryVariantView | None:
        for variant in self.variants:
            if variant.rule_set_id == rule_set_id:
                return variant
        return None

    @property
    def ready_variants(self) -> tuple[LibraryVariantView, ...]:
        return tuple(variant for variant in self.variants if variant.ready)

    @property
    def active_variants(self) -> tuple[LibraryVariantView, ...]:
        return tuple(variant for variant in self.variants if variant.active)


def _now() -> datetime:
    return datetime.now(UTC)


def parse_json_data(raw: str) -> list[dict[str, Any]]:
    """Read a stored JSON definition list, tolerating an empty or malformed value."""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [dict(item) for item in data if isinstance(item, Mapping)]


def _sections_from_json(raw: str) -> tuple[DocumentSection, ...]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(data, list):
        return ()
    sections: list[DocumentSection] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            continue
        title = entry.get("title")
        offset = entry.get("offset")
        page = entry.get("page")
        if isinstance(title, str) and type(offset) is int:
            sections.append(DocumentSection(title, offset, page if type(page) is int else None))
    return tuple(sections)


def _pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _encode_definitions(definitions: Sequence[Definition]) -> str:
    return _pretty([dict(definition.data) for definition in definitions])


def _decode_stored_definitions(raw: str, label: str) -> list[Definition]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"{label}: stored JSON is malformed: {exc}") from exc
    try:
        return read_bundle(data, label)
    except ContentError as exc:
        raise InvalidInput(str(exc)) from exc


def parse_text_bundle(text: str, label: str = "JSON") -> list[Definition]:
    """Parse pasted or uploaded library JSON into definitions."""
    if not isinstance(text, str) or not text.strip():
        raise InvalidInput("paste or upload some JSON first")
    try:
        raw = json.loads(text, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise InvalidInput("that JSON is nested too deeply") from exc
    except ValueError as exc:
        raise InvalidInput(f"that is not valid JSON: {exc}") from exc
    try:
        definitions = read_bundle(raw, label)
    except ContentError as exc:
        raise InvalidInput(str(exc)) from exc
    if not definitions:
        raise InvalidInput("that JSON contains no definitions")
    return definitions


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"{value} is not valid JSON")


def classify_bundle(definitions: Sequence[Definition]) -> tuple[str, str, str]:
    """Classify a parsed bundle and return its item kind, content id, and default name."""
    rule_sets = [item for item in definitions if item.type == "rule_set"]
    worlds = [item for item in definitions if item.type == "world"]
    modules = [item for item in definitions if item.type == "module"]
    if modules:
        raise InvalidInput("module bundles are not supported in the library yet")
    if len(rule_sets) > 1:
        raise InvalidInput("a bundle may contain only one rule_set head")
    if len(worlds) > 1:
        raise InvalidInput("a bundle may contain only one world head")
    if rule_sets and worlds:
        raise InvalidInput("a bundle cannot contain both a rule_set and a world head")
    if rule_sets:
        head = rule_sets[0]
        name = str(head.data.get("name") or head.id).strip()
        return ITEM_RULE_SET, head.id, name
    if worlds:
        head = worlds[0]
        name = str(head.data.get("name") or head.id).strip()
        return ITEM_WORLD, head.id, name
    if len(definitions) == 1:
        lone = definitions[0]
        return (
            ITEM_DEFINITIONS,
            "",
            str(lone.data.get("name") or lone.data.get("label") or lone.id).strip(),
        )
    first = str(definitions[0].data.get("name") or definitions[0].id).strip()
    return ITEM_DEFINITIONS, "", f"{first} (+{len(definitions) - 1})"


def _bundle_rows(
    session: Session, user_id: int, *, exclude_id: int | None = None
) -> tuple[list[tuple[str, list[Definition]]], list[tuple[str, list[Definition]]]]:
    rows = (
        session.execute(
            select(UserLibraryItem)
            .where(
                UserLibraryItem.user_id == user_id,
                UserLibraryItem.kind.in_((ITEM_RULE_SET, ITEM_WORLD)),
            )
            .order_by(UserLibraryItem.id)
        )
        .scalars()
        .all()
    )
    rule_sets: list[tuple[str, list[Definition]]] = []
    worlds: list[tuple[str, list[Definition]]] = []
    for row in rows:
        if exclude_id is not None and row.id == exclude_id:
            continue
        definitions = _decode_stored_definitions(row.json_data, row.name)
        if row.kind == ITEM_RULE_SET:
            rule_sets.append((row.content_id, definitions))
        else:
            worlds.append((row.content_id, definitions))
    return rule_sets, worlds


def _validate_json_asset(
    base_library: ContentLibrary,
    kind: str,
    content_id: str,
    definitions: Sequence[Definition],
    *,
    engine: Engine,
    user_id: int,
    rule_set_id: str = "",
    replace_id: int | None = None,
) -> tuple[list[Definition], ContentLibrary]:
    """Validate one JSON asset and return normalized definitions plus the resulting user view."""
    if kind == ITEM_DEFINITIONS:
        normalized: list[Definition] = []
        for item in definitions:
            try:
                canonical_kind, ident, data = custom_content.normalize_definition(item.data)
            except InvalidInput as exc:
                raise InvalidInput(str(exc)) from exc
            normalized.append(Definition(type=canonical_kind, id=ident, data=data))
        view = library_for_user(engine, base_library, user_id)
        target = rule_set_id.strip()
        if target:
            base = view.rule_sets.get(target)
            if base is None:
                raise InvalidInput(f"the rule set {target!r} is not available")
            try:
                view.rule_set_with_base(base, normalized)
            except ContentError as exc:
                raise InvalidInput(f"the definitions do not fit {target!r}: {exc}") from exc
        return normalized, view

    with session_scope(engine) as db:
        existing_rule_sets, existing_worlds = _bundle_rows(db, user_id, exclude_id=replace_id)
    candidate_definitions = list(definitions)
    if kind == ITEM_RULE_SET:
        if any(ident == content_id for ident, _ in existing_rule_sets):
            raise InvalidInput(f"you already have a library rule set named {content_id!r}")
        existing_rule_sets.append((content_id, candidate_definitions))
    else:
        if any(ident == content_id for ident, _ in existing_worlds):
            raise InvalidInput(f"you already have a library world named {content_id!r}")
        existing_worlds.append((content_id, candidate_definitions))
    try:
        view = base_library.with_bundles(existing_rule_sets, existing_worlds)
    except ContentError as exc:
        raise InvalidInput(f"that {kind.replace('_', ' ')} is not valid: {exc}") from exc
    return candidate_definitions, view


def _variant_view(row: UserLibraryVariant) -> LibraryVariantView:
    return LibraryVariantView(
        id=row.id or 0,
        item_id=row.item_id,
        rule_set_id=row.rule_set_id,
        rule_set_name=row.rule_set_name,
        model=row.model,
        status=row.status,
        error=row.error,
        index_data=row.index_data,
        definitions_json=row.definitions,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _item_view(row: UserLibraryItem, variants: Sequence[UserLibraryVariant]) -> LibraryItemView:
    return LibraryItemView(
        id=row.id or 0,
        user_id=row.user_id,
        name=row.name,
        kind=row.kind,
        content_id=row.content_id,
        rule_set_id=row.rule_set_id,
        document_kind=row.document_kind,
        characters=row.characters,
        text=row.text,
        sections_json=row.sections,
        json_data=row.json_data,
        created_at=row.created_at,
        updated_at=row.updated_at,
        variants=tuple(_variant_view(variant) for variant in variants),
    )


def list_items(engine: Engine, user_id: int) -> tuple[LibraryItemView, ...]:
    """Every private library asset of an account, with document variants attached."""
    with session_scope(engine) as db:
        rows = list(
            db.execute(
                select(UserLibraryItem)
                .where(UserLibraryItem.user_id == user_id)
                .order_by(UserLibraryItem.id)
            )
            .scalars()
            .all()
        )
        variants = list(
            db.execute(
                select(UserLibraryVariant)
                .join(UserLibraryItem, UserLibraryVariant.item_id == UserLibraryItem.id)
                .where(UserLibraryItem.user_id == user_id)
                .order_by(UserLibraryVariant.rule_set_id, UserLibraryVariant.id)
            )
            .scalars()
            .all()
        )
    by_item: dict[int, list[UserLibraryVariant]] = {}
    for variant in variants:
        by_item.setdefault(variant.item_id, []).append(variant)
    return tuple(_item_view(row, by_item.get(row.id or 0, ())) for row in rows)


def get_item(engine: Engine, user_id: int, item_id: int) -> LibraryItemView:
    with session_scope(engine) as db:
        row = db.get(UserLibraryItem, item_id)
        if row is None or row.user_id != user_id:
            raise InvalidInput("there is no such library item")
        variants = list(
            db.execute(
                select(UserLibraryVariant)
                .where(UserLibraryVariant.item_id == item_id)
                .order_by(UserLibraryVariant.id)
            )
            .scalars()
            .all()
        )
        return _item_view(row, variants)


def get_variant(engine: Engine, user_id: int, item_id: int, variant_id: int) -> LibraryVariantView:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        item = db.get(UserLibraryItem, item_id)
        if row is None or item is None or row.item_id != item_id or item.user_id != user_id:
            raise InvalidInput("there is no such library variant")
        return _variant_view(row)


def _clean_name(name: str, fallback: str) -> str:
    selected = (name or "").strip() or fallback.strip()
    if not selected:
        selected = "Library content"
    return selected[:200]


def create_json_item(
    engine: Engine,
    base_library: ContentLibrary,
    user_id: int,
    *,
    name: str,
    raw_text: str,
    rule_set_id: str = "",
) -> LibraryItemView:
    """Validate and store one pasted or uploaded JSON asset."""
    definitions = parse_text_bundle(raw_text)
    kind, content_id, default_name = classify_bundle(definitions)
    selected_rule_set = rule_set_id.strip() if kind == ITEM_DEFINITIONS else ""
    stored, _view = _validate_json_asset(
        base_library,
        kind,
        content_id,
        definitions,
        engine=engine,
        user_id=user_id,
        rule_set_id=selected_rule_set,
    )
    now = _now()
    with session_scope(engine) as db:
        row = UserLibraryItem(
            user_id=user_id,
            name=_clean_name(name, default_name),
            kind=kind,
            content_id=content_id,
            rule_set_id=selected_rule_set,
            json_data=_encode_definitions(stored),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _item_view(row, ())


def update_json_item(
    engine: Engine,
    base_library: ContentLibrary,
    user_id: int,
    item_id: int,
    *,
    name: str,
    raw_text: str,
    rule_set_id: str = "",
) -> LibraryItemView:
    """Replace one JSON asset's definitions, name, or optional validation rule set."""
    definitions = parse_text_bundle(raw_text)
    kind, content_id, default_name = classify_bundle(definitions)
    selected_rule_set = rule_set_id.strip() if kind == ITEM_DEFINITIONS else ""
    stored, _view = _validate_json_asset(
        base_library,
        kind,
        content_id,
        definitions,
        engine=engine,
        user_id=user_id,
        rule_set_id=selected_rule_set,
        replace_id=item_id,
    )
    with session_scope(engine) as db:
        row = db.get(UserLibraryItem, item_id)
        if row is None or row.user_id != user_id:
            raise InvalidInput("there is no such library item")
        if row.kind == ITEM_DOCUMENT:
            raise InvalidInput("that library item is a document, not JSON")
        row.name = _clean_name(name, default_name)
        row.kind = kind
        row.content_id = content_id
        row.rule_set_id = selected_rule_set
        row.json_data = _encode_definitions(stored)
        row.updated_at = _now()
        db.add(row)
        db.commit()
        db.refresh(row)
        variants = list(
            db.execute(select(UserLibraryVariant).where(UserLibraryVariant.item_id == item_id))
            .scalars()
            .all()
        )
        return _item_view(row, variants)


def delete_item(
    engine: Engine,
    user_id: int,
    item_id: int,
    *,
    base_library: ContentLibrary | None = None,
) -> None:
    """Delete one private library asset and all of its compiled document variants."""
    with session_scope(engine) as db:
        row = db.get(UserLibraryItem, item_id)
        if row is None or row.user_id != user_id:
            raise InvalidInput("there is no such library item")
        if base_library is not None and row.kind in (ITEM_RULE_SET, ITEM_WORLD):
            rule_sets, worlds = _bundle_rows(db, user_id, exclude_id=item_id)
            if rule_sets or worlds:
                try:
                    base_library.with_bundles(rule_sets, worlds)
                except ContentError as exc:
                    raise InvalidInput(
                        f"that {row.kind.replace('_', ' ')} is still used by another library item: {exc}"
                    ) from exc
        for variant in (
            db.execute(select(UserLibraryVariant).where(UserLibraryVariant.item_id == item_id))
            .scalars()
            .all()
        ):
            db.delete(variant)
        db.delete(row)
        db.commit()


def create_document_item(
    engine: Engine,
    user_id: int,
    name: str,
    prepared: DocumentText,
) -> int:
    """Store one library document without charging or compiling it."""
    now = _now()
    with session_scope(engine) as db:
        row = UserLibraryItem(
            user_id=user_id,
            name=_clean_name(name, "Source document"),
            kind=ITEM_DOCUMENT,
            document_kind=prepared.kind,
            characters=len(prepared.text),
            text=prepared.text,
            sections=json.dumps([section.as_dict() for section in prepared.sections]),
            json_data="[]",
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id or 0


def restore_document_text(item: LibraryItemView) -> DocumentText:
    """The stored document as a DocumentText ready to copy into a campaign or compile."""
    return DocumentText(
        kind=item.document_kind or "text",
        text=item.text,
        sections=item.sections,
        title=item.name,
        pages=0,
    )


def library_for_user(
    engine: Engine,
    base_library: ContentLibrary,
    user_id: int,
) -> ContentLibrary:
    """The bundled content library plus this account's private rule sets and worlds."""
    with session_scope(engine) as db:
        rule_sets, worlds = _bundle_rows(db, user_id)
    if not rule_sets and not worlds:
        return base_library
    try:
        return base_library.with_bundles(rule_sets, worlds)
    except ContentError as exc:
        raise InvalidInput(f"your library content could not be loaded: {exc}") from exc


def rule_set_snapshot_for_item(view: ContentLibrary, item: LibraryItemView) -> str:
    """Encode a library rule set for copying into a campaign row."""
    rule_set = view.rule_sets.get(item.content_id)
    if rule_set is None:
        raise InvalidInput(f"the library rule set {item.content_id!r} is not available")
    return custom_content.encode_rule_set_snapshot(rule_set)


def world_snapshot_for_item(item: LibraryItemView) -> str:
    """Encode a library world's definitions for copying into a campaign row."""
    definitions = _decode_stored_definitions(item.json_data, item.name)
    return custom_content.encode_world_snapshot(definitions)


def _variant_row(db: Session, item_id: int, rule_set_id: str) -> UserLibraryVariant | None:
    return (
        db.execute(
            select(UserLibraryVariant).where(
                UserLibraryVariant.item_id == item_id,
                UserLibraryVariant.rule_set_id == rule_set_id,
            )
        )
        .scalars()
        .first()
    )


def start_variant(
    engine: Engine,
    item_id: int,
    rule_set_id: str,
    rule_set_name: str,
    model: str,
) -> LibraryVariantView:
    """Create or reset one compiled variant for a document and mark it pending."""
    now = _now()
    with session_scope(engine) as db:
        row = _variant_row(db, item_id, rule_set_id)
        if row is None:
            row = UserLibraryVariant(
                item_id=item_id,
                rule_set_id=rule_set_id,
                rule_set_name=rule_set_name,
                model=model,
                status="pending",
                error="",
                index_data="",
                definitions="[]",
                created_at=now,
                updated_at=now,
            )
        else:
            row.rule_set_name = rule_set_name
            row.model = model
            row.status = "pending"
            row.error = ""
            row.index_data = ""
            row.definitions = "[]"
            row.updated_at = now
        db.add(row)
        db.commit()
        db.refresh(row)
        return _variant_view(row)


def mark_variant_working(engine: Engine, variant_id: int) -> None:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        if row is None:
            return
        row.status = "working"
        row.error = ""
        row.updated_at = _now()
        db.add(row)
        db.commit()


def store_variant_index(engine: Engine, variant_id: int, index: DocumentIndex) -> None:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        if row is None:
            return
        row.index_data = json.dumps(index.as_dict(), ensure_ascii=False, separators=(",", ":"))
        row.updated_at = _now()
        db.add(row)
        db.commit()


def store_variant_result(
    engine: Engine,
    variant_id: int,
    *,
    index: DocumentIndex,
    definitions: Sequence[Mapping[str, Any]],
    rule_set_name: str = "",
) -> None:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        if row is None:
            return
        row.index_data = json.dumps(index.as_dict(), ensure_ascii=False, separators=(",", ":"))
        row.definitions = json.dumps(
            [dict(item) for item in definitions], ensure_ascii=False, separators=(",", ":")
        )
        if rule_set_name:
            row.rule_set_name = rule_set_name
        row.status = "ready"
        row.error = ""
        row.updated_at = _now()
        db.add(row)
        db.commit()


def store_variant_error(engine: Engine, variant_id: int, error: str) -> None:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        if row is None:
            return
        row.status = "failed"
        row.error = (error or "compilation failed")[:600]
        row.updated_at = _now()
        db.add(row)
        db.commit()


def store_variant_definitions(
    engine: Engine,
    variant_id: int,
    definitions: Sequence[Mapping[str, Any]],
    index: DocumentIndex | None = None,
) -> None:
    with session_scope(engine) as db:
        row = db.get(UserLibraryVariant, variant_id)
        if row is None:
            raise InvalidInput("there is no such library variant")
        row.definitions = json.dumps(
            [dict(item) for item in definitions], ensure_ascii=False, separators=(",", ":")
        )
        if index is not None:
            row.index_data = json.dumps(index.as_dict(), ensure_ascii=False, separators=(",", ":"))
        row.updated_at = _now()
        db.add(row)
        db.commit()


def validate_variant_definitions(
    engine: Engine,
    base_library: ContentLibrary,
    user_id: int,
    variant: LibraryVariantView,
    raw_text: str,
) -> tuple[list[dict[str, Any]], DocumentIndex]:
    """Validate edited generated JSON for a document variant."""
    definitions = parse_text_bundle(raw_text, "compiled JSON")
    normalized: list[dict[str, Any]] = []
    for item in definitions:
        try:
            _kind, _ident, data = custom_content.normalize_definition(item.data)
        except InvalidInput as exc:
            raise InvalidInput(str(exc)) from exc
        normalized.append(data)
    try:
        view = library_for_user(engine, base_library, user_id)
    except InvalidInput:
        view = base_library
    base = view.rule_sets.get(variant.rule_set_id)
    if base is not None:
        custom_defs = [
            Definition(type=item["type"], id=item["id"], data=item) for item in normalized
        ]
        try:
            view.rule_set_with_base(base, custom_defs)
        except ContentError as exc:
            raise InvalidInput(
                f"the definitions do not fit {variant.rule_set_id!r}: {exc}"
            ) from exc
    index = variant.index
    options = tuple(
        {
            "type": str(item.get("type") or ""),
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or item.get("label") or item.get("id") or ""),
        }
        for item in normalized
    )
    updated_index = DocumentIndex(
        summary=index.summary,
        contents=index.contents,
        entries=index.entries,
        options=options,
        skipped=index.skipped,
        repaired=index.repaired,
        failed=index.failed,
        error=index.error,
    )
    return normalized, updated_index


__all__ = [
    "ITEM_DEFINITIONS",
    "ITEM_DOCUMENT",
    "ITEM_KINDS",
    "ITEM_RULE_SET",
    "ITEM_WORLD",
    "JSON_KINDS",
    "LibraryItemView",
    "LibraryVariantView",
    "classify_bundle",
    "create_document_item",
    "create_json_item",
    "delete_item",
    "get_item",
    "get_variant",
    "library_for_user",
    "list_items",
    "mark_variant_working",
    "parse_json_data",
    "parse_text_bundle",
    "restore_document_text",
    "rule_set_snapshot_for_item",
    "start_variant",
    "store_variant_definitions",
    "store_variant_error",
    "store_variant_index",
    "store_variant_result",
    "update_json_item",
    "validate_variant_definitions",
    "world_snapshot_for_item",
]
