"""Private account library pages: JSON assets and compiled source documents."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from cygnusloom.auth.deps import page_user, verify_csrf
from cygnusloom.services import credits as credit_service
from cygnusloom.services import documents as documents_service
from cygnusloom.services import user_library
from cygnusloom.services.common import InvalidInput
from cygnusloom.web.forms import form_text
from cygnusloom.web.rendering import render

router = APIRouter(prefix="/library")
MAX_LIBRARY_JSON_BYTES = 10_000_000


def _flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def _models(request: Request) -> tuple[list[Any], str]:
    catalog = request.app.state.catalog
    specs = list(catalog.specs())
    return specs, catalog.default_model_id()


def _user_view(request: Request, user_id: int) -> Any:
    return user_library.library_for_user(
        request.app.state.engine, request.app.state.content, user_id
    )


def _rule_sets(request: Request, user_id: int) -> tuple[Any, str]:
    try:
        view = _user_view(request, user_id)
        return view.rule_sets, ""
    except InvalidInput as exc:
        return request.app.state.content.rule_sets, str(exc)


def _start_pending_jobs(request: Request, user: Any, items: Any, rule_sets: Any) -> None:
    registry = request.app.state.library_jobs
    for item in items:
        for variant in item.variants:
            if not variant.active:
                continue
            snapshot = registry.snapshot(variant.id)
            if snapshot is not None and snapshot.get("status") in ("queued", "working"):
                continue
            if variant.rule_set_id not in rule_sets:
                user_library.store_variant_error(
                    request.app.state.engine,
                    variant.id,
                    "the rule set is no longer available",
                )
                continue
            registry.start(
                request.app.state.engine,
                request.app.state.content,
                request.app.state.providers,
                user.id,
                item.id,
                variant.id,
                item.name,
                variant.rule_set_id,
            )


_DOCUMENT_KIND_LABELS = {"pdf": "PDF", "markdown": "Markdown", "text": "Text"}


def _count_label(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _variant_state(variant: Any, snapshot: Mapping[str, object] | None) -> dict[str, Any]:
    """The display state of one compiled document variant, including a live job if any."""
    raw = str(snapshot.get("status") or variant.status) if snapshot else variant.status
    if raw in ("queued", "pending"):
        key = "queued"
    elif raw == "working":
        key = "compiling"
    elif raw == "failed":
        key = "failed"
    else:
        key = "ready"
    percent: int | None = None
    progress = snapshot.get("progress") if snapshot else None
    if key == "compiling" and isinstance(progress, (int, float)):
        percent = round(max(0.0, min(1.0, float(progress))) * 100)
    stage = str(snapshot.get("stage") or "") if snapshot else ""
    detail = str(snapshot.get("detail") or "") if snapshot else ""
    error = str(snapshot.get("error") or variant.error) if snapshot else variant.error
    if key == "compiling" and not stage:
        stage = "Compiling"
    if key == "queued" and not stage:
        stage = "Waiting to start"
    return {"key": key, "percent": percent, "stage": stage, "detail": detail, "error": error}


def _document_status(variants: list[dict[str, Any]]) -> tuple[str, str]:
    """A one-line summary of a document's compiled variants for the list and detail header."""
    if not variants:
        return "stored", "Stored only"
    active = next(
        (entry for entry in variants if entry["state"]["key"] in ("compiling", "queued")), None
    )
    if active is not None:
        state = active["state"]
        rule = active["view"].rule_set_name or active["view"].rule_set_id
        if state["key"] == "queued":
            return "compiling", f"Queued · {rule}"
        if state["percent"] is not None:
            return "compiling", f"Compiling {state['percent']}% · {rule}"
        return "compiling", f"Compiling · {rule}"
    ready = [entry for entry in variants if entry["state"]["key"] == "ready"]
    failed = sum(1 for entry in variants if entry["state"]["key"] == "failed")
    if failed and not ready:
        return "failed", "Compilation failed"
    if failed:
        return "partial", f"{len(ready)} of {len(variants)} compiled · {failed} failed"
    if len(ready) == 1:
        rule = ready[0]["view"].rule_set_name or ready[0]["view"].rule_set_id
        return "ready", f"Compiled · {rule}"
    return "ready", f"{len(ready)} rule sets compiled"


def _library_page(
    request: Request,
    user: Any,
    *,
    status_code: int = 200,
    error: str = "",
    json_name: str = "",
    json_text: str = "",
    json_rule_set: str = "",
    upload_rule_set: str = "",
    upload_model: str = "",
    selected: str = "",
    dialog: str = "",
    edit_text: str | None = None,
    edit_name: str = "",
    edit_rule_set: str = "",
) -> Response:
    engine = request.app.state.engine
    items = user_library.list_items(engine, user.id)
    rule_sets, library_error = _rule_sets(request, user.id)
    _start_pending_jobs(request, user, items, rule_sets)
    registry = request.app.state.library_jobs
    variant_jobs: dict[int, dict[str, object]] = {}
    active = False
    for item in items:
        for variant in item.variants:
            snapshot = registry.snapshot(variant.id)
            if snapshot is not None:
                variant_jobs[variant.id] = snapshot
            if variant.active:
                active = True
    document_entries: list[dict[str, Any]] = []
    json_entries: list[dict[str, Any]] = []
    for item in items:
        if item.is_document:
            variants = [
                {"view": variant, "state": _variant_state(variant, variant_jobs.get(variant.id))}
                for variant in item.variants
            ]
            status_key, status_label = _document_status(variants)
            used_rules = {entry["view"].rule_set_id for entry in variants}
            compile_rule = next(
                (rule_set_id for rule_set_id in rule_sets if rule_set_id not in used_rules),
                next(iter(rule_sets), ""),
            )
            created = item.created_at
            document_entries.append(
                {
                    "key": f"doc:{item.id}",
                    "item": item,
                    "is_document": True,
                    "icon": "file-text" if item.document_kind in ("markdown", "text") else "file",
                    "kind_label": _DOCUMENT_KIND_LABELS.get(
                        item.document_kind, (item.document_kind or "document").title()
                    ),
                    "section_count": len(item.sections),
                    "added": f"{created:%b} {created.day}" if created else "",
                    "variants": variants,
                    "status_key": status_key,
                    "status_label": status_label,
                    "compile_rule": compile_rule,
                }
            )
            continue
        definitions = item.definitions
        preview = [
            {
                "type": str(definition.get("type") or ""),
                "name": str(
                    definition.get("name") or definition.get("label") or definition.get("id") or ""
                ),
            }
            for definition in definitions[:4]
            if isinstance(definition, Mapping)
        ]
        count = _count_label(len(definitions), "definition")
        if item.kind == user_library.ITEM_DEFINITIONS:
            kind_label = "Definition pack"
            icon = "braces"
            validated = rule_sets.get(item.rule_set_id)
            validated_name = validated.name if validated is not None else item.rule_set_id
            meta = (
                f"{count} · validated for {validated_name}"
                if item.rule_set_id
                else f"{count} · basic validation"
            )
        elif item.kind == user_library.ITEM_RULE_SET:
            kind_label = "Custom rule set"
            icon = "book"
            meta = f"{count} · id {item.content_id}"
        else:
            kind_label = "Custom world"
            icon = "globe"
            meta = f"{count} · id {item.content_id}"
        json_entries.append(
            {
                "key": f"json:{item.id}",
                "item": item,
                "is_document": False,
                "icon": icon,
                "kind_label": kind_label,
                "meta": meta,
                "definition_count": len(definitions),
                "preview": preview,
            }
        )
    entries = document_entries + json_entries
    requested = selected.strip() or request.query_params.get("item", "").strip()
    selected_entry = next((entry for entry in entries if entry["key"] == requested), None)
    detail_open = selected_entry is not None
    if selected_entry is None and entries:
        selected_entry = entries[0]
    selected_key = selected_entry["key"] if selected_entry is not None else ""
    models, default_model = _models(request)
    return render(
        request,
        "library.html",
        status_code=status_code,
        error=error or library_error,
        items=items,
        entries=entries,
        document_entries=document_entries,
        json_entries=json_entries,
        selected_entry=selected_entry,
        selected_key=selected_key,
        detail_open=detail_open,
        dialog=dialog,
        edit_text=edit_text,
        edit_name=edit_name,
        edit_rule_set=edit_rule_set,
        rule_sets=list(rule_sets.values()),
        models=models,
        default_model=default_model,
        selected_upload_model=upload_model or default_model,
        selected_upload_rule_set=upload_rule_set,
        json_name=json_name,
        json_text=json_text,
        json_rule_set=json_rule_set,
        variant_jobs=variant_jobs,
        library_active=active,
    )


def _quote_payload(
    token: str,
    quote: documents_service.DocumentQuote,
    *,
    show_credits: bool,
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


def _free_quote(
    request: Request, user_id: int, entries: list[tuple[str, documents_service.DocumentText]]
) -> documents_service.DocumentQuote:
    documents = tuple(
        documents_service.QuotedDocument(
            name=name,
            kind=prepared.kind,
            characters=len(prepared.text),
            pages=prepared.pages,
            credits=0,
        )
        for name, prepared in entries
    )
    return documents_service.DocumentQuote(
        documents=documents,
        total=0,
        balance=credit_service.balance(request.app.state.engine, user_id),
        reply_price=0,
        pricing=documents_service.DocumentPricing(),
    )


async def _prepare_async_uploads(
    form: FormData,
) -> list[tuple[str, documents_service.DocumentText]]:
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


def _validated_upload_choice(
    request: Request,
    user_id: int,
    model: str,
    rule_set: str,
) -> tuple[Any, str, str]:
    view = _user_view(request, user_id)
    rule_set = rule_set.strip()
    model = model.strip()
    if rule_set:
        if rule_set not in view.rule_sets:
            raise InvalidInput("that rule set is not available")
        if not model:
            model = _models(request)[1]
        if model not in request.app.state.catalog.model_ids():
            raise InvalidInput("that model is not available")
    else:
        model = ""
    return view, rule_set, model


def _quote_entries(
    request: Request,
    user_id: int,
    entries: list[tuple[str, documents_service.DocumentText]],
    model: str,
    rule_set: str,
) -> documents_service.DocumentQuote:
    if not rule_set:
        return _free_quote(request, user_id, entries)
    return documents_service.quote_documents(
        request.app.state.engine,
        request.app.state.settings,
        user_id,
        model,
        entries,
    )


@router.get("")
def library_page(request: Request) -> Response:
    user = page_user(request)
    return _library_page(request, user)


@router.get("/status")
def library_status(request: Request) -> Response:
    user = page_user(request)
    engine = request.app.state.engine
    items = user_library.list_items(engine, user.id)
    rule_sets, _error = _rule_sets(request, user.id)
    _start_pending_jobs(request, user, items, rule_sets)
    registry = request.app.state.library_jobs
    variants: list[dict[str, Any]] = []
    for item in items:
        for variant in item.variants:
            snapshot = registry.snapshot(variant.id)
            status = str(snapshot.get("status") or variant.status) if snapshot else variant.status
            variants.append(
                {
                    "item_id": item.id,
                    "variant_id": variant.id,
                    "name": item.name,
                    "rule_set_id": variant.rule_set_id,
                    "status": status,
                    "stage": str(snapshot.get("stage") or "") if snapshot else "",
                    "progress": snapshot.get("progress") if snapshot else None,
                    "detail": str(snapshot.get("detail") or "") if snapshot else "",
                    "error": str(snapshot.get("error") or variant.error)
                    if snapshot
                    else variant.error,
                }
            )
    return JSONResponse(
        {
            "variants": variants,
            "active": any(v["status"] in ("queued", "pending", "working") for v in variants),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/documents/quote")
async def quote_library_documents(request: Request) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    try:
        model = form_text(form, "model").strip()
        rule_set = form_text(form, "rule_set").strip()
        _view, rule_set, model = _validated_upload_choice(request, user.id, model, rule_set)
        token = form_text(form, "upload_token").strip()
        entries: list[tuple[str, documents_service.DocumentText]] = []
        if token:
            pending = documents_service.pending_upload(token, owner_id=user.id, campaign_id=None)
            if pending is not None:
                entries = list(pending.entries)
        if not entries:
            entries = await _prepare_async_uploads(form)
            token = ""
        if not entries:
            raise InvalidInput("choose one or more PDF, Markdown, or text files to add")
        quote = _quote_entries(request, user.id, entries, model, rule_set)
        if not token:
            token = documents_service.hold_upload(user.id, None, entries).token
    except InvalidInput as exc:
        return JSONResponse(
            {"error": str(exc)}, status_code=400, headers={"Cache-Control": "no-store"}
        )
    return JSONResponse(
        _quote_payload(token, quote, show_credits=not request.app.state.settings.single_player),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/documents")
async def add_library_documents(request: Request) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    upload_token = form_text(form, "upload_token").strip()
    try:
        model = form_text(form, "model").strip()
        rule_set = form_text(form, "rule_set").strip()
        view, rule_set, model = _validated_upload_choice(request, user.id, model, rule_set)
        rule_set_name = view.rule_sets[rule_set].name if rule_set else ""
        token = form_text(form, "upload_token").strip()
        if token:
            pending = documents_service.pending_upload(token, owner_id=user.id, campaign_id=None)
            if pending is not None:
                entries = list(pending.entries)
            else:
                entries = await _prepare_async_uploads(form)
                if not entries:
                    raise InvalidInput("that upload expired; choose the files again")
        else:
            entries = await _prepare_async_uploads(form)
            if not entries:
                raise InvalidInput("choose one or more PDF, Markdown, or text files to add")
        quote = _quote_entries(request, user.id, entries, model, rule_set)
        if quote.total > 0:
            if not quote.affordable:
                raise InvalidInput(
                    documents_service.shortfall_message(quote.total, quote.balance, len(entries))
                )
            if form_text(form, "confirm_upload").strip() != "1":
                if not upload_token:
                    upload_token = documents_service.hold_upload(user.id, None, entries).token
                credits_text = "1 credit" if quote.total == 1 else f"{quote.total} credits"
                return render(
                    request,
                    "upload_confirm.html",
                    heading="Confirm library documents",
                    action="/library/documents",
                    cancel_url="/library",
                    token=upload_token,
                    documents=quote.documents,
                    total=quote.total,
                    balance=quote.balance,
                    remaining=quote.balance - quote.total,
                    fields={"model": model, "rule_set": rule_set},
                    submit_label=f"Add to library · {credits_text}",
                    busy_label="Adding documents…",
                )
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            upload_rule_set=form_text(form, "rule_set"),
            upload_model=form_text(form, "model"),
            dialog="dialog-add-documents",
        )
    added_items: list[tuple[int, int, str]] = []
    first_item_id: int | None = None
    for index, (name, prepared) in enumerate(entries):
        item_id = user_library.create_document_item(engine, user.id, name, prepared)
        if first_item_id is None:
            first_item_id = item_id
        if rule_set:
            price = quote.documents[index].credits
            variant = user_library.start_variant(engine, item_id, rule_set, rule_set_name, model)
            if price > 0:
                credit_service.charge_document(
                    engine,
                    user.id,
                    price,
                    campaign_id=None,
                    note=f"library document {name} ({rule_set})",
                )
            added_items.append((item_id, variant.id, name))
    documents_service.discard_upload(upload_token)
    for item_id, variant_id, name in added_items:
        request.app.state.library_jobs.start(
            engine,
            request.app.state.content,
            request.app.state.providers,
            user.id,
            item_id,
            variant_id,
            name,
            rule_set,
        )
    if rule_set:
        noun = "document" if len(entries) == 1 else "documents"
        _flash(
            request,
            f"Added {len(entries)} library {noun} and started compiling JSON for "
            f"{rule_set_name or rule_set}.",
        )
    else:
        noun = "document" if len(entries) == 1 else "documents"
        _flash(request, f"Added {len(entries)} library {noun}. Add a rule set to compile JSON.")
    target = f"/library?item=doc:{first_item_id}" if first_item_id is not None else "/library"
    return RedirectResponse(target, status_code=303)


@router.post("/json")
async def add_library_json(request: Request) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    rule_set = form_text(form, "rule_set")
    text = ""
    try:
        text = await _json_text(form)
        item = user_library.create_json_item(
            request.app.state.engine,
            request.app.state.content,
            user.id,
            name=name,
            raw_text=text,
            rule_set_id=rule_set,
        )
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            json_name=name,
            json_text=text,
            json_rule_set=rule_set,
            dialog="dialog-add-json",
        )
    _flash(request, f"Added {item.name} to your library.")
    return RedirectResponse(f"/library?item=json:{item.id}", status_code=303)


async def _json_text(form: FormData) -> str:
    upload = form.get("json_file")
    if hasattr(upload, "read") and getattr(upload, "filename", ""):
        raw = await upload.read(MAX_LIBRARY_JSON_BYTES + 1)
        if len(raw) > MAX_LIBRARY_JSON_BYTES:
            raise InvalidInput("that JSON file is too large for the library")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise InvalidInput("that JSON file is not valid UTF-8") from exc
    return form_text(form, "json_text")


@router.post("/json/{item_id}")
async def update_library_json(request: Request, item_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    name = form_text(form, "name")
    rule_set = form_text(form, "rule_set")
    text = ""
    try:
        text = await _json_text(form)
        item = user_library.update_json_item(
            request.app.state.engine,
            request.app.state.content,
            user.id,
            item_id,
            name=name,
            raw_text=text,
            rule_set_id=rule_set,
        )
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            selected=f"json:{item_id}",
            dialog=f"dialog-json-{item_id}",
            edit_text=text,
            edit_name=name,
            edit_rule_set=rule_set,
        )
    _flash(request, f"Saved {item.name}.")
    return RedirectResponse(f"/library?item=json:{item.id}", status_code=303)


@router.post("/items/{item_id}/delete")
async def delete_library_item(request: Request, item_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    try:
        item = user_library.get_item(request.app.state.engine, user.id, item_id)
        user_library.delete_item(
            request.app.state.engine,
            user.id,
            item_id,
            base_library=request.app.state.content,
        )
    except InvalidInput as exc:
        return _library_page(request, user, status_code=400, error=str(exc))
    _flash(request, f"Removed {item.name} from your library.")
    return RedirectResponse("/library", status_code=303)


@router.post("/items/{item_id}/compile")
async def compile_library_document(request: Request, item_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    engine = request.app.state.engine
    try:
        item = user_library.get_item(engine, user.id, item_id)
        if not item.is_document:
            raise InvalidInput("only document library items can be compiled")
        view, rule_set, model = _validated_upload_choice(
            request,
            user.id,
            form_text(form, "model"),
            form_text(form, "rule_set"),
        )
        if not rule_set:
            raise InvalidInput("choose a rule set to compile JSON for")
        prepared = user_library.restore_document_text(item)
        quote = _quote_entries(request, user.id, [(item.name, prepared)], model, rule_set)
        if quote.total > 0:
            if not quote.affordable:
                raise InvalidInput(
                    documents_service.shortfall_message(quote.total, quote.balance, 1)
                )
            if form_text(form, "confirm_upload").strip() != "1":
                return render(
                    request,
                    "upload_confirm.html",
                    heading="Confirm library compilation",
                    action=f"/library/items/{item_id}/compile",
                    cancel_url=f"/library?item=doc:{item_id}",
                    token="",
                    documents=quote.documents,
                    total=quote.total,
                    balance=quote.balance,
                    remaining=quote.balance - quote.total,
                    fields={"model": model, "rule_set": rule_set},
                    submit_label=f"Compile · {quote.total} credit{'' if quote.total == 1 else 's'}",
                    busy_label="Starting compilation…",
                )
        rule_set_name = view.rule_sets[rule_set].name
        variant = user_library.start_variant(engine, item.id, rule_set, rule_set_name, model)
        if quote.total > 0:
            credit_service.charge_document(
                engine,
                user.id,
                quote.total,
                campaign_id=None,
                note=f"library document {item.name} ({rule_set})",
            )
        request.app.state.library_jobs.start(
            engine,
            request.app.state.content,
            request.app.state.providers,
            user.id,
            item.id,
            variant.id,
            item.name,
            rule_set,
        )
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            selected=f"doc:{item_id}",
        )
    _flash(request, f"Started compiling {item.name} for {rule_set_name}.")
    return RedirectResponse(f"/library?item=doc:{item.id}", status_code=303)


@router.post("/items/{item_id}/variants/{variant_id}/retry")
async def retry_library_variant(request: Request, item_id: int, variant_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    engine = request.app.state.engine
    try:
        item = user_library.get_item(engine, user.id, item_id)
        variant = user_library.get_variant(engine, user.id, item_id, variant_id)
        view = _user_view(request, user.id)
        if variant.rule_set_id not in view.rule_sets:
            raise InvalidInput(f"the rule set {variant.rule_set_id!r} is not available")
        reset = user_library.start_variant(
            engine,
            item.id,
            variant.rule_set_id,
            view.rule_sets[variant.rule_set_id].name,
            variant.model,
        )
        request.app.state.library_jobs.start(
            engine,
            request.app.state.content,
            request.app.state.providers,
            user.id,
            item.id,
            reset.id,
            item.name,
            variant.rule_set_id,
        )
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            selected=f"doc:{item_id}",
        )
    _flash(request, f"Retrying compilation of {item.name}.")
    return RedirectResponse(f"/library?item=doc:{item.id}", status_code=303)


@router.post("/items/{item_id}/variants/{variant_id}")
async def edit_library_variant(request: Request, item_id: int, variant_id: int) -> Response:
    user = page_user(request)
    await verify_csrf(request)
    form = await request.form()
    definitions_text = form_text(form, "definitions_text")
    engine = request.app.state.engine
    try:
        item = user_library.get_item(engine, user.id, item_id)
        variant = user_library.get_variant(engine, user.id, item_id, variant_id)
        if variant.active:
            raise InvalidInput("that variant is still compiling")
        normalized, index = user_library.validate_variant_definitions(
            engine,
            request.app.state.content,
            user.id,
            variant,
            definitions_text,
        )
        user_library.store_variant_definitions(engine, variant_id, normalized, index)
    except InvalidInput as exc:
        return _library_page(
            request,
            user,
            status_code=400,
            error=str(exc),
            selected=f"doc:{item_id}",
            dialog=f"dialog-variant-{variant_id}",
            edit_text=definitions_text,
        )
    _flash(request, f"Saved compiled JSON for {item.name}.")
    return RedirectResponse(f"/library?item=doc:{item.id}", status_code=303)


__all__ = ["router"]
