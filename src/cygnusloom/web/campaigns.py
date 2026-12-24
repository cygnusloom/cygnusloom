"""Campaign pages: list, create, and chat."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.responses import Response

from cygnusloom import CAMPAIGN_MAJOR_VERSION
from cygnusloom.auth.deps import page_user, verify_csrf
from cygnusloom.content.character import (
    NO_CAMPAIGN,
    NO_CHARACTER,
    CharacterSpec,
    character_schema,
    starting_party_size,
)
from cygnusloom.content.library import (
    CREATIVE_CATEGORY_HELP,
    TONE_HELP,
    RuleSet,
    ToolCall,
    effective_table_genres,
)
from cygnusloom.db.models import User
from cygnusloom.llm.base import LLMError
from cygnusloom.llm.presets import PRESETS
from cygnusloom.services import campaign_files, custom_content, library_documents, user_library
from cygnusloom.services import character_fields as character_field_service
from cygnusloom.services import credits as credit_service
from cygnusloom.services import documents as documents_service
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services import quick_actions as quick_actions_service
from cygnusloom.services.accounts import public_name, set_show_internal_thinking
from cygnusloom.services.campaign_switches import gm_plays_hirelings
from cygnusloom.services.campaigns import (
    Delta,
    Logged,
    NewCharacter,
    NextMessage,
    Prompt,
    Retract,
    Saved,
    Status,
    TurnEvent,
    append_turn_reply,
    campaign_spec,
    campaign_transcript,
    campaign_world,
    character_spec,
    clear_debug_injection,
    clear_turn_reply,
    context_usage,
    create_campaign,
    default_campaign_labels,
    edit_last_reply,
    end_encounter_turn,
    get_campaign,
    get_owned_campaign,
    get_turn_context,
    get_turn_transcript,
    is_playable,
    list_messages,
    pending_turn,
    promote_hireling_to_character,
    remove_party_hireling,
    respec_character,
    resume_turn,
    roll_player_stats,
    rollback_to,
    save_creation,
    save_party_hireling,
    set_campaign_inventory_space,
    set_campaign_label,
    set_campaign_model,
    set_campaign_survival_needs,
    set_debug_credits,
    set_debug_currency,
    set_debug_injection,
    set_debug_invincibility,
    set_debug_stat,
    set_turn_activity,
    start_campaign,
    start_encounter_turn,
    stream_message,
    turn_busy,
    turn_progress,
    update_campaign_settings,
    visible_campaigns,
)
from cygnusloom.services.campaigns import (
    delete_campaign as delete_campaign_service,
)
from cygnusloom.services.campaigns import (
    discard_pending as discard_pending_turn,
)
from cygnusloom.services.campaigns import (
    reset_campaign as reset_campaign_service,
)
from cygnusloom.services.common import Conflict, InvalidInput, NotFound, session_scope
from cygnusloom.services.compendium import compendium_view
from cygnusloom.services.encounters import encounter_view, local_map_view
from cygnusloom.services.encounters import gm_plays as encounter_gm_plays
from cygnusloom.services.events import (
    PC_KIND,
    CampaignState,
    Character,
    hit_points,
    last_event_id,
    load_state,
    name_key,
    speaker_name,
)
from cygnusloom.services.factions import faction_views
from cygnusloom.services.membership import (
    add_member,
    create_invite,
    deactivate_invite,
    list_invites,
    list_members,
    list_removed_members,
    merge_debug_member,
    remove_member,
)
from cygnusloom.services.music import music_view
from cygnusloom.services.state import Threat
from cygnusloom.services.tools import check_arguments
from cygnusloom.services.views import (
    QuickActionContext,
    character_inventory_view,
    character_sheet_view,
    get_statblock,
    inventory_item_detail,
    map_view,
    scene_bar_view,
    scene_view,
    story_view,
    time_view,
    vehicle_panels,
)
from cygnusloom.web.character_form import (
    WRITE_IN_SUFFIX,
    campaign_submission_from_form,
    campaign_view,
    creation_pick_fields,
    creation_view,
    pronouns_from_form,
    submission_from_form,
)
from cygnusloom.web.desktop import optional_server_store
from cygnusloom.web.forms import form_text
from cygnusloom.web.rendering import render, render_fragment
from cygnusloom.web.turn_jobs import TurnJob, TurnJobRegistry
from cygnusloom.web.typing import Typer, TypingRegistry

# How long the live campaign stream waits before checking for a new snapshot.
EVENT_POLL_SECONDS = 1.0

router = APIRouter(prefix="/campaigns")


def _setup_redirect(request: Request) -> RedirectResponse | None:
    """Single-player starts in the wizard instead of a dead campaign form."""
    if request.app.state.settings.single_player and not request.app.state.catalog.model_ids():
        if request.app.state.settings.desktop:
            # The desktop wizard lives in the device tab, so the server list stays reachable.
            return RedirectResponse("/campaigns#device", status_code=303)
        return RedirectResponse("/setup", status_code=303)
    return None


def _campaign_context_tokens(request: Request, user_id: int, campaign_id: int) -> int:
    """The prompt budget of the model this campaign is using, read at turn start.

    Campaign playability is left to the turn service, which reports a blocked campaign as the
    same conflict the page already understands.
    """
    campaign = get_campaign(request.app.state.engine, user_id, campaign_id, playable=False)
    return request.app.state.catalog.context_tokens(campaign.model)


@router.get("")
def campaigns_page(request: Request) -> Response:
    user = page_user(request)
    settings = request.app.state.settings
    needs_setup = settings.single_player and not request.app.state.catalog.model_ids()
    if needs_setup and not settings.desktop:
        return RedirectResponse("/setup", status_code=303)
    campaigns = visible_campaigns(request.app.state.engine, user.id)
    store = optional_server_store(settings)
    servers = store.list() if store is not None else []
    # The desktop app chooses a new local port each launch, so this choice lives in a
    # cookie: cookies ignore the port and survive restarts of the app.
    play_tab = request.cookies.get("cygnus_play_tab", "device")
    if play_tab not in ("device", "server"):
        play_tab = "device"
    context = {
        "campaigns": campaigns,
        "servers": servers,
        "play_tab": play_tab,
        "setup_required": needs_setup,
        "setup_visible": settings.desktop
        and (needs_setup or request.query_params.get("setup") == "1"),
    }
    if context["setup_visible"]:
        context.update(
            setup_presets=PRESETS,
            setup_models=request.app.state.catalog.all_specs(),
            setup_error=None,
            setup_values=request.session.pop("setup_values", None) or {"preset": "ollama"},
            setup_heading="h2",
        )
    return render(request, "campaigns.html", **context)


@router.get("/new")
def new_campaign_page(request: Request) -> Response:
    user = page_user(request)
    setup = _setup_redirect(request)
    if setup is not None:
        return setup
    if not request.app.state.catalog.model_ids():
        return _new_form(
            request,
            user,
            status_code=503,
            error="No language model is configured. An administrator must add one under Admin → Models.",
        )
    return _new_form(request, user)


async def _prepare_uploads(
    form: FormData,
) -> list[tuple[str, documents_service.DocumentText]]:
    """Read and extract every uploaded source file before any of them is stored."""
    uploads = [
        item
        for item in form.getlist("file")
        if hasattr(item, "read") and getattr(item, "filename", "")
    ]
    prepared: list[tuple[str, documents_service.DocumentText]] = []
    for upload in uploads:
        source_name = documents_service.document_name(str(upload.filename))
        raw = await upload.read(documents_service.MAX_DOCUMENT_BYTES + 1)
        document = await run_in_threadpool(documents_service.prepare, source_name, raw)
        prepared.append((source_name, document))
    return prepared


async def _upload_entries(
    form: FormData,
    *,
    owner_id: int,
    campaign_id: int | None,
    required: bool = False,
) -> tuple[list[tuple[str, documents_service.DocumentText]], str]:
    """The files for an upload: a priced quote that was confirmed, or the submitted files.
    Returns the entries and the quote token they came from (empty for submitted files)."""
    token = form_text(form, "upload_token").strip()
    if token:
        pending = documents_service.pending_upload(
            token, owner_id=owner_id, campaign_id=campaign_id
        )
        if pending is not None:
            return list(pending.entries), token
    entries = await _prepare_uploads(form)
    if entries:
        return entries, ""
    if token:
        raise InvalidInput("that upload expired; choose the files again")
    if required:
        raise InvalidInput("choose one or more PDF, Markdown, or text files to add")
    return [], ""


def _quote_model(form: FormData, catalog: Any) -> str:
    model = form_text(form, "model").strip() or catalog.default_model_id()
    if model not in catalog.model_ids():
        raise InvalidInput("that model is not available")
    return model


def _quote_error(message: str, *, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"error": message}, status_code=status_code, headers={"Cache-Control": "no-store"}
    )


def _quote_payload(
    token: str, quote: documents_service.DocumentQuote, *, show_credits: bool
) -> dict[str, Any]:
    return {
        "token": token,
        "documents": [
            {
                "name": document.name,
                "kind": document.kind,
                "characters": document.characters,
                "pages": document.pages,
                "credits": document.credits,
            }
            for document in quote.documents
        ],
        "total": quote.total,
        "balance": quote.balance,
        "affordable": quote.affordable,
        "free": quote.free,
        "show_credits": show_credits,
        "pricing": quote.pricing.describe(quote.reply_price),
    }


def _upload_confirm_page(
    request: Request,
    *,
    heading: str,
    action: str,
    cancel_url: str,
    token: str,
    quote: documents_service.DocumentQuote,
    fields: Mapping[str, str],
    submit_label: str,
    busy_label: str,
) -> Response:
    """The price confirmation shown before a paid upload is stored and charged."""
    return render(
        request,
        "upload_confirm.html",
        heading=heading,
        action=action,
        cancel_url=cancel_url,
        token=token,
        documents=quote.documents,
        total=quote.total,
        balance=quote.balance,
        remaining=quote.balance - quote.total,
        fields=fields,
        submit_label=submit_label,
        busy_label=busy_label,
    )


@router.post("/new")
async def create(request: Request) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    setup = _setup_redirect(request)
    if setup is not None:
        return setup
    form = await request.form()
    label = form_text(form, "label")
    world_template = form_text(form, "world_template")
    rule_set = form_text(form, "rule_set")
    # The model is optional: a blank choice keeps the server's default.
    model = form_text(form, "model").strip()
    catalog = request.app.state.catalog
    models = catalog.model_ids()
    if not models:
        return _new_form(
            request,
            user,
            status_code=503,
            error="No language model is configured. An administrator must add one under Admin → Models.",
        )
    # Source documents are optional and read before the campaign exists, so a bad file never
    # leaves a half-made campaign behind. A paid upload is priced exactly and confirmed before
    # the campaign is created or charged. Selected library assets join the same plan.
    selected_library = _selected_library_ids(form)
    save_to_library = form_text(form, "save_to_library").strip() == "1"
    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        prepared_documents, upload_token = await _upload_entries(
            form, owner_id=user.id, campaign_id=None
        )
        user_items = {item.id: item for item in user_library.list_items(engine, user.id)}
        try:
            user_view = user_library.library_for_user(engine, request.app.state.content, user.id)
        except InvalidInput as exc:
            raise InvalidInput(str(exc)) from exc
        rule_set_item = next(
            (
                item
                for item in user_items.values()
                if item.kind == user_library.ITEM_RULE_SET and item.content_id == rule_set
            ),
            None,
        )
        rule_set_bundle = (
            user_library.rule_set_snapshot_for_item(user_view, rule_set_item)
            if rule_set_item is not None
            else ""
        )
        world_item = next(
            (
                item
                for item in user_items.values()
                if item.kind == user_library.ITEM_WORLD and item.content_id == world_template
            ),
            None,
        )
        world_bundle = (
            user_library.world_snapshot_for_item(world_item) if world_item is not None else ""
        )
        plan = library_documents.plan_campaign_additions(
            engine, user.id, selected_library, rule_set
        )
        processing_entries = library_documents.processing_entries(plan)
        quote_entries = [*prepared_documents, *processing_entries]
        if quote_entries:
            chosen_model = model or catalog.default_model_id()
            if chosen_model not in models:
                raise InvalidInput("that model is not available")
            quote = documents_service.quote_documents(
                engine,
                settings,
                user.id,
                chosen_model,
                quote_entries,
            )
            if quote.total > 0:
                if not quote.affordable:
                    raise InvalidInput(
                        documents_service.shortfall_message(
                            quote.total, quote.balance, len(quote_entries)
                        )
                    )
                if form_text(form, "confirm_upload").strip() != "1":
                    if prepared_documents and not upload_token:
                        upload_token = documents_service.hold_upload(
                            user.id, None, prepared_documents
                        ).token
                    confirm_fields: dict[str, str] = {
                        "label": label,
                        "world_template": world_template,
                        "rule_set": rule_set,
                        "model": model,
                    }
                    if selected_library:
                        confirm_fields["library_items"] = ",".join(
                            str(item_id) for item_id in selected_library
                        )
                    if save_to_library:
                        confirm_fields["save_to_library"] = "1"
                    credits_text = "1 credit" if quote.total == 1 else f"{quote.total} credits"
                    return _upload_confirm_page(
                        request,
                        heading="Confirm source documents",
                        action="/campaigns/new",
                        cancel_url="/campaigns/new",
                        token=upload_token,
                        quote=quote,
                        fields=confirm_fields,
                        submit_label=f"Create campaign · {credits_text}",
                        busy_label="Creating campaign…",
                    )
    except InvalidInput as exc:
        return _new_form(
            request,
            user,
            status_code=400,
            error=str(exc),
            label=label,
            world_template=world_template,
            rule_set=rule_set,
            model=model,
            open_source=True,
            selected_library=selected_library,
            save_to_library_selected=save_to_library,
        )
    try:
        campaign = create_campaign(
            engine,
            request.app.state.content,
            models,
            user.id,
            label,
            world_template,
            rule_set,
            model or catalog.default_model_id(),
            rule_set_bundle=rule_set_bundle,
            world_bundle=world_bundle,
        )
    except InvalidInput as exc:
        return _new_form(
            request,
            user,
            status_code=400,
            error=str(exc),
            label=label,
            world_template=world_template,
            rule_set=rule_set,
            model=model,
            selected_library=selected_library,
            save_to_library_selected=save_to_library,
        )
    try:
        added, charged = library_documents.add_processing_documents(
            engine,
            settings,
            campaign,
            prepared_documents,
            list(plan.processing_documents),
            save_uploads_to_library=save_to_library,
            record_events=False,
        )
        applied = library_documents.apply_ready_and_packs(
            engine,
            request.app.state.content,
            campaign,
            plan,
            record_events=False,
        )
    except InvalidInput as exc:
        # The campaign was made only for these uploads, so a refused one is removed and the
        # form comes back with the same choices.
        delete_campaign_service(engine, user.id, campaign.id)
        return _new_form(
            request,
            user,
            status_code=400,
            error=str(exc),
            label=label,
            world_template=world_template,
            rule_set=rule_set,
            model=model,
            open_source=True,
            selected_library=selected_library,
            save_to_library_selected=save_to_library,
        )
    documents_service.discard_upload(upload_token)
    if added:
        _start_document_indexing(request, campaign, added)
    note = ""
    if added:
        characters = sum(summary.characters for summary in added)
        names = ", ".join(summary.name for summary in added)
        noun = "credit" if charged == 1 else "credits"
        cost = f", {charged} {noun}" if charged else ""
        if len(added) == 1:
            note = f" with the adventure source {names} ({characters:,} characters{cost})"
        else:
            note = f" with {len(added)} source documents: {names} ({characters:,} characters{cost})"
    library_documents_added = len(applied["documents"])
    library_definitions_added = len(applied["added"])
    if library_documents_added:
        note += f" with {library_documents_added} library source document{'' if library_documents_added == 1 else 's'}"
    if library_definitions_added:
        note += f" and {library_definitions_added} custom definition{'' if library_definitions_added == 1 else 's'}"
    _flash(request, f"Created {campaign.name}{note}.")
    return RedirectResponse(f"/campaigns/{campaign.id}", status_code=303)


@router.post("/new/documents/quote")
async def quote_new_campaign_documents(request: Request) -> Response:
    """Read source files and return their exact credit cost without charging or creating."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        model = _quote_model(form, request.app.state.catalog)
        entries, token = await _upload_entries(
            form, owner_id=user.id, campaign_id=None, required=True
        )
        quote = documents_service.quote_documents(engine, settings, user.id, model, entries)
        if not token:
            token = documents_service.hold_upload(user.id, None, entries).token
    except InvalidInput as exc:
        return _quote_error(str(exc), status_code=400)
    return JSONResponse(
        _quote_payload(token, quote, show_credits=not settings.single_player),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{campaign_id}/documents/quote")
async def quote_campaign_documents(request: Request, campaign_id: int) -> Response:
    """Read source files for an existing campaign and return their exact credit cost."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        entries, token = await _upload_entries(
            form,
            owner_id=user.id,
            campaign_id=campaign.id or campaign_id,
            required=True,
        )
        quote = documents_service.quote_documents(
            engine,
            settings,
            campaign.owner_id,
            campaign.model,
            entries,
            force_charges=campaign.force_credit_charges,
        )
        if not token:
            token = documents_service.hold_upload(
                user.id, campaign.id or campaign_id, entries
            ).token
    except InvalidInput as exc:
        return _quote_error(str(exc), status_code=400)
    except NotFound:
        return _quote_error("that campaign is not available", status_code=404)
    return JSONResponse(
        _quote_payload(token, quote, show_credits=not settings.single_player),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/import")
async def import_campaign_file(request: Request) -> Response:
    """Rebuild a campaign from a file exported by this or another server."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    upload = form.get("file")
    if not hasattr(upload, "read"):
        _flash(request, "Choose a Cygnus Loom campaign file (.json.zst or .json).", "error")
        return RedirectResponse("/campaigns", status_code=303)
    data = await upload.read()
    try:
        result = campaign_files.import_campaign(
            request.app.state.engine,
            request.app.state.content,
            request.app.state.catalog.model_ids(),
            request.app.state.catalog.default_model_id(),
            user.id,
            data,
        )
    except (Conflict, InvalidInput) as exc:
        _flash(request, f"Could not import the campaign: {exc}", "error")
        return RedirectResponse("/campaigns", status_code=303)
    message = f"Imported {result.campaign.name}."
    if result.model_replaced:
        message += (
            f" The model {result.model_replaced} is not on this server; using {result.model_used}."
        )
    for warning in result.warnings:
        message += f" {warning.capitalize()}."
    _flash(request, message)
    return RedirectResponse(f"/campaigns/{result.campaign.id}", status_code=303)


@router.post("/{campaign_id}/label")
async def change_campaign_label(request: Request, campaign_id: int) -> Response:
    """Change the label the campaign list shows."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        set_campaign_label(request.app.state.engine, user.id, campaign_id, form_text(form, "label"))
    except InvalidInput as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/campaigns", status_code=303)
    _flash(request, "Label saved.")
    return RedirectResponse("/campaigns", status_code=303)


@router.post("/{campaign_id}/share")
async def share_campaign(request: Request, campaign_id: int) -> Response:
    """Make a join code the owner can send to other players."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        get_owned_campaign(request.app.state.engine, user.id, campaign_id)
        create_invite(
            request.app.state.engine,
            user.id,
            campaign_id,
            form_text(form, "label"),
        )
    except InvalidInput as exc:
        _flash(request, str(exc), "error")
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/share/{invite_id}/deactivate")
async def deactivate_campaign_invite(
    request: Request, campaign_id: int, invite_id: int
) -> Response:
    """Stop a join code from letting anyone else in. Existing members stay."""
    user = page_user(request)
    await verify_csrf(request)
    deactivate_invite(request.app.state.engine, user.id, campaign_id, invite_id)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/members/{member_id}/readd")
async def readd_campaign_member(request: Request, campaign_id: int, member_id: int) -> Response:
    """Put a removed player back at the table without a new join code."""
    user = page_user(request)
    await verify_csrf(request)
    get_owned_campaign(request.app.state.engine, user.id, campaign_id)
    add_member(request.app.state.engine, campaign_id, member_id)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/members/{member_id}/remove")
async def remove_campaign_member(request: Request, campaign_id: int, member_id: int) -> Response:
    """Take a player off the campaign, choosing whether their character leaves the story."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    retire = form_text(form, "character") == "retire"
    try:
        remove_member(
            request.app.state.engine,
            user.id,
            campaign_id,
            member_id,
            retire_character=retire,
        )
    except InvalidInput as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/member")
async def debug_add_campaign_member(request: Request, campaign_id: int) -> Response:
    """Debug helper: put another account at the table without a join code. The owner can then
    sign in as that account in another browser to test a second player."""
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        merge_debug_member(
            request.app.state.engine,
            user.id,
            campaign_id,
            form_text(form, "email"),
        )
    except InvalidInput as exc:
        _flash(request, str(exc), "error")
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/delete")
async def delete_campaign(request: Request, campaign_id: int) -> Response:
    """Delete one of the player's own campaigns after they type its label to confirm."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    campaign = get_owned_campaign(request.app.state.engine, user.id, campaign_id)
    if form_text(form, "confirm").strip() != campaign.name:
        _flash(request, "Type the campaign label exactly to confirm deletion.", "error")
        return RedirectResponse("/campaigns", status_code=303)
    try:
        delete_campaign_service(request.app.state.engine, user.id, campaign_id)
    except Conflict as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/campaigns", status_code=303)
    _flash(request, "Campaign deleted.")
    return RedirectResponse("/campaigns", status_code=303)


@router.post("/{campaign_id}/reset")
async def reset_campaign(request: Request, campaign_id: int) -> Response:
    """Start one of the player's own campaigns over from just before its opening, after they
    type reset to confirm. The starting party and the campaign's options stay."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    get_owned_campaign(request.app.state.engine, user.id, campaign_id)
    if form_text(form, "confirm").strip().lower() != "reset":
        _flash(request, 'Type "reset" to confirm starting the campaign over.', "error")
        return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)
    try:
        reset_campaign_service(
            request.app.state.engine, request.app.state.content, user.id, campaign_id
        )
    except (InvalidInput, Conflict) as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)
    _flash(request, "Campaign reset to just before the opening.")
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/character/reroll")
async def reroll_character_stats(request: Request, campaign_id: int) -> Response:
    """Roll the player's starting stats again. The stats panel asks for JSON so it can update
    the cards in place; a browser without scripts posts the form and gets a new page."""
    user = page_user(request)
    await verify_csrf(request)
    wants_json = "application/json" in request.headers.get("accept", "")
    try:
        rolled = _roll_stats(request, user, campaign_id)
    except InvalidInput as exc:
        if wants_json:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    if wants_json:
        return JSONResponse({"stats": rolled})
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/hirelings/promote")
async def promote_hireling(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    try:
        promote_hireling_to_character(engine, user.id, campaign_id, form_text(form, "name"))
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/creation")
async def create_campaign_setup(request: Request, campaign_id: int) -> Response:
    """Save the campaign options and the player character from the one creation form. Whichever
    parts are still pending are saved together, or neither is."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    key = _roll_key(campaign_id)
    setting = ""
    table_genres: list[str] | None = None
    table_tones: list[str] | None = None
    use_inventory_space: bool | None = None
    use_survival_needs: bool | None = None
    allow_respec: bool | None = None
    start_level = 1
    follow_owner_level: bool | None = None
    creation_picks: dict[str, list[str]] = {}
    creation_form: dict[str, Any] = {}
    options: dict[str, Any] | None = None
    try:
        campaign = get_campaign(engine, user.id, campaign_id)
        state = campaign_world(engine, user.id, campaign_id).state
        rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
        options_pending, character_pending = _creation_pending(state, rule_set, user.id)
        if not options_pending and not character_pending:
            raise InvalidInput("this campaign's options and player character are already set")
        initial_setup = not state.pcs()
        start_level = campaign.start_level
        # Read the brief even for a replacement character so an error can show it again, but only
        # apply it before the campaign's first player character exists. A replacement character
        # or a player joining later must not rewrite the campaign's setting and story.
        setting = form_text(form, "setting")
        if initial_setup:
            table_genres = [
                value for value in form.getlist("table_genres") if isinstance(value, str)
            ]
            table_tones = [value for value in form.getlist("table_tones") if isinstance(value, str)]
            use_inventory_space = form_text(form, "use_inventory_space") == "1"
            use_survival_needs = form_text(form, "use_survival_needs") == "1"
            allow_respec = form_text(form, "allow_respec") == "1"
            raw_follow = [
                value for value in form.getlist("follow_owner_level") if isinstance(value, str)
            ]
            if raw_follow:
                follow_owner_level = "1" in raw_follow
            if rule_set is not None and level_up_service.start_level_rules(rule_set) is not None:
                raw_level = form_text(form, "start_level")
                if raw_level:
                    try:
                        start_level = int(raw_level)
                    except ValueError:
                        raise InvalidInput("the starting level must be a whole number") from None
        if options_pending:
            options = campaign_submission_from_form(
                campaign_spec(library, campaign, rule_set), form
            )
        character = None
        if character_pending:
            rolled = request.session.get(key)
            if not isinstance(rolled, dict):
                _roll_stats(request, user, campaign_id)
                return _campaign_page(
                    request,
                    user,
                    campaign_id,
                    400,
                    "Your stats were rolled again. Review them and create your character.",
                    setting=setting,
                    table_genres=table_genres,
                    table_tones=table_tones,
                    use_inventory_space=use_inventory_space,
                    use_survival_needs=use_survival_needs,
                    allow_respec=allow_respec,
                    start_level=start_level,
                    follow_owner_level=follow_owner_level,
                )
            spec = character_spec(library, campaign, rule_set)
            submitted = submission_from_form(spec, form)
            problem = check_arguments(character_schema(spec), submitted)
            if problem:
                raise InvalidInput(problem)
            creation_picks, creation_form = _creation_pick_choices(form, submitted, spec, rule_set)
            character = NewCharacter(
                name=form_text(form, "name"),
                rolled=rolled,
                submitted=submitted,
                pronouns=pronouns_from_form(form),
            )
        save_creation(
            engine,
            library,
            user.id,
            campaign_id,
            options=options,
            character=character,
            setting=setting if initial_setup else None,
            table_genres=table_genres,
            table_tones=table_tones,
            use_inventory_space=use_inventory_space,
            use_survival_needs=use_survival_needs,
            allow_respec=allow_respec,
            start_level=start_level if initial_setup else None,
            follow_owner_level=follow_owner_level if initial_setup else None,
            defer_opening=initial_setup,
            creation_picks=creation_picks,
            creation_form=creation_form,
        )
    except InvalidInput as exc:
        return _campaign_page(
            request,
            user,
            campaign_id,
            400,
            str(exc),
            draft=form_text(form, "name"),
            options_draft=options,
            setting=setting,
            table_genres=table_genres,
            table_tones=table_tones,
            use_inventory_space=use_inventory_space,
            use_survival_needs=use_survival_needs,
            allow_respec=allow_respec,
            start_level=start_level,
            follow_owner_level=follow_owner_level,
        )
    except Conflict as exc:
        return _campaign_page(
            request,
            user,
            campaign_id,
            409,
            str(exc),
            draft=form_text(form, "name"),
            options_draft=options,
            setting=setting,
            table_genres=table_genres,
            table_tones=table_tones,
            use_inventory_space=use_inventory_space,
            use_survival_needs=use_survival_needs,
            allow_respec=allow_respec,
            start_level=start_level,
            follow_owner_level=follow_owner_level,
        )
    if character is not None:
        request.session.pop(key, None)
        if (
            start_level > 1
            and rule_set is not None
            and level_up_service.start_level_rules(rule_set) is not None
        ):
            # The starting level's experience is in place, so the normal advancement pages take
            # the player through each level's gains and choices before play begins.
            return RedirectResponse(f"/campaigns/{campaign_id}/advancement", status_code=303)
        if rule_set is not None:
            world = custom_content.world_content_for_campaign(
                library, campaign, state, rule_set=rule_set
            )
            try:
                pending = level_up_service.pages_for_player(
                    engine, campaign.id, rule_set, world, user.id
                )
            except InvalidInput:
                pending = []
            if pending:
                # A pick the creation form left unspent still gets its page, so no choice is
                # silently dropped when a rule set adds a pick the form does not offer.
                return RedirectResponse(f"/campaigns/{campaign_id}/advancement", status_code=303)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/party/hireling")
async def create_party_hireling(request: Request, campaign_id: int) -> Response:
    """Add a hireling to the starting party. The hireling is built from the same character
    options as the player character, including a starting kit, and joins at the party's level."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    key = _roll_key(campaign_id)
    try:
        campaign = get_campaign(engine, user.id, campaign_id)
        state = campaign_world(engine, user.id, campaign_id).state
        rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
        spec = character_spec(library, campaign, rule_set)
        rolled = request.session.get(key)
        if not isinstance(rolled, dict):
            _roll_stats(request, user, campaign_id)
            raise InvalidInput("Your stats were rolled again. Review them and add your hireling.")
        submitted = submission_from_form(spec, form)
        problem = check_arguments(character_schema(spec), submitted)
        if problem:
            raise InvalidInput(problem)
        creation_picks, creation_form = _creation_pick_choices(form, submitted, spec, rule_set)
        character = NewCharacter(
            name=form_text(form, "name"),
            rolled=rolled,
            submitted=submitted,
            pronouns=pronouns_from_form(form),
        )
        starting_level = save_party_hireling(
            engine,
            library,
            user.id,
            campaign_id,
            character=character,
            creation_picks=creation_picks,
            creation_form=creation_form,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc), party="add")
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc), party="add")
    request.session.pop(key, None)
    _flash(request, f"{character.name} joined your party.")
    if starting_level > 1:
        # The hireling has levels to choose before the party sets out.
        return RedirectResponse(
            f"/campaigns/{campaign_id}/advancement?character={quote(character.name)}",
            status_code=303,
        )
    return RedirectResponse(
        f"/campaigns/{campaign_id}?party={quote(character.name)}", status_code=303
    )


@router.post("/{campaign_id}/party/remove")
async def remove_party_member(request: Request, campaign_id: int) -> Response:
    """Remove a hireling from the starting party, before play begins."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        name = remove_party_hireling(
            request.app.state.engine, user.id, campaign_id, form_text(form, "name")
        )
    except (InvalidInput, Conflict) as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    _flash(request, f"{name} left your party.")
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/start")
async def begin_campaign(request: Request, campaign_id: int) -> Response:
    """Start play once the starting party is ready, recording the opening turn."""
    user = page_user(request)
    await verify_csrf(request)
    try:
        start_campaign(request.app.state.engine, user.id, campaign_id)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/respec/start")
async def start_respec(request: Request, campaign_id: int) -> Response:
    """Open the respec form for a character. The form itself checks the option, who plays the
    character, and that no turn or encounter is running."""
    page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "character").strip()
    return RedirectResponse(f"/campaigns/{campaign_id}?respec={quote(name)}", status_code=303)


@router.post("/{campaign_id}/respec/reroll")
async def reroll_respec_stats(request: Request, campaign_id: int) -> Response:
    """Roll the stats a rebuilding player is choosing between again. The stats panel asks for
    JSON so it can update the cards in place, the way the creation page's Randomize does; a
    browser without scripts posts the form and gets the form again."""
    user = page_user(request)
    await verify_csrf(request)
    wants_json = "application/json" in request.headers.get("accept", "")
    form = await request.form()
    name = form_text(form, "character").strip()
    try:
        if not name:
            raise InvalidInput("choose a character to respec")
        rolled = _roll_respec_stats(request, user, campaign_id, name)
    except InvalidInput as exc:
        if wants_json:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return _campaign_page(request, user, campaign_id, 400, str(exc), respec=name)
    if wants_json:
        return JSONResponse({"stats": rolled})
    return RedirectResponse(f"/campaigns/{campaign_id}?respec={quote(name)}", status_code=303)


@router.post("/{campaign_id}/respec")
async def submit_respec(request: Request, campaign_id: int) -> Response:
    """Rebuild the player's character, or a hireling they play for, from the creation form. The
    character keeps their name, pronouns, flavor details, gear, and place in the story, while
    levels and advancement picks are refunded."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    name = form_text(form, "character").strip()
    starting_level = 1
    try:
        campaign = get_campaign(engine, user.id, campaign_id)
        state = campaign_world(engine, user.id, campaign.id).state
        rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
        if rule_set is None:
            raise InvalidInput("that campaign's rule set is no longer available")
        spec = character_spec(library, campaign, rule_set)
        rolled = request.session.get(_respec_roll_key(campaign_id, name))
        rolled_stats = {stat.id for stat in spec.stats.values() if stat.derived is None}
        if not isinstance(rolled, dict) or set(rolled) != rolled_stats:
            _roll_respec_stats(request, user, campaign_id, name)
            return _campaign_page(
                request,
                user,
                campaign_id,
                400,
                "Your stats were rolled again. Review them and rebuild your character.",
                respec=name,
            )
        mechanical = tuple(field.id for field in spec.fields.values() if not field.flavor)
        submitted = submission_from_form(spec, form, only_fields=mechanical)
        problem = check_arguments(character_schema(spec), submitted)
        if problem:
            raise InvalidInput(problem)
        creation_picks, creation_form = _creation_pick_choices(form, submitted, spec, rule_set)
        starting_level = respec_character(
            engine,
            library,
            user.id,
            campaign_id,
            name=name,
            rolled=rolled,
            submitted=submitted,
            creation_picks=creation_picks,
            creation_form=creation_form,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc), respec=name)
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc), respec=name)
    request.session.pop(_respec_roll_key(campaign_id, name), None)
    _flash(request, f"{name} has been respecced.")
    if (
        starting_level > 1
        and rule_set is not None
        and level_up_service.start_level_rules(rule_set) is not None
    ):
        return RedirectResponse(
            f"/campaigns/{campaign_id}/advancement?character={quote(name)}", status_code=303
        )
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.get("/{campaign_id}/advancement")
def advancement_page(request: Request, campaign_id: int) -> Response:
    """The player's level-up or Advancement page, for their character or a hireling."""
    user = page_user(request)
    return _advancement_page(
        request, user, campaign_id, character=request.query_params.get("character", "")
    )


@router.post("/{campaign_id}/advancement")
async def submit_advancement(request: Request, campaign_id: int) -> Response:
    """Apply a level-up, a pool of advancement picks, or an Advancement option."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    state = campaign_world(engine, user.id, campaign.id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        return _campaign_page(
            request, user, campaign_id, 400, "that rule set is no longer available"
        )
    world = custom_content.world_content_for_campaign(library, campaign, state, rule_set=rule_set)
    viewer_pc = state.player_character(user.id)
    requested = str(form.get("character", "")).strip()
    target = None
    if requested:
        target = next(
            (
                character
                for character in level_up_service.controlled_characters(state, user.id)
                if name_key(character.name) == name_key(requested)
            ),
            None,
        )
        if target is None:
            return _campaign_page(
                request, user, campaign_id, 400, "that character is not yours to advance"
            )
    character_name = (
        target.name if target is not None else (viewer_pc.name if viewer_pc is not None else None)
    )
    try:
        applied = level_up_service.apply_page(
            engine, campaign.id, rule_set, world, dict(form), character_name
        )
    except InvalidInput as exc:
        return _advancement_page(
            request,
            user,
            campaign_id,
            400,
            str(exc),
            character=target.name if target is not None else "",
        )
    try:
        remaining = level_up_service.pages_for_player(engine, campaign.id, rule_set, world, user.id)
    except InvalidInput:
        remaining = []
    _flash(request, _advancement_done_message(applied, remaining))
    if remaining:
        next_page = remaining[0]
        if name_key(next_page.character) == name_key(applied.character):
            # Keep the player on the same character's next step, such as banked picks or a
            # second level, instead of jumping to another character's page.
            return RedirectResponse(
                f"/campaigns/{campaign_id}/advancement?character={quote(next_page.character)}",
                status_code=303,
            )
        return RedirectResponse(f"/campaigns/{campaign_id}/advancement", status_code=303)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


def _advancement_done_message(
    applied: level_up_service.AdvancementPage,
    remaining: Sequence[level_up_service.AdvancementPage],
) -> str:
    """Say what the submission did, and what is still waiting, so a redirect to another
    advancement page never arrives without an explanation."""
    if applied.kind == level_up_service.LEVEL and applied.summary:
        message = f"{applied.character} reached level {applied.summary.get('new_level', '?')}."
    elif applied.kind == level_up_service.OPTION:
        message = f"{applied.character} took the {applied.label}."
    else:
        message = f"Saved {applied.character}'s picks."
    if not remaining:
        return message
    next_page = remaining[0]
    if name_key(next_page.character) == name_key(applied.character):
        if next_page.kind == level_up_service.LEVEL:
            return f"{message} Another level is ready."
        if next_page.kind == level_up_service.OPTION:
            return f"{message} Another {next_page.label} is ready."
        return f"{message} Spend the remaining picks, or save them for later."
    if next_page.kind == level_up_service.LEVEL:
        waiting = "a hireling level-up" if next_page.hireling else "a level-up"
    elif next_page.kind == level_up_service.OPTION:
        waiting = "a hireling advancement" if next_page.hireling else "an advancement"
    else:
        waiting = "hireling picks" if next_page.hireling else "picks"
    return f"{message} Next: {next_page.character} has {waiting} waiting."


@router.get("/{campaign_id}/export")
def export_campaign_file(request: Request, campaign_id: int) -> Response:
    """Download the campaign row and its complete event log as one compressed file."""
    user = page_user(request)
    try:
        filename, payload = campaign_files.export_campaign(
            request.app.state.engine, user.id, campaign_id
        )
    except Conflict as exc:
        return PlainTextResponse(str(exc), status_code=409)
    except InvalidInput as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return Response(
        content=payload,
        media_type="application/zstd",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/{campaign_id}/convert")
async def convert_campaign_page(request: Request, campaign_id: int) -> Response:
    """Upgrade an older-major campaign in place after replaying its rewritten log."""
    user = page_user(request)
    await verify_csrf(request)
    campaign = get_owned_campaign(request.app.state.engine, user.id, campaign_id)
    if campaign.major_version == CAMPAIGN_MAJOR_VERSION:
        _flash(
            request,
            f"This campaign already plays on Cygnus Loom {CAMPAIGN_MAJOR_VERSION}.",
        )
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    adapter = _upgrade_adapter(campaign.major_version)
    if adapter is None:
        _flash(
            request,
            f"There is no upgrade path from Cygnus Loom {campaign.major_version} to "
            f"Cygnus Loom {CAMPAIGN_MAJOR_VERSION}.",
            "error",
        )
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    try:
        adapter.convert_campaign(
            request.app.state.engine,
            user.id,
            campaign_id,
            request.app.state.content,
        )
    except (Conflict, InvalidInput) as exc:
        _flash(request, f"Could not upgrade the campaign: {exc}", "error")
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.get("/{campaign_id}")
def campaign_page(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    return _campaign_page(
        request,
        user,
        campaign_id,
        respec=request.query_params.get("respec", ""),
        party=request.query_params.get("party", ""),
    )


@router.get("/{campaign_id}/location")
def campaign_location(request: Request, campaign_id: int) -> Response:
    """The location dialog's body: the place's details and its map roster."""
    user = page_user(request)
    return _campaign_page(request, user, campaign_id, location_fragment=True)


@router.get("/{campaign_id}/live")
def campaign_live(request: Request, campaign_id: int) -> Response:
    """The campaign's views on their own, so a finished turn can replace them in place.

    The turn stream used to reload the whole page when the GM finished or asked the player
    something. On a slow connection that reload is a white screen and a fresh round trip. This
    fragment carries the same state without the shell, so the player keeps their place."""
    user = page_user(request)
    return _campaign_page(request, user, campaign_id, fragment=True)


@router.get("/{campaign_id}/turn-status")
def turn_status(request: Request, campaign_id: int) -> Response:
    """Whether the GM is still working on the campaign's open turn.

    The page polls this while it streams a reply. A stream can die without ending, or fall silent
    for minutes behind a slow provider, and then the player's composer stays disabled even though
    the turn is over. The poll sees the turn end and reloads the page.
    """
    user = page_user(request)
    engine = request.app.state.engine
    get_campaign(engine, user.id, campaign_id)
    return JSONResponse(_turn_snapshot(engine, campaign_id, request.app.state.typing))


@router.post("/{campaign_id}/typing")
async def typing_heartbeat(request: Request, campaign_id: int) -> Response:
    """Record that the player is composing a message, or that they stopped.

    Typing is a hint, not campaign state: the composer sends it while the box holds text, and it
    expires on its own. Every page receives it in the live snapshot it already watches."""
    user = page_user(request)
    engine = request.app.state.engine
    campaign = get_campaign(engine, user.id, campaign_id)
    await verify_csrf(request)
    form = await request.form()
    if form_text(form, "active") == "0":
        request.app.state.typing.stop(campaign.id, user.id)
    else:
        # The composer renders the name server-side, so the hint names the character the player
        # speaks for without folding the campaign log on every keystroke.
        name = form_text(form, "name").strip() or public_name(user)
        request.app.state.typing.note(campaign.id, user.id, name)
    return Response(status_code=204)


@router.post("/{campaign_id}/quick-action")
async def record_quick_action(request: Request, campaign_id: int) -> Response:
    """Remember that a player tapped a quick action or pinned it to the action bar, so every
    device shows the same recent order and pinned actions."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    get_campaign(engine, user.id, campaign_id)
    try:
        with session_scope(engine) as db:
            pinned_text = form_text(form, "pinned").strip()
            if pinned_text:
                result = quick_actions_service.pin_quick_action(
                    db,
                    campaign_id,
                    user.id,
                    form_text(form, "character"),
                    form_text(form, "action"),
                    pinned_text not in ("0", "false", "off"),
                )
            else:
                result = quick_actions_service.record_quick_action(
                    db,
                    campaign_id,
                    user.id,
                    form_text(form, "character"),
                    form_text(form, "action"),
                )
    except InvalidInput as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result)


def _newest_event(engine: Any, campaign_id: int) -> int:
    with session_scope(engine) as db:
        return last_event_id(db, campaign_id)


def _turn_snapshot(
    engine: Any,
    campaign_id: int,
    typing: TypingRegistry,
    *,
    newest_event: int | None = None,
    busy: bool | None = None,
    typers: tuple[Typer, ...] | None = None,
    activity: str | None = None,
    reply: str | None = None,
) -> dict[str, Any]:
    """What every page needs to know about the table: the newest event, whose turn it is, who
    is typing, and what the GM is doing. Both the status endpoint and the live stream send this
    shape. `newest_event`, `busy`, `typers`, `activity`, and `reply` may be passed when the
    caller just read them, which spares a second query."""
    if newest_event is None:
        newest_event = _newest_event(engine, campaign_id)
    if busy is None:
        busy = turn_busy(campaign_id)
    if typers is None:
        typers = typing.active(campaign_id)
    if activity is None or reply is None:
        live_activity, live_reply = turn_progress(campaign_id)
        activity = live_activity if activity is None else activity
        reply = live_reply if reply is None else reply
    with session_scope(engine) as db:
        state = load_state(db, campaign_id)
    newest = newest_event
    turn = state.turn
    if turn is None:
        status = "idle"
    elif busy:
        status = "busy"
    elif turn.failed is not None:
        status = "failed"
    elif turn.prompt is not None:
        status = "prompt"
    else:
        status = "busy"
    running = busy and turn is not None
    actor_id = turn.player_id if turn is not None else None
    actor = turn.player_name if turn is not None else ""
    pending_for = None
    if turn is not None and turn.prompt is not None:
        pending_for, _prompt_name = state.prompt_owner(turn)
    if state.encounter is not None and state.encounter.acting:
        acting = state.characters.get(name_key(state.encounter.acting))
        if acting is not None:
            if acting.kind == PC_KIND and not getattr(state.encounter, "gm_played", False):
                actor_id = state.owner_of(acting)
                actor = acting.player_name or acting.name
            else:
                # The GM plays an NPC's or a GM-played hireling's turn; no player owns it.
                actor_id = None
                actor = acting.name
    return {
        "status": status,
        "running": running,
        "event": newest,
        "turn": turn.opener if turn is not None else 0,
        "actor_id": actor_id,
        "actor": actor,
        "pending_for": pending_for,
        "typing": [{"id": typer.user_id, "name": typer.name} for typer in typers],
        "activity": activity,
        "reply": reply,
    }


@router.get("/{campaign_id}/events")
def campaign_events(request: Request, campaign_id: int) -> Response:
    """A live stream of the campaign's newest event and whose turn it is.

    Every player's page watches this, so a turn one player starts updates the whole table
    without a reload. The stream sends a snapshot whenever it changes, checked against the
    database so a turn written by another server process is seen too."""
    user = page_user(request)
    engine = request.app.state.engine
    get_campaign(engine, user.id, campaign_id)
    return StreamingResponse(
        _event_lines(engine, campaign_id, request.app.state.typing),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _event_lines(engine: Any, campaign_id: int, typing: TypingRegistry) -> AsyncIterator[str]:
    last_payload = ""
    last_key: tuple[int, bool, tuple[Typer, ...], str, str] | None = None
    heartbeat = 0
    while True:
        try:
            newest = _newest_event(engine, campaign_id)
            busy = turn_busy(campaign_id)
            typers = typing.active(campaign_id)
            activity, reply = turn_progress(campaign_id) if busy else ("", "")
            key = (newest, busy, typers, activity, reply)
            if key != last_key:
                last_key = key
                # Only replay the log when something has actually changed. An idle stream
                # otherwise costs one small query a second, however long the campaign is.
                snapshot = _turn_snapshot(
                    engine,
                    campaign_id,
                    typing,
                    newest_event=newest,
                    busy=busy,
                    typers=typers,
                    activity=activity,
                    reply=reply,
                )
                payload = json.dumps(snapshot)
                if payload != last_payload:
                    last_payload = payload
                    heartbeat = 0
                    yield f"data: {payload}\n\n"
                    await asyncio.sleep(EVENT_POLL_SECONDS)
                    continue
        except SQLAlchemyError:
            # The database may be gone. End the stream; the page's next action tells the player.
            return
        heartbeat += 1
        if heartbeat >= 15:
            heartbeat = 0
            yield ": keep-alive\n\n"
        await asyncio.sleep(EVENT_POLL_SECONDS)


@router.get("/{campaign_id}/map")
def map_fragment(request: Request, campaign_id: int) -> Response:
    """The map panel on its own, so the page can redraw it while the GM is still working.

    Creating an encounter takes the GM a dozen tool calls: the map, the joining sides, initiative,
    and every placement. Refreshing this fragment during the turn lets the player watch the board
    fill in instead of waiting for the finished scene.
    """
    user = page_user(request)
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    world = campaign_world(engine, user.id, campaign.id)
    rule_set = custom_content.rule_set_for_campaign(library, campaign, world.state)
    viewer_pc = world.state.player_character(user.id)
    encounter = encounter_view(
        world.state,
        rule_set.grid if rule_set else None,
        rule_set.combat if rule_set else None,
        rule_set.terrain if rule_set else None,
        rule_set.encounter_objects if rule_set else None,
    )
    local_map = _local_map(world.state, rule_set, viewer_pc)
    return render(
        request,
        "campaign_map.html",
        world_map=map_view(
            world.state,
            rule_set.world_terrain if rule_set else None,
            pc=viewer_pc,
            roads=rule_set.roads if rule_set else None,
            threats=rule_set.threats if rule_set else None,
        ),
        time=time_view(world.state, rule_set.clock if rule_set else None),
        encounter=encounter,
        encounter_rows=_encounter_rows(encounter) if encounter is not None else [],
        local_map=local_map,
        local_map_rows=_encounter_rows(local_map) if local_map is not None else [],
        vehicle_panels=vehicle_panels(
            world.state,
            rule_set.vehicle_slots if rule_set else None,
            rule_set.improvements if rule_set else None,
            viewer_pc.location if viewer_pc else None,
            rule_set.vehicles if rule_set else None,
        ),
        map_fragment=True,
    )


def _owns_pack(state: CampaignState, character: Character, user_id: int) -> bool:
    """Whether this viewer may read the character's pack."""
    if character.hireling:
        return state.controller_of(character) == user_id
    return character.kind == PC_KIND and state.owned_by(character, user_id)


@router.get("/{campaign_id}/compendium")
def compendium_fragment(request: Request, campaign_id: int) -> Response:
    """The campaign's compendium on its own, loaded when the player opens the Compendium view."""
    user = page_user(request)
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    world = campaign_world(engine, user.id, campaign.id)
    rule_set = custom_content.rule_set_for_campaign(library, campaign, world.state)
    compendium = compendium_view(
        library,
        campaign.rule_set,
        campaign.world_template,
        world.state,
        table_genres=(
            effective_table_genres(campaign.table_genres, rule_set)
            if rule_set is not None
            else None
        ),
        rule_set=rule_set,
        world=custom_content.setting_template_for_campaign(library, campaign),
    )
    return render_fragment(
        request,
        "_compendium.html",
        compendium=compendium,
        campaign=campaign,
        standalone=False,
    )


@router.get("/{campaign_id}/statblock")
def statblock_fragment(request: Request, campaign_id: int, name: str = "") -> Response:
    """One character's statblock on its own, for the dialog a character's name opens.

    The dialog is player-facing. An NPC's description is a GM record that may hold secrets, so
    only what the player has learned about them is shown. A character with a bestiary entry also
    links to that entry. A party member whose pack the viewer may read also gets an Inventory
    tab beside the character sheet. A visible single-monster threat opens here too, with its harm
    capacity, armor, tags, and moves in place of a character sheet.
    """
    user = page_user(request)
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    world = campaign_world(engine, user.id, campaign.id)
    rule_set = custom_content.rule_set_for_campaign(library, campaign, world.state)
    if rule_set is None:
        raise NotFound("this campaign's rule set is not available")
    character = world.state.named(name)
    if not isinstance(character, Character):
        threat = _visible_threat(world.state, name)
        if threat is None:
            raise NotFound(f"there is no character named {name!r}")
        return _threat_statblock(request, threat)
    content = custom_content.world_content_for_campaign(
        library, campaign, world.state, rule_set=rule_set
    )
    # A player character's and a hireling's options are the player's own reading of the sheet.
    # An NPC's fields, like its description, are GM records and stay out of the player's view.
    own_sheet = character.hireling or character.kind == PC_KIND
    try:
        block = get_statblock(
            world.state,
            name,
            rule_set.character,
            rule_set.combat,
            rule_set.conditions,
            rule_set.inventory,
            rule_set.hooks,
            rule_set.counters,
            track_inventory=campaign.use_inventory_space,
            currency=rule_set.marketplace.currency if rule_set.marketplace else "",
            monsters={**rule_set.monsters, **content.monsters},
            include_description=False,
            include_fields=own_sheet,
        )
    except InvalidInput as exc:
        raise NotFound(str(exc)) from exc
    points = hit_points(character, rule_set.hp_stat)
    # A hireling is shaped like a player character, so it has to be told apart first.
    if character.hireling:
        kind = "Hireling"
        description = character.summary or character.description
    elif character.kind == PC_KIND:
        kind = "Player character"
        description = character.description
    else:
        kind = "NPC"
        known = world.state.known.get(name_key(character.name))
        description = known.description if known is not None else ""
    compendium = compendium_view(
        library,
        campaign.rule_set,
        campaign.world_template,
        world.state,
        rule_set=rule_set,
        world=custom_content.setting_template_for_campaign(library, campaign),
    )
    entry = (
        compendium.creature_links.get(character.name)
        or compendium.creature_links.get(name_key(character.name))
        or ""
    )
    # A party member's pack joins their sheet in the dialog when the viewer may read it.
    inventory = (
        character_inventory_view(
            rule_set.character,
            character,
            rule_set.inventory,
            compendium.item_links,
            track_inventory=campaign.use_inventory_space,
        )
        if own_sheet
        and rule_set.inventory is not None
        and not character.retired
        and _owns_pack(world.state, character, user.id)
        else None
    )
    sheet = None
    rows: list[dict[str, str]] = []
    lists: list[dict[str, object]] = []
    notes: list[str] = []
    if own_sheet:
        magic = rule_set.magic
        quick_actions = QuickActionContext(
            rules=rule_set.quick_actions,
            unarmed=rule_set.combat is not None and rule_set.combat.mode != "none",
            prepared_magic=rule_set.capabilities.magic == "prepared",
            item_kind_icons=magic.item_kind_icons if magic is not None else {},
        )
        sheet = character_sheet_view(
            rule_set.character,
            character,
            conditions=rule_set.conditions,
            counters=rule_set.counters,
            ability_entries=compendium.ability_links,
            sheet_entries=compendium.sheet_links,
            hp_stat=rule_set.hp_stat,
            level_up=next(iter(rule_set.level_ups.values()), None),
            options=world.state.options,
            quick_actions=quick_actions,
            hooks=rule_set.hooks,
            rule_data=rule_set.rule_data,
            wage_currency=rule_set.clock.wage_currency if rule_set.clock else "",
            description="",
            status_hooks=rule_set.hooks if not character.hireling else None,
        )
        combat_labels = (
            "Armor",
            "Worn armor",
            "Attacks",
            "Attacks per action",
            "Abilities",
            "Large group",
            "Harm",
            "Status",
            "Timers",
            "Injuries",
        )
        for line in block["statblock"]:
            label, separator, value = line.partition(": ")
            if not separator or label not in combat_labels:
                continue
            # The sheet vitals already show AC when the rule set tracks defense.
            if label == "Armor" and sheet.defense is not None:
                continue
            rows.append({"label": label, "value": value})
        if not any(row["label"] == "Attacks" for row in rows):
            weapons = [
                action
                for action in sheet.quick_actions
                if action.group == "weapons" and action.id != "unarmed"
            ] or [action for action in sheet.quick_actions if action.group == "weapons"]
            if weapons:
                attacks = []
                for action in weapons:
                    meta = action.meta.removeprefix("Damage ").removeprefix("Harm ").strip()
                    attacks.append(
                        f"{action.label} {meta}"
                        if meta and meta not in ("Weapon", "Unarmed strike")
                        else action.label
                    )
                rows.insert(0, {"label": "Attacks", "value": ", ".join(attacks)})
    else:
        rows, lists, notes = _statblock_parts(block["statblock"])
    return render_fragment(
        request,
        "_statblock.html",
        statblock={
            "name": block["name"],
            "kind": kind,
            "location": block["location"] or "",
            "description": description,
            "hp": points[0] if points is not None else None,
            "hp_max": points[1] if points is not None else None,
            "sheet": sheet,
            "inventory": inventory,
            "rows": rows,
            "lists": lists,
            "notes": notes,
            "lines": block["statblock"],
            "entry": entry,
        },
        sheet_links=compendium.sheet_links,
        item_kind_icons=rule_set.magic.item_kind_icons if rule_set.magic is not None else {},
    )


def _visible_threat(state: CampaignState, name: str) -> Threat | None:
    """A threat the player may read a statblock for. A threat the GM has not revealed is not
    theirs to see."""
    wanted = name_key(name)
    return next(
        (
            threat
            for threat in state.threats.values()
            if threat.visible and name_key(threat.name) == wanted
        ),
        None,
    )


def _statblock_parts(
    lines: Sequence[str],
) -> tuple[list[dict[str, str]], list[dict[str, object]], list[str]]:
    """Group a raw statblock into labelled rows, feature lists, and short notes. The raw
    lines stay the GM's record; this only picks a readable layout for the dialog."""
    rows: list[dict[str, str]] = []
    features: list[str] = []
    notes: list[str] = []
    for line in lines:
        if line == "Features:":
            continue
        if line.startswith("• "):
            features.append(line.removeprefix("• "))
            continue
        label, separator, value = line.partition(": ")
        if separator:
            rows.append({"label": label, "value": value})
        elif line:
            notes.append(line)
    lists = [{"heading": "Features", "items": features}] if features else []
    return rows, lists, notes


def _threat_statblock(request: Request, threat: Threat) -> Response:
    """A threat's statblock in the same dialog a monster opens. A threat has a harm capacity
    rather than hit points, and moves rather than attacks that roll, so the rows say so."""
    rows: list[dict[str, str]] = []
    if threat.armor:
        rows.append({"label": "Armor", "value": str(threat.armor)})
    if threat.attack:
        rows.append({"label": "Attack", "value": str(threat.attack)})
    if threat.magnitude:
        rows.append({"label": "Magnitude", "value": str(threat.magnitude)})
    if threat.tags:
        rows.append({"label": "Tags", "value": ", ".join(threat.tags)})
    if threat.conditions:
        rows.append({"label": "Conditions", "value": ", ".join(threat.conditions)})
    lists = [{"heading": "Moves", "items": list(threat.moves)}] if threat.moves else []
    notes = ["Broken"] if threat.broken else []
    return render_fragment(
        request,
        "_statblock.html",
        statblock={
            "name": threat.name,
            "kind": threat.kind.title() if threat.kind else "Threat",
            "location": threat.location,
            "description": threat.description,
            "hp": threat.harm,
            "hp_max": threat.harm_max,
            "hp_label": "Harm",
            "sheet": None,
            "rows": rows,
            "lists": lists,
            "notes": notes,
            "lines": [],
            "entry": "",
        },
        sheet_links={},
    )


@router.get("/{campaign_id}/inventory/item")
def inventory_item_fragment(
    request: Request, campaign_id: int, character: str = "", item: str = ""
) -> Response:
    """One carried item's description and stats, for the dialog an inventory card opens. Only
    the viewer's own character and the hirelings they play for are shown."""
    user = page_user(request)
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    world = campaign_world(engine, user.id, campaign.id)
    rule_set = custom_content.rule_set_for_campaign(library, campaign, world.state)
    if rule_set is None or rule_set.inventory is None:
        raise NotFound("this campaign has no inventory")
    found = world.state.named(character)
    if not isinstance(found, Character):
        raise NotFound(f"there is no character named {character!r}")
    if not _owns_pack(world.state, found, user.id):
        raise NotFound("this character's pack is not yours")
    compendium = compendium_view(
        library,
        campaign.rule_set,
        campaign.world_template,
        world.state,
        rule_set=rule_set,
        world=custom_content.setting_template_for_campaign(library, campaign),
    )
    detail = inventory_item_detail(
        rule_set.character,
        found,
        rule_set.inventory,
        compendium.sheet_links,
        campaign.use_inventory_space,
        item,
    )
    if detail is None:
        raise NotFound(f"{found.name} carries no item named {item!r}")
    inventory_view, group, stack = detail
    magic = rule_set.magic
    return render_fragment(
        request,
        "_inventory_item.html",
        item=stack.item,
        stack=stack,
        group=group,
        inventory=inventory_view,
        item_kind_icons=magic.item_kind_icons if magic is not None else {},
    )


@router.get("/{campaign_id}/character/edit")
def character_edit_fragment(
    request: Request, campaign_id: int, character: str = "", name: str = ""
) -> Response:
    """The details a player may change on a character they play, for the dialog opened from a
    character sheet or the Characters page. A player character offers its flavor fields; a
    hireling offers its mechanical fields, since its flavor belongs to the GM."""
    user = page_user(request)
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    state = campaign_world(engine, user.id, campaign.id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        raise NotFound("this campaign's rule set is not available")
    character = character or name
    try:
        target, fields = character_field_service.character_fields(
            engine, user.id, campaign_id, character, rule_set.character
        )
    except InvalidInput as exc:
        raise NotFound(str(exc)) from exc
    return render_fragment(
        request,
        "_character_edit.html",
        character=target,
        campaign=campaign,
        fields=_editable_field_views(rule_set.character, target, fields),
        source=request.query_params.get("from", ""),
    )


@router.post("/{campaign_id}/character/fields")
async def change_character_fields(request: Request, campaign_id: int) -> Response:
    """Save the flavor details a player changed on their character, or the mechanical details of
    a hireling they play for."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    state = campaign_world(engine, user.id, campaign.id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        return _campaign_page(
            request, user, campaign_id, 400, "that rule set is no longer available"
        )
    name = form_text(form, "character")
    source = form_text(form, "from")
    try:
        _, fields = character_field_service.character_fields(
            engine, user.id, campaign_id, name, rule_set.character
        )
        submitted: dict[str, str] = {}
        for field in fields:
            field_name = f"field-{field.id}"
            written_name = f"{field_name}{WRITE_IN_SUFFIX}"
            if field_name not in form and written_name not in form:
                # A partial form must not clear a field it never showed.
                continue
            value = form_text(form, field_name)
            if field.table is not None and field.flavor:
                written = form_text(form, written_name).strip()
                if written:
                    value = written
            submitted[field.id] = value
        character_field_service.set_character_fields(
            engine, user.id, campaign_id, name, submitted, rule_set.character
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    _flash(request, "Character details saved.")
    anchor = "#view-characters" if source == "characters" else "#view-play"
    return RedirectResponse(f"/campaigns/{campaign_id}{anchor}", status_code=303)


def _editable_field_views(
    spec: Any, character: Character, fields: Sequence[Any]
) -> list[dict[str, Any]]:
    """The editable fields as the dialog shows them, with their current value and, for a table,
    the options it offers. A value the player wrote in is kept as an option of its own."""
    views = []
    for field in fields:
        value = character.fields.get(field.id, "")
        options = []
        if field.table is not None:
            for option in spec.tables[field.table]:
                title = option.name or option.description
                options.append(
                    {
                        "value": option.value,
                        "title": title,
                        "detail": option.description if option.name is not None else "",
                    }
                )
            if value and value not in {option["value"] for option in options}:
                options.append({"value": value, "title": value, "detail": "Written by you"})
        views.append(
            {
                "id": field.id,
                "name": field.name,
                "description": field.description,
                "value": value,
                "table": field.table is not None,
                "flavor": field.flavor,
                "options": options,
            }
        )
    return views


@router.post("/{campaign_id}/model")
async def change_model(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    model = form_text(form, "model")
    try:
        set_campaign_model(
            request.app.state.engine,
            request.app.state.catalog.model_ids(),
            user.id,
            campaign_id,
            model,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/inventory-space")
async def change_inventory_space(request: Request, campaign_id: int) -> Response:
    """Turn the rule set's inventory space on or off for the owner's campaign."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        set_campaign_inventory_space(
            request.app.state.engine,
            user.id,
            campaign_id,
            form_text(form, "use_inventory_space") == "1",
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/survival-needs")
async def change_survival_needs(request: Request, campaign_id: int) -> Response:
    """Turn food, water, and rest privation on or off for the owner's campaign."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        set_campaign_survival_needs(
            request.app.state.engine,
            user.id,
            campaign_id,
            form_text(form, "use_survival_needs") == "1",
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/settings")
async def change_campaign_settings(request: Request, campaign_id: int) -> Response:
    """Save the owner's model, campaign name, and campaign options from the Settings page."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    start_level: int | None = None
    follow_owner_level: bool | None = None
    allow_respec: bool | None = None
    options: dict[str, Any] | None = None
    campaign_options: Any = None
    try:
        campaign = get_campaign(engine, user.id, campaign_id)
        state = campaign_world(engine, user.id, campaign_id).state
        rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
        if rule_set is not None and level_up_service.start_level_rules(rule_set) is not None:
            raw_follow = [
                value for value in form.getlist("follow_owner_level") if isinstance(value, str)
            ]
            if raw_follow:
                follow_owner_level = "1" in raw_follow
            if follow_owner_level is False:
                raw_level = form_text(form, "start_level")
                if raw_level:
                    try:
                        start_level = int(raw_level)
                    except ValueError:
                        raise InvalidInput("the starting level must be a whole number") from None
                    level_up_service.check_start_level(rule_set, start_level)
            elif follow_owner_level is True:
                # Following starts at once, so the option shows the owner's current level.
                state = campaign_world(engine, user.id, campaign_id).state
                start_level = level_up_service.owner_pc_level(state, rule_set)
        raw_respec = [value for value in form.getlist("allow_respec") if isinstance(value, str)]
        if raw_respec:
            allow_respec = "1" in raw_respec
        if rule_set is not None:
            campaign_options = campaign_spec(library, campaign, rule_set)
            include_starting = not state.opened
            if any(
                f"campaign-{field.id}" in form
                for field in campaign_options.offered_fields()
                if include_starting or not (field.starting or field.starting_party)
            ):
                options = campaign_submission_from_form(
                    campaign_options,
                    form,
                    base=None if include_starting else state.options,
                )
        update_campaign_settings(
            engine,
            request.app.state.catalog.model_ids(),
            user.id,
            campaign_id,
            model=form_text(form, "model"),
            inventory_space=form_text(form, "use_inventory_space") == "1",
            survival_needs=form_text(form, "use_survival_needs") == "1",
            label=form_text(form, "label"),
            start_level=start_level,
            follow_owner_level=follow_owner_level,
            setting=form_text(form, "setting") if "setting" in form else None,
            table_genres=(
                [value for value in form.getlist("table_genres") if isinstance(value, str)]
                if form_text(form, "table_genres_present") == "1"
                else None
            ),
            table_tones=(
                [value for value in form.getlist("table_tones") if isinstance(value, str)]
                if form_text(form, "table_tones_present") == "1"
                else None
            ),
            allow_respec=allow_respec,
            gm_plays_hirelings=form_text(form, "gm_plays_hirelings") == "1",
            options=options,
            campaign_options=campaign_options,
            rule_set=rule_set,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    _flash(request, "Settings saved.")
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/documents")
async def add_campaign_documents(request: Request, campaign_id: int) -> Response:
    """Add one or more source documents to a campaign the owner controls."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    settings = request.app.state.settings
    save_to_library = form_text(form, "save_to_library").strip() == "1"
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        prepared, upload_token = await _upload_entries(
            form,
            owner_id=user.id,
            campaign_id=campaign.id or campaign_id,
            required=True,
        )
        quote = documents_service.quote_documents(
            engine,
            settings,
            campaign.owner_id,
            campaign.model,
            prepared,
            force_charges=campaign.force_credit_charges,
        )
        if quote.total > 0:
            if not quote.affordable:
                raise InvalidInput(
                    documents_service.shortfall_message(quote.total, quote.balance, len(prepared))
                )
            if form_text(form, "confirm_upload").strip() != "1":
                if not upload_token:
                    upload_token = documents_service.hold_upload(
                        user.id, campaign.id or campaign_id, prepared
                    ).token
                credits_text = "1 credit" if quote.total == 1 else f"{quote.total} credits"
                return _upload_confirm_page(
                    request,
                    heading="Confirm source documents",
                    action=f"/campaigns/{campaign_id}/documents",
                    cancel_url=f"/campaigns/{campaign_id}#view-settings",
                    token=upload_token,
                    quote=quote,
                    fields={"save_to_library": "1"} if save_to_library else {},
                    submit_label=f"Upload · {credits_text}",
                    busy_label="Uploading documents…",
                )
        added = documents_service.add_documents(
            engine,
            settings,
            campaign,
            prepared,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    documents_service.discard_upload(upload_token)
    for summary, _price in added:
        if save_to_library:
            documents_service.set_library_item_id(engine, summary.id, -1)
        documents_service.record_added(engine, campaign.id or campaign_id, summary)
    _start_document_indexing(request, campaign, [summary for summary, _price in added])
    names = ", ".join(summary.name for summary, _price in added)
    noun = "document" if len(added) == 1 else "documents"
    pronoun = "it" if len(added) == 1 else "them"
    charged = sum(price for _summary, price in added)
    cost = ""
    if charged:
        credit_noun = "credit" if charged == 1 else "credits"
        cost = f" Charged {charged} {credit_noun}."
    _flash(
        request,
        f"Added source {noun}: {names}. The GM will use {pronoun} from the next reply.{cost}",
    )
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/library")
async def add_campaign_library(request: Request, campaign_id: int) -> Response:
    """Add reusable documents and JSON definition packs from the owner's own library."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        selected = _selected_library_ids(form)
        if not selected:
            raise InvalidInput("choose one or more library items to add")
        plan = library_documents.plan_campaign_additions(
            engine, user.id, selected, campaign.rule_set
        )
        processing = list(plan.processing_documents)
        quote = None
        if processing:
            entries = library_documents.processing_entries(plan)
            quote = documents_service.quote_documents(
                engine,
                settings,
                campaign.owner_id,
                campaign.model,
                entries,
                force_charges=campaign.force_credit_charges,
            )
            if quote.total > 0:
                if not quote.affordable:
                    raise InvalidInput(
                        documents_service.shortfall_message(
                            quote.total, quote.balance, len(entries)
                        )
                    )
                if form_text(form, "confirm_upload").strip() != "1":
                    credits_text = (
                        "1 credit" if quote.total == 1 else f"{quote.total} credits"
                    )
                    return _upload_confirm_page(
                        request,
                        heading="Confirm library documents",
                        action=f"/campaigns/{campaign_id}/library",
                        cancel_url=f"/campaigns/{campaign_id}#view-settings",
                        token="",
                        quote=quote,
                        fields={
                            "library_items": ",".join(str(item) for item in selected)
                        },
                        submit_label=f"Add from library · {credits_text}",
                        busy_label="Adding library content…",
                    )
        added, charged = library_documents.add_processing_documents(
            engine, settings, campaign, [], processing
        )
        applied = library_documents.apply_ready_and_packs(
            engine, request.app.state.content, campaign, plan
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    if added:
        _start_document_indexing(request, campaign, added)
    document_count = len(added) + len(applied["documents"])
    definition_count = len(applied["added"])
    parts: list[str] = []
    if document_count:
        parts.append(f"{document_count} source document{'' if document_count == 1 else 's'}")
    if definition_count:
        parts.append(f"{definition_count} custom definition{'' if definition_count == 1 else 's'}")
    summary = " and ".join(parts) or "no new content"
    cost = ""
    if charged:
        cost = f" Charged {charged} credit{'' if charged == 1 else 's'}."
    _flash(request, f"Added {summary} from your library.{cost}")
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/documents/{document_id}/save-to-library")
async def save_campaign_document_to_library(
    request: Request, campaign_id: int, document_id: int
) -> Response:
    """Copy an existing campaign document into the owner's library."""
    user = page_user(request)
    await verify_csrf(request)
    engine = request.app.state.engine
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        _item_id, saved_variant = library_documents.save_campaign_document_now(
            engine, request.app.state.content, campaign, document_id
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    if saved_variant:
        _flash(request, "Saved the document and its compiled JSON to your library.")
    else:
        _flash(
            request,
            "Saved the document to your library. Compile it for a rule set on the Library page.",
        )
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.get("/{campaign_id}/documents/status")
def campaign_document_status(request: Request, campaign_id: int) -> Response:
    """The campaign's source document index states, for the progress panel."""
    user = page_user(request)
    engine = request.app.state.engine
    campaign = get_campaign(engine, user.id, campaign_id, playable=False)
    summaries = documents_service.document_summaries(engine, campaign.id or campaign_id)
    if campaign.owner_id == user.id:
        _start_document_indexing(request, campaign, summaries)
    return JSONResponse(_document_payload(summaries, request.app.state.document_jobs, campaign_id))


@router.post("/{campaign_id}/documents/{document_id}/index")
async def index_campaign_document(request: Request, campaign_id: int, document_id: int) -> Response:
    """Retry automatic indexing for a source document whose index failed."""
    user = page_user(request)
    await verify_csrf(request)
    engine = request.app.state.engine
    registry = request.app.state.document_jobs
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        rows = documents_service.campaign_document_headers(engine, campaign.id or campaign_id)
        row = next((item for item in rows if item.id == document_id), None)
        if row is None:
            raise InvalidInput("there is no such source document")
        snapshot = registry.snapshot(document_id)
        if snapshot is not None and snapshot.get("status") in ("queued", "working"):
            _flash(request, f"{row.name} is already being indexed.")
            return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)
        summary = next(
            (
                item
                for item in documents_service.document_summaries(engine, campaign.id or campaign_id)
                if item.id == document_id
            ),
            None,
        )
        if summary is not None and summary.indexed:
            _flash(request, f"{row.name} is already indexed.")
            return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)
        documents_service.clear_document_index(engine, document_id)
        started = registry.start(
            engine,
            request.app.state.content,
            request.app.state.providers,
            campaign,
            document_id,
            row.name,
        )
        if started is None:
            raise InvalidInput("indexing could not start right now; try again")
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    _flash(
        request,
        f"Indexing {row.name}. This page shows its progress and will refresh when it finishes.",
    )
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/documents/{document_id}/remove")
async def remove_campaign_document(
    request: Request, campaign_id: int, document_id: int
) -> Response:
    """Remove one source document from a campaign the owner controls."""
    user = page_user(request)
    await verify_csrf(request)
    engine = request.app.state.engine
    try:
        campaign = get_owned_campaign(engine, user.id, campaign_id)
        summary = documents_service.remove_document(engine, campaign.id or campaign_id, document_id)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    documents_service.record_removed(engine, campaign.id or campaign_id, summary)
    _flash(
        request,
        f"Removed source document {summary.name}. The GM will stop using it from the next reply.",
    )
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/thinking")
async def change_internal_thinking(request: Request, campaign_id: int) -> Response:
    """Save this viewer's choice of whether to see the GM's internal thinking."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    set_show_internal_thinking(
        request.app.state.engine,
        user.id,
        form_text(form, "show_internal_thinking") == "1",
    )
    _flash(request, "Your view is saved.")
    return RedirectResponse(f"/campaigns/{campaign_id}#view-settings", status_code=303)


@router.post("/{campaign_id}/debug/invincibility")
async def change_debug_invincibility(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    active = form_text(form, "active") == "1"
    try:
        set_debug_invincibility(request.app.state.engine, user.id, campaign_id, name, active)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/stat")
async def change_debug_stat(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    stat = form_text(form, "stat")
    try:
        remaining = int(form_text(form, "remaining"))
    except ValueError:
        return _campaign_page(request, user, campaign_id, 400, "remaining must be a whole number")
    try:
        set_debug_stat(request.app.state.engine, user.id, campaign_id, name, stat, remaining)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/grant")
async def grant_debug_advancement(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    state = campaign_world(engine, user.id, campaign.id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        return _campaign_page(
            request, user, campaign_id, 400, "that rule set is no longer available"
        )
    world = custom_content.world_content_for_campaign(library, campaign, state, rule_set=rule_set)
    raw = form_text(form, "amount").strip()
    try:
        amount = int(raw) if raw else 0
        level_up_service.debug_grant(
            engine,
            campaign.id,
            rule_set,
            world,
            form_text(form, "kind"),
            form_text(form, "name"),
            amount,
            form_text(form, "feature"),
        )
    except ValueError:
        return _campaign_page(request, user, campaign_id, 400, "experience must be a number")
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/credits")
async def change_debug_credits(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        balance = int(form_text(form, "balance"))
        set_debug_credits(
            request.app.state.engine,
            user.id,
            campaign_id,
            balance,
            force=form_text(form, "force") == "1",
        )
    except ValueError:
        return _campaign_page(request, user, campaign_id, 400, "balance must be a whole number")
    except (InvalidInput, NotFound) as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/currency")
async def change_debug_currency(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    library = request.app.state.content
    campaign = get_campaign(request.app.state.engine, user.id, campaign_id)
    state = campaign_world(request.app.state.engine, user.id, campaign_id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None or rule_set.marketplace is None:
        return _campaign_page(request, user, campaign_id, 400, "this rule set has no currency")
    try:
        amount = int(form_text(form, "amount"))
    except ValueError:
        return _campaign_page(request, user, campaign_id, 400, "amount must be a whole number")
    try:
        set_debug_currency(
            request.app.state.engine,
            user.id,
            campaign_id,
            name,
            rule_set.marketplace.currency,
            amount,
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


def _injection_rolls_for_gm(
    engine: Engine, campaign_id: int, tool: ToolCall, arguments: dict[str, object]
) -> bool:
    """Whether a player-input tool can run without the player's answer because the GM plays
    the character it names; the engine rolls the dice instead. A hireling whose turns the
    campaign gives to the GM counts before its turn opens, so the injection can be set up for
    the turn the GM is about to play."""
    assert tool.player_input is not None
    param = tool.player_input.character_param
    named = str(arguments.get(param, "") or "") if param else ""
    if not named:
        return False
    with session_scope(engine) as db:
        return encounter_gm_plays(
            load_state(db, campaign_id), named, gm_plays_hirelings(db, campaign_id)
        )


@router.post("/{campaign_id}/debug/injection")
async def change_debug_injection(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    mode = form_text(form, "mode")
    try:
        if mode == "tool":
            campaign = get_campaign(request.app.state.engine, user.id, campaign_id)
            state = campaign_world(request.app.state.engine, user.id, campaign_id).state
            rule_set = custom_content.rule_set_for_campaign(
                request.app.state.content, campaign, state
            )
            if rule_set is None:
                raise InvalidInput("that campaign's rule set is no longer available")
            name = form_text(form, "tool")
            tool = next(
                (candidate for candidate in rule_set.tool_calls.values() if candidate.name == name),
                None,
            )
            if tool is None:
                raise InvalidInput(f"there is no tool named {name!r}")
            if (
                tool.lookup
                or tool.journal_step
                or tool.review_step
                or tool.name in ("ooc", "speak")
            ):
                raise InvalidInput("choose a state-changing tool")
            try:
                arguments = json.loads(form_text(form, "arguments") or "{}")
            except ValueError:
                raise InvalidInput("arguments must be valid JSON")
            problem = check_arguments(tool.parameters, arguments)
            if problem:
                raise InvalidInput(problem)
            if tool.player_input is not None and not _injection_rolls_for_gm(
                request.app.state.engine, campaign_id, tool, arguments
            ):
                raise InvalidInput("choose a tool the GM can use without the player's answer")
            set_debug_injection(
                request.app.state.engine,
                user.id,
                campaign_id,
                "tool",
                tool=tool.name,
                arguments=json.dumps(arguments, sort_keys=True, ensure_ascii=False),
            )
        elif mode == "narration":
            set_debug_injection(
                request.app.state.engine,
                user.id,
                campaign_id,
                "narration",
                text=form_text(form, "text"),
            )
        else:
            raise InvalidInput("mode must be tool or narration")
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/debug/injection/clear")
async def remove_debug_injection(request: Request, campaign_id: int) -> Response:
    settings = request.app.state.settings
    if not settings.debug_panel:
        raise NotFound("not found")
    user = page_user(request)
    await verify_csrf(request)
    try:
        clear_debug_injection(request.app.state.engine, user.id, campaign_id)
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.get("/{campaign_id}/messages/{event_id}/context")
def turn_context_fragment(request: Request, campaign_id: int, event_id: int) -> Response:
    user = page_user(request)
    if not user.show_internal_thinking:
        raise NotFound("message not found")
    parts = get_turn_context(request.app.state.engine, user.id, campaign_id, event_id)
    return render(request, "turn_context.html", parts=parts)


@router.get("/{campaign_id}/messages/{event_id}/transcript")
def turn_transcript_fragment(request: Request, campaign_id: int, event_id: int) -> Response:
    user = page_user(request)
    if not user.show_internal_thinking:
        raise NotFound("message not found")
    entries = get_turn_transcript(request.app.state.engine, user.id, campaign_id, event_id)
    return render(request, "turn_transcript.html", entries=entries)


@router.post("/{campaign_id}/messages/{event_id}/rollback")
async def rollback(request: Request, campaign_id: int, event_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    try:
        rollback_to(request.app.state.engine, user.id, campaign_id, event_id)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/messages/{event_id}/edit")
async def edit_message(request: Request, campaign_id: int, event_id: int) -> Response:
    """Replace the text of the most recent GM reply, leaving its turn and tool calls intact."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        edit_last_reply(
            request.app.state.engine,
            user.id,
            campaign_id,
            event_id,
            form_text(form, "content"),
        )
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/messages")
async def post_message(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    text = form_text(form, "content")
    events = stream_message(
        request.app.state.engine,
        request.app.state.providers,
        request.app.state.catalog.model_ids(),
        request.app.state.content,
        _campaign_context_tokens(request, user.id, campaign_id),
        user.id,
        campaign_id,
        text,
    )
    try:
        job = _start_turn_job(request, campaign_id, events)
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc), text)
    # The turn owns itself from here. Waiting on it is shielded, so a page that goes away
    # leaves the reply running and the next load reads it from the log.
    await job.wait()
    error = job.error
    if isinstance(error, InvalidInput):
        return _campaign_page(request, user, campaign_id, 400, str(error), text)
    if isinstance(error, Conflict):
        return _campaign_page(request, user, campaign_id, 409, str(error), text)
    if isinstance(error, LLMError):
        return _campaign_page(request, user, campaign_id, 502, str(error), text)
    if isinstance(error, NotFound):
        raise error
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/messages/stream")
async def post_message_stream(request: Request, campaign_id: int) -> Response:
    """Newline-delimited JSON events for one turn. Errors are reported as an event, because the
    response has already started by the time they happen."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    text = form_text(form, "content")
    events = stream_message(
        request.app.state.engine,
        request.app.state.providers,
        request.app.state.catalog.model_ids(),
        request.app.state.content,
        _campaign_context_tokens(request, user.id, campaign_id),
        user.id,
        campaign_id,
        text,
    )
    try:
        job = _start_turn_job(request, campaign_id, events)
    except Conflict as exc:
        return _refused_stream(str(exc))
    return StreamingResponse(
        job.follow(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/{campaign_id}/pending/discard")
async def discard_pending(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    try:
        discard_pending_turn(request.app.state.engine, user.id, campaign_id)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/pending/stream")
async def post_pending_stream(request: Request, campaign_id: int) -> Response:
    """Answer the GM's prompt: `kind` is "roll", "text", or "continue", and `content` is the
    player's free-form reply for "text". Streams events the same way as a new message."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    action = form_text(form, "kind")
    text = form_text(form, "content")
    use_optional = form_text(form, "use_optional") == "1"
    events = resume_turn(
        request.app.state.engine,
        request.app.state.providers,
        request.app.state.catalog.model_ids(),
        request.app.state.content,
        _campaign_context_tokens(request, user.id, campaign_id),
        user.id,
        campaign_id,
        action,
        text,
        use_optional,
    )
    try:
        job = _start_turn_job(request, campaign_id, events)
    except Conflict as exc:
        return _refused_stream(str(exc))
    return StreamingResponse(
        job.follow(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/{campaign_id}/encounter/turn/stream")
async def post_encounter_turn_stream(request: Request, campaign_id: int) -> Response:
    """Start an NPC's encounter turn. The GM plays it out, streamed the same way as a reply."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    events = start_encounter_turn(
        request.app.state.engine,
        request.app.state.providers,
        request.app.state.catalog.model_ids(),
        request.app.state.content,
        _campaign_context_tokens(request, user.id, campaign_id),
        user.id,
        campaign_id,
        name,
    )
    try:
        job = _start_turn_job(request, campaign_id, events)
    except Conflict as exc:
        return _refused_stream(str(exc))
    return StreamingResponse(
        job.follow(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/{campaign_id}/character/prepare")
async def prepare_character_spells(request: Request, campaign_id: int) -> Response:
    """Save the leveled spells a caster has prepared for the day, when the rule set has a
    prepare_spells tool (such as D&D's)."""
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    character_name = form_text(form, "character")
    spells = [value for value in form.getlist("spell") if isinstance(value, str)]
    engine = request.app.state.engine
    library = request.app.state.content
    try:
        campaign = get_campaign(engine, user.id, campaign_id)
        state = campaign_world(engine, user.id, campaign.id).state
        rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
        if rule_set is None:
            raise InvalidInput("that campaign's rule set is no longer available")
        tool = rule_set.tool_calls.get("prepare_spells")
        if tool is None or tool.function is None:
            raise InvalidInput("this rule set does not track prepared spells")
        target = state.characters.get(name_key(character_name))
        if target is None or not character_field_service.controls_character(
            state, user.id, target
        ):
            raise InvalidInput("only a character you play can prepare its spells")
        content = custom_content.world_content_for_campaign(
            library, campaign, state, rule_set=rule_set
        )
        ctx = level_up_service.tool_context(
            engine, campaign.id or campaign_id, rule_set, content
        )
        tool.function(character=target.name, spells=spells, ctx=ctx)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    _flash(request, "Prepared spells saved.")
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


@router.post("/{campaign_id}/encounter/turn/end")
async def post_encounter_turn_end(request: Request, campaign_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    if not name:
        state = campaign_world(request.app.state.engine, user.id, campaign_id).state
        if state.encounter is not None and state.encounter.acting:
            name = state.encounter.acting
    try:
        end_encounter_turn(request.app.state.engine, user.id, campaign_id, name)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    except Conflict as exc:
        return _campaign_page(request, user, campaign_id, 409, str(exc))
    return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)


def _start_turn_job(
    request: Request, campaign_id: int, events: AsyncIterator[TurnEvent]
) -> TurnJob:
    """Hand the turn to a task of its own, so closing the page no longer cancels it."""
    registry: TurnJobRegistry = request.app.state.turn_jobs
    return registry.start(campaign_id, events, _turn_lines)


async def _one_line(event: TurnError) -> AsyncIterator[str]:
    yield _line(event) + "\n"


def _refused_stream(message: str) -> StreamingResponse:
    """A 409 the page reads like any other turn stream: one NDJSON error line, HTTP 200."""
    return StreamingResponse(
        _one_line(TurnError(409, message)),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache"},
    )


async def _turn_lines(
    events: AsyncIterator[TurnEvent],
    campaign_id: int,
    errors: list[Exception] | None = None,
) -> AsyncIterator[str]:
    try:
        async for event in events:
            match event:
                case Status(text):
                    set_turn_activity(campaign_id, text)
                case Delta(text):
                    append_turn_reply(campaign_id, text)
                case Retract() | NextMessage() | Saved():
                    clear_turn_reply(campaign_id)
            yield _line(event) + "\n"
    except InvalidInput as exc:
        if errors is not None:
            errors.append(exc)
        yield _line(TurnError(400, str(exc))) + "\n"
    except NotFound as exc:
        if errors is not None:
            errors.append(exc)
        yield _line(TurnError(404, str(exc))) + "\n"
    except Conflict as exc:
        if errors is not None:
            errors.append(exc)
        yield _line(TurnError(409, str(exc))) + "\n"
    except LLMError as exc:
        if errors is not None:
            errors.append(exc)
        yield _line(TurnError(502, str(exc))) + "\n"


@dataclass(frozen=True)
class TurnError:
    status: int
    message: str


def _line(event: TurnEvent | TurnError) -> str:
    match event:
        case Status(text):
            payload: dict[str, object] = {"type": "status", "text": text}
        case Delta(text):
            payload = {"type": "delta", "text": text}
        case Logged(text, hidden):
            payload = {"type": "log", "text": text, "hidden": hidden}
        case Prompt(text, dice, details):
            payload = {"type": "prompt", "text": text, "dice": dice, "details": details}
        case Saved(event_id):
            payload = {"type": "saved", "event_id": event_id}
        case NextMessage():
            payload = {"type": "next_message"}
        case Retract():
            payload = {"type": "retract"}
        case TurnError(status, message):
            payload = {"type": "error", "status": status, "message": message}
    return json.dumps(payload)


def _flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def _upgrade_adapter(major: int) -> ModuleType | None:
    """The adapter that upgrades a campaign of `major`, imported only when one is offered."""
    from cygnusloom import campaign_migrations

    return campaign_migrations if campaign_migrations.supports(major) else None


def _new_form(
    request: Request,
    user: User,
    status_code: int = 200,
    error: str = "",
    label: str = "",
    world_template: str = "",
    rule_set: str = "",
    model: str = "",
    open_source: bool = False,
    selected_library: Sequence[int] = (),
    save_to_library_selected: bool = False,
) -> Response:
    engine = request.app.state.engine
    base_library = request.app.state.content
    library_error = ""
    try:
        library = user_library.library_for_user(engine, base_library, user.id)
    except InvalidInput as exc:
        library = base_library
        library_error = str(exc)
    # The rule set comes first and decides which worlds are offered, so start from a rule set
    # and a world that fits it. A world with no rule set fits every rule set.
    configured = library.core.default_campaign
    if rule_set not in library.rule_sets:
        rule_set = (
            configured.rule_set
            if configured is not None and configured.rule_set in library.rule_sets
            else next(iter(library.rule_sets), "")
        )
    chosen_rule_set = library.rule_sets.get(rule_set)
    own_default = chosen_rule_set.default_campaign if chosen_rule_set is not None else None
    worlds = [
        world
        for world in library.world_templates.values()
        if library.rule_set_fits(world.rule_set, rule_set)
    ]
    recommended_ids = library.recommended_world_ids(rule_set)
    campaign_modules = tuple(
        module for module in library.modules.values() if module.kind == "campaign"
    )
    valid_ids = {world.id for world in worlds} | {module.id for module in campaign_modules}
    if world_template not in valid_ids:
        # Prefer the rule set's own configured world, then core's, then a world recommended
        # for this rule set, when the form first opens.
        preferred = []
        for default in (own_default, configured):
            if default is not None and default.rule_set == rule_set:
                preferred = [world for world in worlds if world.id == default.world_template]
                if preferred:
                    break
        if not preferred:
            preferred = [world for world in worlds if world.id in recommended_ids]
        choices = preferred or worlds or campaign_modules
        world_template = choices[0].id if choices else ""
    chosen_module = library.modules.get(world_template)
    chosen_world = library.world_templates.get(world_template)
    default_labels = default_campaign_labels(request.app.state.engine, library, user.id)
    # The world picker shows the worlds recommended for the chosen rule set first, then the rest.
    # Its script regroups the options when the rule set changes, so every world is rendered.
    world_templates = list(library.world_templates.values())
    # The model is an advanced choice: leaving it blank uses the server's default. A model that
    # is no longer offered is forgotten, so the form always submits one the catalog knows.
    models = request.app.state.catalog.specs()
    default_model = request.app.state.catalog.default_model_id()
    if model not in {spec.model_id for spec in models}:
        model = ""
    return render(
        request,
        "new_campaign.html",
        status_code=status_code,
        campaign_label=(
            label
            or default_labels.get(world_template, "")
            or (chosen_module.name if chosen_module is not None else "")
        ),
        world_labels=default_labels,
        campaign_modules=campaign_modules,
        recommended_worlds=[world for world in world_templates if world.id in recommended_ids],
        other_worlds=[world for world in world_templates if world.id not in recommended_ids],
        world_recommendations={
            world.id: library.recommending_rule_sets(world.id) for world in world_templates
        },
        rule_sets=library.rule_sets.values(),
        models=models,
        default_model=default_model,
        selected_model=model,
        selected_world=world_template,
        selected_rule_set=rule_set,
        selected_rule_set_name=(chosen_rule_set.name if chosen_rule_set else ""),
        selected_rule_set_third_party=bool(chosen_rule_set and chosen_rule_set.third_party),
        selected_world_third_party=bool(
            (chosen_module.third_party if chosen_module is not None else False)
            or (chosen_world.third_party if chosen_world is not None else False)
        ),
        error=error or library_error,
        open_source=open_source,
        library_choices=_library_choice_views(request, user.id, rule_set),
        selected_library=sorted(selected_library),
        save_to_library_selected=save_to_library_selected,
    )


def _advancement_page(
    request: Request,
    user: User,
    campaign_id: int,
    status_code: int = 200,
    error: str = "",
    character: str = "",
) -> Response:
    engine = request.app.state.engine
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id)
    state = campaign_world(engine, user.id, campaign.id).state
    rule_set = custom_content.rule_set_for_campaign(library, campaign, state)
    if rule_set is None:
        return _campaign_page(
            request, user, campaign_id, 400, "that rule set is no longer available"
        )
    world = custom_content.world_content_for_campaign(library, campaign, state, rule_set=rule_set)
    try:
        pages = level_up_service.pages_for_player(engine, campaign.id, rule_set, world, user.id)
    except InvalidInput as exc:
        return _campaign_page(request, user, campaign_id, 400, str(exc))
    if not pages:
        return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
    view = pages[0]
    if character:
        chosen = next(
            (page for page in pages if name_key(page.character) == name_key(character)),
            None,
        )
        if chosen is None:
            return _campaign_page(
                request, user, campaign_id, 400, "that character has no advancement waiting"
            )
        view = chosen
    class_choice = request.query_params.get("class", "").strip()
    if class_choice and view.kind in (level_up_service.LEVEL, level_up_service.PICKS):
        try:
            chosen_view = level_up_service.page_view(
                engine, campaign.id, rule_set, world, view.character, class_choice
            )
        except InvalidInput as exc:
            return _advancement_page(
                request,
                user,
                campaign_id,
                400,
                str(exc),
                character=view.character,
            )
        if chosen_view is not None:
            view = chosen_view
    return render(
        request,
        "advancement.html",
        status_code=status_code,
        error=error,
        campaign=campaign,
        rule_set=rule_set,
        world=custom_content.setting_template_for_campaign(library, campaign),
        view=view,
        pending=tuple(pages),
    )


def _start_document_indexing(
    request: Request,
    campaign: Any,
    summaries: Sequence[documents_service.DocumentSummary],
) -> None:
    """Queue automatic indexing for any document that has neither an index nor an error."""
    request.app.state.document_jobs.ensure_many(
        request.app.state.engine,
        request.app.state.content,
        request.app.state.providers,
        campaign,
        [
            (summary.id, summary.name, summary.indexed, summary.error)
            for summary in summaries
            if summary.id
        ],
    )


def _document_views(
    summaries: Sequence[documents_service.DocumentSummary],
    registry: Any,
) -> list[dict[str, Any]]:
    """The settings and progress views of the campaign's source documents."""
    views: list[dict[str, Any]] = []
    for summary in summaries:
        snapshot = registry.snapshot(summary.id) if summary.id else None
        job_status = str(snapshot.get("status") or "") if snapshot else ""
        contents = list(summary.contents)
        summary_text = summary.summary
        error = ""
        status = "pending"
        stage = "Waiting to start"
        progress: float | None = None
        detail = ""
        added = 0
        skipped = summary.skipped
        repaired_options = summary.repaired
        failed_options = summary.failed
        topics = summary.topics
        options = summary.options
        if job_status in ("queued", "working"):
            status = job_status
            stage = str(snapshot.get("stage") or "Waiting to start")
            raw_progress = snapshot.get("progress")
            progress = (
                float(raw_progress)
                if isinstance(raw_progress, (int, float)) and not isinstance(raw_progress, bool)
                else None
            )
            detail = str(snapshot.get("detail") or "")
            added = int(snapshot.get("added") or 0)
            skipped = int(snapshot.get("skipped") or 0)
            repaired_options = int(snapshot.get("repaired") or 0)
            failed_options = int(snapshot.get("failed") or 0)
            topics = int(snapshot.get("topics") or topics)
            options = int(snapshot.get("options") or options)
        elif job_status == "done" or summary.indexed:
            status = "ready"
            stage = "Indexed"
            progress = 1.0
            if job_status == "done" and snapshot is not None:
                added = int(snapshot.get("added") or 0)
                skipped = int(snapshot.get("skipped") or 0)
                repaired_options = int(snapshot.get("repaired") or 0)
                failed_options = int(snapshot.get("failed") or 0)
                topics = int(snapshot.get("topics") or topics)
                options = int(snapshot.get("options") or options)
        elif job_status == "failed" or summary.error:
            status = "failed"
            stage = "Could not index"
            error = str(
                (snapshot.get("error") if snapshot else "") or summary.error or "indexing failed"
            )
        views.append(
            {
                "id": summary.id,
                "name": summary.name,
                "kind": summary.kind,
                "characters": summary.characters,
                "credits": summary.credits,
                "summary": summary_text,
                "contents": contents,
                "indexed": status == "ready",
                "topics": topics,
                "options": options,
                "added": added,
                "skipped": skipped,
                "repaired_options": repaired_options,
                "failed_options": failed_options,
                "status": status,
                "stage": stage,
                "progress": progress,
                "detail": detail,
                "error": error,
                "active": status in ("queued", "working"),
            }
        )
    return views


def _document_payload(
    summaries: Sequence[documents_service.DocumentSummary],
    registry: Any,
    campaign_id: int,
) -> dict[str, Any]:
    views = _document_views(summaries, registry)
    return {
        "campaign_id": campaign_id,
        "documents": views,
        "active": any(view["active"] for view in views),
    }


def _library_choice_views(
    request: Request, user_id: int, rule_set_id: str
) -> list[dict[str, Any]]:
    """The account's addable library assets, annotated for one campaign rule set."""
    engine = request.app.state.engine
    base = request.app.state.content
    try:
        view = user_library.library_for_user(engine, base, user_id)
    except InvalidInput:
        view = base
    names = {ident: rules.name for ident, rules in view.rule_sets.items()}
    choices: list[dict[str, Any]] = []
    for item in user_library.list_items(engine, user_id):
        if item.kind == user_library.ITEM_DEFINITIONS:
            validated = item.rule_set_id
            compatible = not validated or validated == rule_set_id
            rule_sets = [validated] if validated else []
            count = len(item.definitions)
            note = (
                f"Validated for {names.get(validated, validated)}"
                if validated
                else f"{count} definition{'' if count == 1 else 's'}"
            )
            choices.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "kind": item.kind,
                    "kind_label": "JSON definition pack",
                    "rule_sets": " ".join(rule_sets),
                    "compatible": compatible,
                    "needs_compile": False,
                    "available": True,
                    "note": note,
                }
            )
            continue
        if item.kind != user_library.ITEM_DOCUMENT:
            continue
        ready = item.ready_variants
        rule_sets = [variant.rule_set_id for variant in ready]
        target = item.variant_for(rule_set_id)
        target_name = names.get(rule_set_id, rule_set_id)
        if target is not None and target.ready:
            compatible = True
            needs_compile = False
            available = True
            note = f"Compiled for {target.rule_set_name or target_name} · free to add"
        elif target is not None and target.active:
            compatible = False
            needs_compile = True
            available = False
            note = f"Still compiling for {target_name}"
        elif not ready:
            compatible = True
            needs_compile = True
            available = True
            note = "Document only · adding compiles it for this campaign at the normal price"
        else:
            compatible = False
            needs_compile = True
            available = True
            note = "Compiled for another rule set · adding recompiles it for this campaign"
        choices.append(
            {
                "id": item.id,
                "name": item.name,
                "kind": item.kind,
                "kind_label": "Source document",
                "rule_sets": " ".join(rule_sets),
                "compatible": compatible,
                "needs_compile": needs_compile,
                "available": available,
                "note": note,
            }
        )
    return choices


def _selected_library_ids(form: Any) -> list[int]:
    ids: list[int] = []
    for value in form.getlist("library_items"):
        if not isinstance(value, str):
            continue
        for part in value.split(","):
            text = part.strip()
            if text.isdigit() and int(text) not in ids:
                ids.append(int(text))
    return ids


def _campaign_page(
    request: Request,
    user: User,
    campaign_id: int,
    status_code: int = 200,
    error: str = "",
    draft: str = "",
    setting: str = "",
    table_genres: Sequence[str] | None = None,
    table_tones: Sequence[str] | None = None,
    use_inventory_space: bool | None = None,
    use_survival_needs: bool | None = None,
    allow_respec: bool | None = None,
    start_level: int | None = None,
    follow_owner_level: bool | None = None,
    respec: str = "",
    party: str = "",
    fragment: bool = False,
    location_fragment: bool = False,
    options_draft: Mapping[str, Any] | None = None,
) -> Response:
    engine = request.app.state.engine
    settings = request.app.state.settings
    library = request.app.state.content
    campaign = get_campaign(engine, user.id, campaign_id, playable=False)
    if not is_playable(campaign):
        return render(
            request,
            "campaign_blocked.html",
            status_code=status_code,
            campaign=campaign,
            is_owner=campaign.owner_id == user.id,
            current_major=CAMPAIGN_MAJOR_VERSION,
            can_upgrade=_upgrade_adapter(campaign.major_version) is not None,
        )
    world = campaign_world(engine, user.id, campaign.id)
    rule_set = custom_content.rule_set_for_campaign(library, campaign, world.state)
    debug_tools = (
        sorted(
            tool.name
            for tool in rule_set.tool_calls.values()
            if not tool.lookup
            and not tool.journal_step
            and not tool.review_step
            and tool.player_input is None
            and tool.name not in ("ooc", "speak")
        )
        if rule_set is not None
        else []
    )
    debug_features = (
        sorted((feature.id, feature.name) for feature in rule_set.character.features.values())
        if rule_set is not None and settings.debug_panel
        else []
    )
    inventory_rules = rule_set.inventory if rule_set is not None else None
    magic = rule_set.magic if rule_set is not None else None
    spec = rule_set.character if rule_set else NO_CHARACTER
    options = rule_set.campaign if rule_set else NO_CAMPAIGN
    quick_actions = (
        QuickActionContext(
            rules=rule_set.quick_actions,
            unarmed=rule_set.combat is not None and rule_set.combat.mode != "none",
            prepared_magic=rule_set.capabilities.magic == "prepared",
            item_kind_icons=magic.item_kind_icons if magic is not None else {},
        )
        if rule_set is not None
        else None
    )
    # Read the newest event before folding the state. If another player writes in between,
    # the state includes that event and the live stream sees a newer one, so the page catches
    # up instead of believing it is current.
    with session_scope(engine) as db:
        newest = last_event_id(db, campaign.id)
    world_template = custom_content.setting_template_for_campaign(library, campaign)
    compendium = compendium_view(
        library,
        campaign.rule_set,
        campaign.world_template,
        world.state,
        table_genres=(
            effective_table_genres(campaign.table_genres, rule_set)
            if rule_set is not None
            else None
        ),
        rule_set=rule_set,
        world=world_template,
    )
    viewer_pc = world.state.player_character(user.id)
    world_map = map_view(
        world.state,
        rule_set.world_terrain if rule_set else None,
        pc=viewer_pc,
        roads=rule_set.roads if rule_set else None,
        threats=rule_set.threats if rule_set else None,
    )
    options_pending, character_pending = _creation_pending(world.state, rule_set, user.id)
    # The starting level follows the campaign owner's character while the campaign says so, and
    # otherwise stands at the level the owner chose. An error re-render keeps what was sent.
    follow_owner_level = (
        campaign.follow_owner_level if follow_owner_level is None else follow_owner_level
    )
    if start_level is None:
        owner_level = (
            level_up_service.owner_pc_level(world.state, rule_set)
            if follow_owner_level and rule_set is not None
            else None
        )
        start_level = owner_level if owner_level is not None else campaign.start_level
    is_owner = campaign.owner_id == user.id
    source_documents = documents_service.document_summaries(engine, campaign.id)
    if is_owner:
        _start_document_indexing(request, campaign, source_documents)
    document_views = _document_views(source_documents, request.app.state.document_jobs)
    members = list_members(engine, campaign.id, world.state)
    invites = list_invites(engine, campaign.id) if is_owner else []
    removed_members = list_removed_members(engine, campaign.id, world.state) if is_owner else []
    # A respec reopens the creation form for a character already in play. The player chooses the
    # mechanical build again; the character keeps everything the form does not show.
    respec_target: Character | None = None
    if respec:
        try:
            respec_target = _respec_target(world.state, user.id, campaign, respec)
        except InvalidInput as exc:
            # A refusal is a page notice rather than an error page, so a stale link is not a
            # dead end.
            _flash(request, str(exc), "error")
            return RedirectResponse(f"/campaigns/{campaign_id}", status_code=303)
        if fragment:
            return PlainTextResponse("The respec form has no live refresh.", status_code=409)
        character_pending = True
    # The campaign is still being set up while its first opening has not been recorded. During
    # that time the player character's page shows the whole starting party as tabs, so the
    # player can add and remove hirelings before the first turn.
    party_setup = (
        not world.state.opened
        and viewer_pc is not None
        and not viewer_pc.out_of_play
        and respec_target is None
        and rule_set is not None
    )
    adding_hireling = bool(party_setup and party == "add" and not character_pending)
    if options_pending or character_pending or party_setup:
        if fragment:
            # The creation page has no live refresh; a reload shows the form again.
            return PlainTextResponse("This campaign is still being set up.", status_code=409)
        promotable = [
            c
            for c in world.state.characters.values()
            if c.hireling and not c.dead and c.dying_hours is None and c.dying_rounds is None
        ]
        character = None
        if (character_pending or adding_hireling) and rule_set is not None:
            rolled_stats = {s.id for s in spec.stats.values() if s.derived is None}
            if respec_target is not None:
                rolled = request.session.get(_respec_roll_key(campaign.id, respec_target.name))
                if not isinstance(rolled, dict) or set(rolled) != rolled_stats:
                    rolled = _roll_respec_stats(request, user, campaign.id, respec_target.name)
            else:
                rolled = request.session.get(_roll_key(campaign.id))
                if not isinstance(rolled, dict) or set(rolled) != rolled_stats:
                    rolled = _roll_stats(request, user, campaign.id)
            creation_picks = None
            if rule_set is not None and level_up_service.has_creation_picks(rule_set):
                pick_world = custom_content.world_content_for_campaign(
                    library, campaign, world.state, rule_set=rule_set
                )
                ctx = level_up_service.tool_context(engine, campaign.id, rule_set, pick_world)
                creation_picks = level_up_service.creation_pick_views(rule_set, ctx)
            character = creation_view(
                spec,
                rolled,
                respec=respec_target is not None,
                creation_picks=creation_picks,
            )
        party_members = _party_members(
            world.state, spec, user.id, rule_set.hp_stat if rule_set is not None else None
        )
        # The opening brings the campaign's starting companions in as hirelings the GM rolls
        # and writes into the story, so the party page says how many are still to come.
        starting_companions = 0
        campaign_options = campaign_spec(library, campaign, rule_set)
        party_option = campaign_options.starting_party()
        if party_option is not None:
            wanted = starting_party_size(campaign_options, world.state.options)
            starting_companions = max(0, wanted - (len(party_members) - 1))
        active_party = None
        for member in party_members:
            if not adding_hireling and name_key(member["name"]) == name_key(party):
                active_party = member
        if active_party is None and not adding_hireling:
            active_party = party_members[0] if party_members else None
        for member in party_members:
            member["active"] = member is active_party
        return render(
            request,
            "creation.html",
            status_code=status_code,
            campaign=campaign,
            world=custom_content.setting_template_for_campaign(library, campaign),
            scene=scene_view(
                world.state,
                spec,
                inventory_rules,
                rule_set.relations if rule_set else None,
                conditions=rule_set.conditions if rule_set is not None else None,
                counters=rule_set.counters if rule_set is not None else None,
                pc=viewer_pc,
                item_links=compendium.item_links,
                ability_links=compendium.ability_links,
                creature_links=compendium.creature_links,
                place_links=compendium.place_links,
                sheet_links=compendium.sheet_links,
                track_inventory=campaign.use_inventory_space,
                wage_currency=(
                    rule_set.clock.wage_currency if rule_set is not None and rule_set.clock else ""
                ),
                hp_stat=rule_set.hp_stat if rule_set is not None else None,
                hooks=rule_set.hooks if rule_set is not None else None,
                level_up=(
                    next(iter(rule_set.level_ups.values()), None) if rule_set is not None else None
                ),
                vehicle_slots=rule_set.vehicle_slots if rule_set is not None else None,
                improvement_definitions=(rule_set.improvements if rule_set is not None else None),
                vehicle_definitions=rule_set.vehicles if rule_set is not None else None,
                vehicle_fault_definitions=(
                    rule_set.vehicle_faults if rule_set is not None else None
                ),
            ),
            world_map=world_map,
            rule_set=rule_set,
            compendium=compendium,
            story=story_view(world.state),
            show_options=(
                options_pending and bool(options.offered_fields()) and respec_target is None
            ),
            show_setting=not world.state.pcs() and respec_target is None,
            campaign_setting=setting or campaign.setting,
            track_inventory=(
                campaign.use_inventory_space if use_inventory_space is None else use_inventory_space
            ),
            track_survival_needs=(
                campaign.use_survival_needs if use_survival_needs is None else use_survival_needs
            ),
            allow_respec=(campaign.allow_respec if allow_respec is None else allow_respec),
            table_genres=library.available_table_genres,
            selected_table_genres=(
                tuple(table_genres)
                if table_genres
                else (rule_set.table_genres if rule_set is not None else ())
            ),
            table_tones=rule_set.table_tones if rule_set is not None else (),
            selected_table_tones=(
                tuple(table_tones)
                if table_tones
                else (rule_set.table_tones if rule_set is not None else ())
            ),
            category_help=CREATIVE_CATEGORY_HELP,
            tone_help=TONE_HELP,
            options=(
                campaign_view(options, options_draft) if options_pending else None
            ),
            show_character=character_pending or adding_hireling,
            character=character,
            hireling=adding_hireling,
            party_setup=party_setup,
            party_members=party_members,
            starting_companions=starting_companions,
            active_party=active_party,
            can_start=party_setup and not character_pending and not adding_hireling,
            respec=respec_target,
            start_levels=(
                level_up_service.start_level_options(rule_set) if rule_set is not None else ()
            ),
            start_level=start_level,
            follow_owner_level=follow_owner_level,
            fallen=viewer_pc,
            promotable=promotable,
            is_owner=is_owner,
            viewer_id=user.id,
            members=members,
            invites=invites,
            removed_members=removed_members,
            unclaimed=[c.name for c in world.state.pcs() if c.unclaimed],
            source_documents=source_documents,
            document_views=document_views,
            error=error,
        )
    messages = list_messages(engine, campaign.id)
    transcript = campaign_transcript(engine, user.id, campaign.id)
    world_content = (
        custom_content.world_content_for_campaign(library, campaign, world.state, rule_set=rule_set)
        if rule_set is not None
        else library.world_content_for(world_template, campaign.rule_set)
    )
    pending = pending_turn(engine, user.id, campaign.id)
    advancement_due = (
        level_up_service.advancement_due_for_player(world.state, rule_set, user.id)
        if rule_set is not None
        else False
    )
    advancement_available = False
    if rule_set is not None:
        try:
            advancement_available = bool(
                level_up_service.pages_for_player(
                    engine, campaign.id, rule_set, world_content, user.id
                )
            )
        except InvalidInput:
            advancement_available = False
    documents_text = documents_service.state_text(source_documents)
    context = context_usage(
        campaign,
        world.state,
        messages,
        rule_set,
        options,
        request.app.state.catalog.context_tokens(campaign.model),
        world_content.rules,
        unattached_world_rules=world_content.unattached_rules,
        world=world_template,
        tool_schema_mode=settings.tool_schema_mode,
        rule_info_mode=settings.rule_info_mode,
        documents_text=documents_text,
        has_source=bool(source_documents),
    )
    credit_price = credit_service.model_price(engine, campaign.model)
    credit_balance = credit_service.balance(engine, campaign.owner_id)
    credits_exempt = credit_price <= 0 or credit_service.is_exempt(engine, settings, campaign)
    document_pricing_label = documents_service.document_pricing(engine, campaign.model).describe(
        credit_price
    )
    custom_options = [
        {
            "type": str(data.get("type", "")),
            "id": str(data.get("id", "")),
            "name": str(data.get("name") or data.get("label") or data.get("id", "")),
        }
        for _key, data in sorted(world.state.custom_content.items())
        if isinstance(data, Mapping)
        and data.get("type") in {"template", "feature", "item", "species", "table"}
    ]
    credits_ok = credits_exempt or credit_balance >= credit_price
    credit_message = (
        "" if credits_ok else credit_service.shortfall_message(engine, campaign, credit_price)
    )
    encounter = encounter_view(
        world.state,
        rule_set.grid if rule_set else None,
        rule_set.combat if rule_set else None,
        rule_set.terrain if rule_set else None,
        rule_set.encounter_objects if rule_set else None,
    )
    local_map = _local_map(world.state, rule_set, viewer_pc)
    scene = scene_view(
        world.state,
        spec,
        inventory_rules,
        rule_set.relations if rule_set else None,
        conditions=rule_set.conditions if rule_set is not None else None,
        counters=rule_set.counters if rule_set is not None else None,
        pc=viewer_pc,
        item_links=compendium.item_links,
        ability_links=compendium.ability_links,
        creature_links=compendium.creature_links,
        place_links=compendium.place_links,
        sheet_links=compendium.sheet_links,
        track_inventory=campaign.use_inventory_space,
        wage_currency=(
            rule_set.clock.wage_currency if rule_set is not None and rule_set.clock else ""
        ),
        hp_stat=rule_set.hp_stat if rule_set is not None else None,
        hooks=rule_set.hooks if rule_set is not None else None,
        level_up=(next(iter(rule_set.level_ups.values()), None) if rule_set is not None else None),
        quick_actions=quick_actions,
        rule_data=rule_set.rule_data if rule_set is not None else None,
        vehicle_slots=rule_set.vehicle_slots if rule_set is not None else None,
        improvement_definitions=rule_set.improvements if rule_set is not None else None,
        vehicle_definitions=rule_set.vehicles if rule_set is not None else None,
        vehicle_fault_definitions=(rule_set.vehicle_faults if rule_set is not None else None),
    )
    scene_bar = scene_bar_view(
        world.state,
        spec,
        scene,
        campaign.name,
        encounter,
        hp_stat=rule_set.hp_stat if rule_set is not None else None,
        counters=rule_set.counters if rule_set is not None else None,
    )
    debug_xp, debug_advancement = (
        level_up_service.debug_grant_options(world.state, rule_set, viewer_pc)
        if settings.debug_panel and rule_set is not None
        else (None, None)
    )
    player_name = viewer_pc.name if viewer_pc is not None else ""
    acting_name = speaker_name(world.state, user.id) or player_name
    # Only the newest GM reply may be corrected, so only its message offers an edit control.
    editable_message_id = next((m.id for m in reversed(messages) if m.role == "assistant"), 0)
    # A running turn is visible to every page, including a second tab of the account that
    # started it. The busy flag is in-process, like the typing hints; a page that misses it
    # still catches the saved reply through the live stream's newest event.
    gm_busy = turn_busy(campaign.id) and world.state.turn is not None
    gm_activity, gm_reply = turn_progress(campaign.id) if gm_busy else ("", "")
    interact = _interaction_state(
        world.state,
        user.id,
        pending,
        is_owner=is_owner,
        busy=gm_busy,
        gm_plays_hirelings=campaign.gm_plays_hirelings,
    )
    music = music_view(
        world.state,
        clock_rules=rule_set.clock if rule_set is not None else None,
    )
    # The characters this account plays, and which of them it may edit or rebuild. A respec
    # waits for the scene: a turn or an encounter in progress is not the moment to replace a
    # sheet out from under the GM.
    controlled = level_up_service.controlled_characters(world.state, user.id)
    editable_names = tuple(
        character.name
        for character in controlled
        if rule_set is not None
        and character_field_service.editable_fields(rule_set.character, character)
    )
    respec_open = (
        campaign.allow_respec and world.state.turn is None and world.state.encounter is None
    )
    respec_names = tuple(
        character.name for character in controlled if respec_open and not character.out_of_play
    )
    values = {
        "campaign": campaign,
        "world": world_template,
        "scene": scene,
        "scene_bar": scene_bar,
        "world_map": world_map,
        "time": time_view(world.state, rule_set.clock if rule_set else None),
        "story": story_view(world.state),
        "rule_set": rule_set,
        "compendium": compendium,
        "creature_links": compendium.creature_links,
        "place_links": compendium.place_links,
        "messages": messages,
        "transcript": transcript,
        "player_name": player_name,
        "acting_name": acting_name,
        "context": context,
        "draft": draft,
        "pending": pending,
        "advancement_due": advancement_due,
        "advancement_available": advancement_available,
        "start_levels": (
            level_up_service.start_level_options(rule_set) if rule_set is not None else ()
        ),
        "start_level": start_level,
        "follow_owner_level": follow_owner_level,
        "campaign_options": campaign_view(
            options,
            world.state.options,
            include_starting=not world.state.opened,
        ),
        "campaign_setting": campaign.setting,
        "available_table_genres": library.available_table_genres,
        "selected_table_genres": _campaign_genres(campaign, rule_set),
        "available_table_tones": rule_set.table_tones if rule_set is not None else (),
        "selected_table_tones": _campaign_tones(campaign, rule_set),
        "category_help": CREATIVE_CATEGORY_HELP,
        "tone_help": TONE_HELP,
        "allow_respec": campaign.allow_respec,
        "editable_names": editable_names,
        "respec_names": respec_names,
        "can_prepare_spells": rule_set is not None and "prepare_spells" in rule_set.tool_calls,
        "factions": faction_views(world.state, rule_set.tallies if rule_set else {}),
        "projects": sorted(
            world.state.projects.values(),
            key=lambda project: (project.completed, project.name.casefold()),
        ),
        "models": request.app.state.catalog.specs(),
        "source_documents": source_documents,
        "document_views": document_views,
        "document_pricing_label": document_pricing_label,
        "library_choices": (
            _library_choice_views(request, user.id, campaign.rule_set) if is_owner else []
        ),
        "custom_options": custom_options,
        "credit_price": credit_price,
        "credit_balance": credit_balance,
        "credits_exempt": credits_exempt,
        "credits_blocked": not credits_ok,
        "credit_message": credit_message,
        "encounter": encounter,
        "encounter_rows": _encounter_rows(encounter) if encounter is not None else [],
        "local_map": local_map,
        "local_map_rows": _encounter_rows(local_map) if local_map is not None else [],
        "debug_panel": settings.debug_panel,
        "debug_currency": (
            rule_set.marketplace.currency if rule_set and rule_set.marketplace else ""
        ),
        "debug_stats": [(stat.id, stat.name) for stat in spec.stats.values()],
        "debug_tools": debug_tools,
        "debug_features": debug_features,
        "debug_xp": debug_xp,
        "debug_advancement": debug_advancement,
        "debug_injection": world.state.debug_injection,
        "pc_invincible": viewer_pc.invincible if viewer_pc is not None else False,
        "item_kind_icons": magic.item_kind_icons if magic is not None else {},
        "is_owner": is_owner,
        "viewer_id": user.id,
        "editable_message_id": editable_message_id,
        "show_internal_thinking": bool(user.show_internal_thinking),
        "music": music,
        "members": members,
        "invites": invites,
        "removed_members": removed_members,
        "unclaimed": [c.name for c in world.state.pcs() if c.unclaimed],
        "last_event": newest,
        "turn_status": interact["status"],
        "gm_busy": gm_busy,
        "gm_activity": gm_activity,
        "gm_reply": gm_reply,
        "waiting_for": interact["waiting_for"],
        "composer_blocked": interact["composer_blocked"],
        "pending_for_viewer": interact["pending_for_viewer"],
        "auto_start": interact["auto_start"] and credits_ok,
        "encounter_control": interact["encounter_control"],
    }
    if location_fragment:
        return render_fragment(request, "_location_details.html", **values)
    if fragment:
        return render_fragment(request, "campaign_live.html", **values)
    return render(request, "campaign.html", status_code=status_code, error=error, **values)


@dataclass(frozen=True)
class _Interaction:
    """Who may act now, for the page's controls and the live refresh."""

    status: str
    waiting_for: str = ""
    composer_blocked: bool = False
    pending_for_viewer: bool = True
    auto_start: bool = False
    # "end", "start", or "" for the encounter controls.
    encounter_control: str = ""


def _interaction_state(
    state: CampaignState,
    user_id: int,
    pending: Any,
    *,
    is_owner: bool,
    busy: bool = False,
    gm_plays_hirelings: bool = False,
) -> dict:
    """The page's view of whose turn it is. Every player sees the same turn, but only the
    player whose character is acting may post. The owner may also end anyone's turn."""
    status = "busy" if state.turn is not None else "idle"
    if pending is not None and pending.prompt is not None:
        status = "prompt"
    elif pending is not None and pending.error is not None:
        status = "failed"
    pending_for_viewer = pending is None or pending.player_id in (None, user_id)
    waiting_for = ""
    other_turn = False
    if pending is not None and not pending_for_viewer:
        waiting_for = f"{pending.player_name or 'Another player'} must answer the GM."
        other_turn = True
    open_turn = state.turn
    if (
        open_turn is not None
        and open_turn.player_id not in (None, user_id)
        and not (pending is not None and pending.prompt is not None)
    ):
        # A prompt belongs to the character's player, which may not be the player whose
        # message opened the reply. The pending branch above already names the right person.
        waiting_for = f"{open_turn.player_name or 'Another player'} is taking a turn."
        other_turn = True
    control = ""
    encounter = state.encounter
    if encounter is not None:
        gm_played = bool(getattr(encounter, "gm_played", False))
        actor = state.characters.get(name_key(encounter.acting)) if encounter.acting else None
        if actor is not None and actor.kind == PC_KIND and not gm_played:
            if (
                gm_plays_hirelings
                and getattr(actor, "hireling", False)
                and state.turn is None
                and pending is None
                and not busy
            ):
                # The hireling's turn was begun for the player before the setting changed.
                # Start hands it to the GM without repeating the turn in the Log.
                waiting_for = f"The GM plays {actor.name}'s turn."
                other_turn = True
                control = "start"
            else:
                mine = state.owned_by(actor, user_id)
                if not mine:
                    waiting_for = f"It is {actor.name}'s turn."
                    other_turn = True
                # The GM is resolving the action the player just described; ending the turn in
                # the middle of that reply would race it.
                if (mine or is_owner) and not busy:
                    control = "end"
        elif actor is not None:
            waiting_for = f"The GM is playing {actor.name}'s turn."
            other_turn = True
            if pending is None and not busy:
                # A reply that finished without ending the turn would otherwise leave the table
                # with no way forward, so the owner can close the NPC's turn by hand.
                waiting_for = f"{actor.name}'s turn is still open."
                control = "end" if is_owner else ""
        elif encounter.order and encounter.up < len(encounter.order) and not busy:
            up = encounter.up
            upcoming = None
            while up < len(encounter.order):
                candidate = state.characters.get(name_key(encounter.order[up]))
                if candidate is None or not (
                    getattr(candidate, "defeated", False)
                    or getattr(candidate, "fled", False)
                    or getattr(candidate, "surrendered", False)
                ):
                    upcoming = candidate
                    break
                up += 1
            if upcoming is not None:
                if upcoming.kind == PC_KIND and not (
                    getattr(upcoming, "hireling", False) and gm_plays_hirelings
                ):
                    mine = state.owned_by(upcoming, user_id)
                    if not mine:
                        waiting_for = f"Waiting for {upcoming.name}'s turn."
                        other_turn = True
                else:
                    control = "start"
                    waiting_for = f"Waiting to start {upcoming.name}'s turn."
    auto_start = bool(
        pending is not None
        and pending.auto_continue
        and (pending.player_id == user_id or (pending.player_id is None and is_owner))
    )
    composer_blocked = pending is not None or other_turn or busy or control == "start"
    return {
        "status": status,
        "waiting_for": waiting_for,
        "composer_blocked": composer_blocked,
        "pending_for_viewer": pending_for_viewer,
        "auto_start": auto_start,
        "encounter_control": control,
    }


def _local_map(state: CampaignState, rule_set: Any, player: Any = None) -> dict[str, Any] | None:
    """The map of the place the viewing player's character is in, if the place has one."""
    if rule_set is None:
        return None
    player = player if player is not None else state.pc()
    if player is None:
        return None
    return local_map_view(
        state,
        rule_set.grid,
        rule_set.terrain,
        rule_set.encounter_objects,
        state.characters,
        player.location,
    )


def _campaign_genres(campaign: Any, rule_set: Any) -> tuple[str, ...]:
    """The categories the campaign's tables and modules are filtered by, in the rule set's order
    when it has a say. A campaign with no stored choice keeps the rule set's own selection."""
    if campaign.table_genres:
        try:
            stored = json.loads(campaign.table_genres)
        except ValueError:
            stored = None
        if isinstance(stored, list) and all(isinstance(item, str) for item in stored):
            return tuple(stored)
    return rule_set.table_genres if rule_set is not None else ()


def _campaign_tones(campaign: Any, rule_set: Any) -> tuple[str, ...]:
    """The tones the campaign's mini modules are filtered by. A campaign with no stored choice
    keeps the rule set's available tones."""
    if campaign.table_tones:
        try:
            stored = json.loads(campaign.table_tones)
        except ValueError:
            stored = None
        if isinstance(stored, list) and all(isinstance(item, str) for item in stored):
            return tuple(stored)
    return rule_set.table_tones if rule_set is not None else ()


def _creation_pick_choices(
    form: FormData,
    submitted: Mapping[str, Any],
    spec: CharacterSpec,
    rule_set: RuleSet | None,
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    """The level-up picks a creation form chose, and its raw values for pick feature choices.

    A rule set without creation picks returns nothing, so the creation form and its
    submission are unchanged for rule sets whose level choices all wait for advancement."""
    if rule_set is None:
        return {}, {}
    rules = level_up_service.start_level_rules(rule_set)
    if rules is None or not rules.creation_picks:
        return {}, {}
    picks = creation_pick_fields(form, submitted.get("templates", {}), rules.creation_picks, spec)
    values = {key: value for key, value in form.multi_items() if isinstance(value, str)}
    return picks, values


def _creation_pending(state: Any, rule_set: Any, user_id: int) -> tuple[bool, bool]:
    """Whether the campaign options and this player's character still need creating. Options can
    only be pending while there is no player character, so a campaign is set up in one pass."""
    options = rule_set.campaign if rule_set else NO_CAMPAIGN
    pc = state.player_character(user_id)
    return bool(options.fields) and not state.options, pc is None or pc.out_of_play


def _party_members(
    state: CampaignState, spec: Any, player_id: int, hp_stat: str | None
) -> list[dict[str, Any]]:
    """This player's starting party: their player character and the hirelings they made for
    it. The player character comes first, so the first tab is the one the others follow."""
    pc = state.player_character(player_id)
    if pc is None:
        return []
    members = [pc]
    members.extend(
        character
        for character in state.characters.values()
        if character.hireling
        and not character.out_of_play
        and name_key(character.employer) == name_key(pc.name)
    )
    result: list[dict[str, Any]] = []
    for character in members:
        hp = hit_points(character, hp_stat)
        result.append(
            {
                "name": character.name,
                "kind": "hireling" if character.hireling else "pc",
                "role": (
                    f"Hireling of {character.employer}" if character.hireling else "Your character"
                ),
                "pronouns": character.pronouns or "",
                "hp": hp[0] if hp is not None else None,
                "hp_max": hp[1] if hp is not None else None,
                "templates": tuple(
                    spec.templates[template_id].name
                    for template_id in character.templates.values()
                    if template_id in spec.templates
                ),
                "summary": character.summary or character.description,
                "removable": bool(character.hireling),
            }
        )
    return result


def _encounter_rows(encounter: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """The encounter map as rows of cells. Each cell has the background or marked terrain and
    object under it, the cell's own colour, pattern, icon, and label, and the participant
    standing on it, if any."""
    occupants = {
        tuple(participant["cell"]): participant
        for participant in encounter["participants"]
        if participant["cell"] is not None
    }
    marks = {(mark["column"], mark["row"]): mark for mark in encounter["marked_cells"]}
    background = encounter["background"] or {}
    rows = []
    for row in range(encounter["rows"]):
        cells = []
        for column in range(encounter["columns"]):
            mark = marks.get((column, row), {})
            # A cell with no terrain of its own stands on the background.
            ground = mark if mark.get("terrain") else background
            occupant = occupants.get((column, row))
            terrain_name = ground.get("terrain", ground.get("name", ""))
            terrain_rule = ground.get("terrain_rule", ground.get("rule", ""))
            terrain_color = ground.get("terrain_color", ground.get("color", ""))
            terrain_pattern = ground.get("terrain_pattern", ground.get("pattern", ""))
            cell_color = mark.get("cell_color", "")
            blocks = bool(mark.get("blocks", False))
            label = mark.get("label", "")
            cells.append(
                {
                    "occupant": occupant,
                    "tip": _cell_tip(
                        occupant,
                        terrain_name,
                        terrain_rule,
                        mark.get("object", ""),
                        blocks,
                        label,
                    ),
                    "color": cell_color or terrain_color,
                    "cell_color": cell_color,
                    "terrain_color": terrain_color,
                    "terrain_name": terrain_name,
                    "terrain_pattern": terrain_pattern,
                    "pattern": mark.get("pattern", "") or terrain_pattern,
                    "difficult": bool(ground.get("difficult", False)),
                    "object_icon": mark.get("object_icon", ""),
                    "icon": mark.get("cell_icon", ""),
                    "object_color": mark.get("object_color", ""),
                    "object_solid": bool(mark.get("object_solid", False)),
                    "object_name": mark.get("object", ""),
                    "label": label,
                    "blocks": blocks,
                }
            )
        rows.append(cells)
    return rows


def _cell_tip(
    occupant: dict[str, Any] | None,
    terrain_name: str,
    terrain_rule: str,
    object_name: str = "",
    blocks: bool = False,
    label: str = "",
) -> str:
    """The hover text for a cell: the token on it, the cell's label, the object, and the ground
    under it with its rule effect. A blocking object replaces that rule, since nothing can enter
    the cell."""
    where = " on ".join(part for part in (object_name, terrain_name) if part)
    if not where:
        return occupant["name"] if occupant else label
    rule = "Blocks movement: no one can enter this cell." if blocks else terrain_rule
    ground = f"{where}. {rule}" if rule else f"{where}."
    text = f"{occupant['name']} on {ground}" if occupant else ground
    return f"{label}: {text}" if label else text


def _roll_key(campaign_id: int) -> str:
    """The session key for the stats a player is choosing between, until they create the
    character. The roll is kept on the server-signed session so the client cannot pick it."""
    return f"character-roll-{campaign_id}"


def _respec_roll_key(campaign_id: int, name: str) -> str:
    """The session key for the stats a player is choosing between while rebuilding a character.
    The roll is kept on the signed session, so the client cannot pick its stats."""
    return f"respec-roll-{campaign_id}-{name_key(name)}"


def _respec_target(state: Any, user_id: int, campaign: Any, name: str) -> Character:
    """The character this account may rebuild, or a refusal that says why. A respec needs the
    campaign's option, a character the player plays that is still in play, and a quiet scene: a
    turn or an encounter in progress is not the moment to replace a sheet."""
    if not campaign.allow_respec:
        raise InvalidInput("this campaign does not allow respeccing")
    if not name:
        raise InvalidInput("choose a character to respec")
    target = state.characters.get(name_key(name))
    if target is None or not character_field_service.controls_character(state, user_id, target):
        raise InvalidInput("only a character you play can be respecced")
    if target.kind != PC_KIND or target.out_of_play:
        raise InvalidInput(f"{target.name} is not in play")
    if state.turn is not None:
        raise InvalidInput("a respec waits until the GM's reply is finished")
    if state.encounter is not None:
        raise InvalidInput("a respec waits until the encounter is over")
    return target


def _roll_respec_stats(request: Request, user: User, campaign_id: int, name: str) -> dict[str, int]:
    rolled = roll_player_stats(
        request.app.state.engine, request.app.state.content, user.id, campaign_id
    )
    request.session[_respec_roll_key(campaign_id, name)] = rolled
    return rolled


def _roll_stats(request: Request, user: User, campaign_id: int) -> dict[str, int]:
    rolled = roll_player_stats(
        request.app.state.engine, request.app.state.content, user.id, campaign_id
    )
    request.session[_roll_key(campaign_id)] = rolled
    return rolled
