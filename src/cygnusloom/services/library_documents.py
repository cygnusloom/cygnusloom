"""Compile library documents and copy library content between an account and campaigns."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine

from cygnusloom.content.definitions import Definition
from cygnusloom.content.library import ContentLibrary, RuleSet
from cygnusloom.db.models import Campaign, CampaignDocument, UserLibraryItem
from cygnusloom.llm.base import Provider
from cygnusloom.services import custom_content, document_options, documents, user_library
from cygnusloom.services.common import InvalidInput, session_scope
from cygnusloom.services.documents import DocumentIndex, DocumentText
from cygnusloom.services.events import load_state


def _definitions_from_dicts(items: Sequence[Mapping[str, Any]]) -> list[Definition]:
    return [
        Definition(
            type=str(item.get("type") or ""),
            id=str(item.get("id") or ""),
            data=dict(item),
        )
        for item in items
        if isinstance(item, Mapping) and item.get("type") and item.get("id")
    ]


def _compact_added(
    accepted: Sequence[tuple[str, str, dict[str, Any]]],
) -> list[dict[str, str]]:
    return [
        {
            "type": kind,
            "id": ident,
            "name": str(data.get("name") or data.get("label") or ident),
        }
        for kind, ident, data in accepted
    ]


async def compile_library_variant(
    engine: Engine,
    base_library: ContentLibrary,
    providers: Callable[[str], tuple[Provider, str]],
    user_id: int,
    item_id: int,
    variant_id: int,
    *,
    progress: Callable[[str, float | None, str], None] | None = None,
) -> document_options.IndexResult:
    """Compile one library document variant with the same extraction pipeline as a campaign."""
    item = user_library.get_item(engine, user_id, item_id)
    if not item.is_document:
        raise InvalidInput("only document library items can be compiled")
    variant = user_library.get_variant(engine, user_id, item_id, variant_id)
    view = user_library.library_for_user(engine, base_library, user_id)
    base_rule_set = view.rule_sets.get(variant.rule_set_id)
    if base_rule_set is None:
        raise InvalidInput(f"the rule set {variant.rule_set_id!r} is not available")
    rule_set_name = base_rule_set.name
    prepared = user_library.restore_document_text(item)
    accepted_definitions: list[dict[str, Any]] = []
    standard_keys = {(definition.type, definition.id) for definition in base_rule_set.definitions}

    def _existing_definition_list() -> list[Definition]:
        return _definitions_from_dicts(accepted_definitions)

    def _import_batch(batch: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
        accepted, skipped, failed = custom_content.resolve_import_batch(
            view,
            base_rule_set,
            _existing_definition_list(),
            batch,
        )
        seen = {
            (str(item.get("type") or ""), str(item.get("id") or ""))
            for item in accepted_definitions
        }
        for kind, ident, data in accepted:
            if (kind, ident) not in seen:
                accepted_definitions.append(dict(data))
                seen.add((kind, ident))
        return {"added": _compact_added(accepted), "skipped": skipped, "failed": failed}

    def _load_effective() -> RuleSet:
        return view.rule_set_with_base(base_rule_set, _existing_definition_list())

    def _existing_keys_now() -> set[tuple[str, str]]:
        current = {
            (str(item.get("type") or ""), str(item.get("id") or ""))
            for item in accepted_definitions
        }
        return standard_keys | current

    def _store_index(index: DocumentIndex) -> None:
        user_library.store_variant_index(engine, variant_id, index)

    target = document_options.ExtractionTarget(
        document_name=item.name,
        text=prepared.text,
        sections=prepared.sections,
        effective=base_rule_set,
        existing_custom_keys=set(),
        standard_keys=standard_keys,
        model=variant.model,
        import_batch=_import_batch,
        load_effective=_load_effective,
        existing_keys_now=_existing_keys_now,
        store_index=_store_index,
        accepted=accepted_definitions,
        label=f"library document {item.id} ({variant.rule_set_id})",
    )
    result = await document_options.index_target(target, providers, progress=progress)
    user_library.store_variant_result(
        engine,
        variant_id,
        index=result.index,
        definitions=result.definitions,
        rule_set_name=rule_set_name,
    )
    return result


@dataclass(frozen=True)
class CampaignLibraryPlan:
    """Selected library assets split into free copies, definition imports, and paid compiles."""

    definition_packs: tuple[user_library.LibraryItemView, ...] = ()
    ready_documents: tuple[
        tuple[user_library.LibraryItemView, user_library.LibraryVariantView], ...
    ] = ()
    processing_documents: tuple[user_library.LibraryItemView, ...] = ()


def plan_campaign_additions(
    engine: Engine,
    user_id: int,
    item_ids: Sequence[int],
    rule_set_id: str,
) -> CampaignLibraryPlan:
    """Resolve selected library item ids for one campaign ruleset."""
    packs: list[user_library.LibraryItemView] = []
    ready: list[tuple[user_library.LibraryItemView, user_library.LibraryVariantView]] = []
    processing: list[user_library.LibraryItemView] = []
    seen: set[int] = set()
    for item_id in item_ids:
        if item_id in seen:
            continue
        seen.add(item_id)
        item = user_library.get_item(engine, user_id, item_id)
        if item.kind == user_library.ITEM_DEFINITIONS:
            packs.append(item)
        elif item.kind == user_library.ITEM_DOCUMENT:
            variant = item.variant_for(rule_set_id)
            if variant is not None and variant.ready:
                ready.append((item, variant))
            elif variant is not None and variant.active:
                raise InvalidInput(
                    f"{item.name!r} is still compiling for {rule_set_id!r}; try again when it finishes"
                )
            else:
                processing.append(item)
        else:
            raise InvalidInput(
                "rule sets and worlds are chosen with the campaign's rule set and world pickers"
            )
    return CampaignLibraryPlan(
        definition_packs=tuple(packs),
        ready_documents=tuple(ready),
        processing_documents=tuple(processing),
    )


def processing_entries(
    plan: CampaignLibraryPlan,
) -> list[tuple[str, DocumentText]]:
    """The quote/add entries for library documents without a ready campaign variant."""
    return [
        (item.name, user_library.restore_document_text(item))
        for item in plan.processing_documents
    ]


def _import_pack_definitions(
    engine: Engine,
    library: ContentLibrary,
    campaign: Campaign,
    base: RuleSet,
    definitions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    with session_scope(engine) as db:
        return custom_content.import_custom_definitions(
            db,
            campaign.id or 0,
            library,
            campaign.rule_set,
            definitions,
            base_rule_set=base,
        )


def apply_ready_and_packs(
    engine: Engine,
    library: ContentLibrary,
    campaign: Campaign,
    plan: CampaignLibraryPlan,
    *,
    record_events: bool = True,
) -> dict[str, Any]:
    """Copy free precompiled documents and import definition packs into a campaign."""
    base = custom_content.campaign_rule_set_base(library, campaign)
    if base is None:
        raise InvalidInput("that campaign's rule set is no longer available")
    added: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    documents_added: list[documents.DocumentSummary] = []
    for item in plan.definition_packs:
        result = _import_pack_definitions(engine, library, campaign, base, item.definitions)
        added.extend(result["added"])
        skipped.extend(result["skipped"])
        failed.extend(result["failed"])
    for item, variant in plan.ready_documents:
        prepared = user_library.restore_document_text(item)
        summary = documents.add_indexed_document(
            engine,
            campaign.id or 0,
            prepared,
            item.name,
            variant.index_data,
        )
        if record_events:
            documents.record_added(engine, campaign.id or 0, summary)
        documents_added.append(summary)
        if variant.definitions:
            result = _import_pack_definitions(engine, library, campaign, base, variant.definitions)
            added.extend(result["added"])
            skipped.extend(result["skipped"])
            failed.extend(result["failed"])
    return {
        "documents": tuple(documents_added),
        "added": tuple(added),
        "skipped": tuple(skipped),
        "failed": tuple(failed),
    }


def add_processing_documents(
    engine: Engine,
    settings: Any,
    campaign: Campaign,
    upload_entries: Sequence[tuple[str, DocumentText]],
    processing_items: Sequence[user_library.LibraryItemView],
    *,
    save_uploads_to_library: bool = False,
    record_events: bool = True,
) -> tuple[list[documents.DocumentSummary], int]:
    """Add uploaded and uncompiled library documents in one charge and record their capture."""
    entries = [
        *upload_entries,
        *(
            (item.name, user_library.restore_document_text(item))
            for item in processing_items
        ),
    ]
    if not entries:
        return [], 0
    added = documents.add_documents(engine, settings, campaign, entries)
    summaries: list[documents.DocumentSummary] = []
    for index, (summary, _price) in enumerate(added):
        if index < len(upload_entries):
            if save_uploads_to_library:
                documents.set_library_item_id(engine, summary.id, -1)
        else:
            item = processing_items[index - len(upload_entries)]
            documents.set_library_item_id(engine, summary.id, item.id)
        if record_events:
            documents.record_added(engine, campaign.id or 0, summary)
        summaries.append(summary)
    return summaries, sum(price for _summary, price in added)


def _campaign_document_text(row: CampaignDocument) -> DocumentText:
    return DocumentText(
        kind=row.kind or "text",
        text=row.text,
        sections=documents.document_sections(row),
        title=row.name,
        pages=0,
    )


def save_ready_variant(
    engine: Engine,
    item_id: int,
    rule_set_id: str,
    rule_set_name: str,
    model: str,
    index: DocumentIndex,
    definitions: Sequence[Mapping[str, Any]],
) -> None:
    """Store a ready document variant on an existing library item."""
    variant = user_library.start_variant(
        engine,
        item_id,
        rule_set_id,
        rule_set_name,
        model,
    )
    user_library.store_variant_result(
        engine,
        variant.id,
        index=index,
        definitions=definitions,
        rule_set_name=rule_set_name,
    )


def cache_campaign_document(
    engine: Engine,
    library: ContentLibrary,
    campaign: Campaign,
    document_id: int,
    result: document_options.IndexResult,
) -> int | None:
    """After campaign indexing succeeds, keep the requested library copy or variant."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None or row.campaign_id != (campaign.id or 0) or not row.library_item_id:
            return None
        target = row.library_item_id
        if target > 0:
            item = db.get(UserLibraryItem, target)
            if (
                item is None
                or item.user_id != campaign.owner_id
                or item.kind != user_library.ITEM_DOCUMENT
            ):
                row.library_item_id = 0
                db.add(row)
                db.commit()
                return None
        prepared = _campaign_document_text(row)
    if target < 0:
        item_id = user_library.create_document_item(
            engine,
            campaign.owner_id,
            prepared.title or "Source document",
            prepared,
        )
        target = item_id
        with session_scope(engine) as db:
            row = db.get(CampaignDocument, document_id)
            if row is not None:
                row.library_item_id = item_id
                db.add(row)
                db.commit()
    base = custom_content.campaign_rule_set_base(library, campaign)
    rule_set_name = base.name if base is not None else campaign.rule_set
    save_ready_variant(
        engine,
        target,
        campaign.rule_set,
        rule_set_name,
        campaign.model,
        result.index,
        result.definitions,
    )
    return target


def save_campaign_document_now(
    engine: Engine,
    library: ContentLibrary,
    campaign: Campaign,
    document_id: int,
) -> tuple[int, bool]:
    """Copy an existing campaign document to the owner's library, with its index if ready."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None or row.campaign_id != (campaign.id or 0):
            raise InvalidInput("there is no such source document")
        prepared = _campaign_document_text(row)
        document_name = row.name
        index = documents.document_index(row)
        state = load_state(db, campaign.id or 0)
        definitions: list[dict[str, Any]] = []
        if index.ready or index.options:
            for option in index.options:
                kind = str(option.get("type") or "")
                ident = str(option.get("id") or "")
                found = state.custom_content.get(f"{kind}:{ident}")
                if isinstance(found, Mapping):
                    definitions.append(dict(found))
    item_id = user_library.create_document_item(
        engine, campaign.owner_id, prepared.title or document_name, prepared
    )
    if (index.ready or index.options) and definitions:
        base = custom_content.campaign_rule_set_base(library, campaign)
        rule_set_name = base.name if base is not None else campaign.rule_set
        save_ready_variant(
            engine,
            item_id,
            campaign.rule_set,
            rule_set_name,
            campaign.model,
            index,
            definitions,
        )
        return item_id, True
    return item_id, False
