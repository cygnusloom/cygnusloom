"""Uploaded source documents: the adventures and reference material a campaign uses.

A published module is copyrighted, so it is never bundled with the app. The owner uploads one or
more documents when the campaign is created, or adds and removes them later in Settings. The text
is extracted once, and the campaign stores that text with a section index. The AI GM reads each
document as plain text through the document tools: it can list the indexes, read any character
range, and search for a word. Only text is stored, so a PDF is never served back and no player
page shows the source.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, select
from sqlmodel import Session

from cygnusloom.config import (
    DEFAULT_DOCUMENT_MULTIPLE,
    DEFAULT_DOCUMENT_PER_100K,
    DEFAULT_DOCUMENT_PRICING,
    Settings,
)
from cygnusloom.db.models import Campaign, CampaignDocument, LlmModel
from cygnusloom.services import credits as credit_service
from cygnusloom.services.common import InvalidInput, session_scope

# A module is a whole book, so the upload cap is generous. The stored-text cap keeps one file
# from dominating the database, the prompt budget, and every search.
MAX_DOCUMENT_BYTES = 1024 * 1024 * 1024
MAX_DOCUMENT_CHARACTERS = 100_000_000
MAX_PDF_PAGES = 3000
MAX_SECTIONS = 400
# A section index is part of a tool result, so a book with hundreds of headings still gets a
# readable overview; search reaches the rest.
LISTED_SECTIONS = 80
# The unit a flat document price is measured in: one block of 100,000 characters of extracted
# text is about 25,000 tokens, roughly one long turn's worth of input.
CHARACTERS_PER_CREDIT = 100_000
READ_LENGTH = 6000
MAX_READ_LENGTH = 20000
SEARCH_RESULTS = 8
# A quote keeps the extracted files on the server until its upload is confirmed, so the browser
# does not send them again and the charge covers exactly what was priced. The store is small and
# short-lived; abandoned quotes are dropped after the TTL or when newer ones need the room.
PENDING_TTL_SECONDS = 2 * 60 * 60
PENDING_MAX_UPLOADS = 16
PENDING_MAX_CHARACTERS = 100_000_000
# How far around a query word another query word may sit and still share a passage's score.
_SEARCH_WINDOW = 260
_SEARCH_TERM = re.compile(r"[^\W_]+", re.UNICODE)
_PASSAGE_CHARS = 8000
_MARKDOWN_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_CHAPTER_HEADING = re.compile(
    r"^[ \t]*(part|chapter|appendix|book|act|scene|introduction|prologue|epilogue|interlude)"
    r"\b[^\n]{0,80}$",
    re.IGNORECASE | re.MULTILINE,
)
_CAPS_HEADING = re.compile(r"^[ \t]*([A-Z0-9][A-Z0-9 '&:,.!?()/-]{2,59})[ \t]*$", re.MULTILINE)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentSection:
    """One entry of a document's index: a heading and where its text starts."""

    title: str
    offset: int
    page: int | None = None

    def as_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"title": self.title, "offset": self.offset}
        if self.page is not None:
            entry["page"] = self.page
        return entry


DOCUMENT_INDEX_KINDS = (
    "character_option",
    "rule",
    "creature",
    "item",
    "spell",
    "place",
    "cast",
    "adventure",
    "table",
    "lore",
    "other",
)
LISTED_INDEX_ENTRIES = 60


@dataclass(frozen=True)
class DocumentSummary:
    """Just what the turn orientation and the settings page need, so neither reads a book's text
    to name it."""

    name: str
    kind: str
    characters: int
    id: int = 0
    credits: int = 0
    summary: str = ""
    contents: tuple[str, ...] = ()
    indexed: bool = False
    error: str = ""
    topics: int = 0
    options: int = 0
    skipped: int = 0
    repaired: int = 0
    failed: int = 0


@dataclass(frozen=True)
class DocumentIndexEntry:
    """One topic of the automatic document index, anchored in the document's text."""

    title: str
    kind: str
    offset: int
    page: int | None = None
    summary: str = ""
    keywords: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "title": self.title,
            "kind": self.kind,
            "offset": self.offset,
        }
        if self.page is not None:
            entry["page"] = self.page
        if self.summary:
            entry["summary"] = self.summary
        if self.keywords:
            entry["keywords"] = list(self.keywords)
        return entry


@dataclass(frozen=True)
class DocumentIndex:
    """What a document holds, where its topics are, and which character options it supplied."""

    summary: str = ""
    contents: tuple[str, ...] = ()
    entries: tuple[DocumentIndexEntry, ...] = ()
    options: tuple[dict[str, str], ...] = ()
    skipped: int = 0
    repaired: int = 0
    failed: int = 0
    error: str = ""

    @property
    def ready(self) -> bool:
        return not self.error and bool(self.summary or self.entries or self.contents)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "version": 1,
            "summary": self.summary,
            "contents": list(self.contents),
            "entries": [entry.as_dict() for entry in self.entries],
            "options": [dict(option) for option in self.options],
            "skipped": self.skipped,
            "repaired": self.repaired,
            "failed": self.failed,
        }
        if self.error:
            data["error"] = self.error
        return data


@dataclass(frozen=True)
class DocumentText:
    """Extracted text and its index, ready to store."""

    kind: str
    text: str
    sections: tuple[DocumentSection, ...]
    title: str = ""
    pages: int = 0


@dataclass(frozen=True)
class DocumentHeader:
    """One stored document's metadata without its full text."""

    id: int
    name: str
    kind: str
    characters: int
    credits: int
    sections: str
    index_data: str


def document_name(filename: str) -> str:
    """The uploaded file's own name, without any path or control characters, capped for the
    database. A name reaches the GM's prompt, so a newline in it must not become an instruction."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]+", " ", base).strip()
    return (base or "Adventure source")[:200]


def document_kind(filename: str) -> str:
    lower = filename.casefold()
    if lower.endswith(".pdf"):
        return "pdf"
    if lower.endswith((".md", ".markdown")):
        return "markdown"
    return "text"


@dataclass(frozen=True)
class DocumentPricing:
    """How one model prices an uploaded adventure source.

    `hybrid` (the default) charges the greater of `multiple` times the model's credits per reply
    or `per_100k` credits for each started 100,000 characters. A typical 260,000-character
    adventure still costs three replies at the default one credit per reply, while a full
    1,000,000-character rulebook or bestiary costs ten credits instead of the same flat three.
    `turns` charges only the reply multiple once per document; `characters` charges only the size
    fee.

    DeepSeek evidence for the default: `deepseek-flash` publishes $0.15 per 1M cache-miss input
    tokens, $0.003 per 1M cache-hit tokens, and $0.60 per 1M output tokens off-peak (double in
    its peak hours). A 260,000-character document is about 65,000 tokens, so one full read costs
    about $0.01, the same as roughly half of a measured GM reply. The GM searches and re-reads a
    book across a whole campaign, and a million-character reference book holds several times as
    much searchable material, so the size-aware default keeps both the short-module price and a
    fair fee for full books.
    """

    mode: str = DEFAULT_DOCUMENT_PRICING
    multiple: int = DEFAULT_DOCUMENT_MULTIPLE
    per_100k: int = DEFAULT_DOCUMENT_PER_100K

    def price(self, characters: int, reply_price: int) -> int:
        """The credits to charge for one uploaded document. A free model stays free."""
        if reply_price <= 0:
            return 0
        if self.mode == "characters":
            blocks = max(1, math.ceil(max(0, characters) / CHARACTERS_PER_CREDIT))
            return self.per_100k * blocks
        by_replies = self.multiple * reply_price
        if self.mode == "hybrid":
            blocks = max(1, math.ceil(max(0, characters) / CHARACTERS_PER_CREDIT))
            return max(by_replies, self.per_100k * blocks)
        return by_replies

    def describe(self, reply_price: int) -> str:
        """A short player-facing description of this price at a model's reply price."""
        if reply_price <= 0:
            return "free"
        total = self.multiple * reply_price
        credits = "credit" if total == 1 else "credits"
        if self.mode == "characters":
            fee = "credit" if self.per_100k == 1 else "credits"
            return f"{self.per_100k} {fee} per 100,000 characters"
        replies = "reply" if self.multiple == 1 else "replies"
        by_replies = f"{self.multiple} {replies} ({total} {credits})"
        if self.mode == "hybrid":
            fee = "credit" if self.per_100k == 1 else "credits"
            return f"the greater of {by_replies} or {self.per_100k} {fee} per 100,000 characters"
        return f"{by_replies} per document"


@dataclass(frozen=True)
class QuotedDocument:
    """One file of an upload quote: what was read and what storing it will cost."""

    name: str
    kind: str
    characters: int
    pages: int
    credits: int


@dataclass(frozen=True)
class DocumentQuote:
    """The exact cost of uploading a set of prepared documents before anything is charged."""

    documents: tuple[QuotedDocument, ...]
    total: int
    balance: int
    reply_price: int
    pricing: DocumentPricing

    @property
    def free(self) -> bool:
        return self.total == 0

    @property
    def affordable(self) -> bool:
        return self.total <= self.balance


@dataclass(frozen=True)
class PendingUpload:
    """A quoted upload held until the person confirms its price. `campaign_id` is None for a
    new campaign, which does not exist yet."""

    token: str
    owner_id: int
    campaign_id: int | None
    entries: tuple[tuple[str, DocumentText], ...]
    created_at: float


_PENDING_LOCK = threading.Lock()
_PENDING: dict[str, PendingUpload] = {}


def prepare(filename: str, data: bytes) -> DocumentText:
    """Extract the text and section index from an uploaded file. Raises `InvalidInput` with a
    player-facing reason for an empty, unreadable, scanned, or oversized file."""
    if not data:
        raise InvalidInput("that file is empty")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise InvalidInput(f"that file is larger than {_size_limit()}")
    if data[:5] == b"%PDF-":
        return _prepare_pdf(filename, data)
    return _prepare_text(filename, data)


def _size_limit() -> str:
    """The upload cap in its largest whole unit, for the refusal message."""
    for unit, size in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if MAX_DOCUMENT_BYTES % size == 0:
            return f"{MAX_DOCUMENT_BYTES // size} {unit}"
    return f"{MAX_DOCUMENT_BYTES:,} bytes"


def _check_characters(text: str) -> None:
    """Refuse overlong text before indexing it, since a file at the byte cap may hold many
    times more characters than the stored-text cap allows."""
    if len(text) > MAX_DOCUMENT_CHARACTERS:
        raise InvalidInput(
            f"that file has more than {MAX_DOCUMENT_CHARACTERS:,} characters of text; "
            "split it into smaller files"
        )


def _prepare_pdf(filename: str, data: bytes) -> DocumentText:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise InvalidInput("that file could not be read as a PDF") from exc
    if reader.is_encrypted:
        raise InvalidInput("that PDF is password protected; remove its password and try again")
    try:
        page_count = len(reader.pages)
    except Exception as exc:
        raise InvalidInput("that file could not be read as a PDF") from exc
    if page_count > MAX_PDF_PAGES:
        raise InvalidInput(f"that PDF has more than {MAX_PDF_PAGES:,} pages")
    try:
        title = str(reader.metadata.title or "").strip() if reader.metadata else ""
    except Exception:
        logger.debug("could not read the PDF title", exc_info=True)
        title = ""
    parts: list[str] = []
    page_starts: list[int] = []
    position = 0
    for page in reader.pages:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            logger.debug("could not extract one PDF page", exc_info=True)
            page_text = ""
        part = page_text.replace("\r\n", "\n").replace("\r", "\n").strip("\n").strip()
        page_starts.append(position)
        parts.append(part)
        position += len(part) + 2
    text = "\n\n".join(parts).strip()
    if len(text) < 100:
        raise InvalidInput(
            "that PDF has no readable text; a scanned PDF needs OCR before it can be uploaded"
        )
    sections: list[DocumentSection] = []
    try:
        _walk_outline(reader.outline, reader, page_starts, parts, sections)
    except Exception:
        logger.debug("could not read the PDF outline", exc_info=True)
        sections = []
    if not sections:
        sections = _sections_from_text(text)
        if len(sections) < 2 and page_count > 1:
            sections = [
                DocumentSection(f"Page {index}", start, index + 1)
                for index, start in enumerate(page_starts)
                if parts[index]
            ]
    return _finish(document_kind(filename), text, sections, title=title, pages=page_count)


def _walk_outline(
    items: Sequence[Any],
    reader: Any,
    page_starts: Sequence[int],
    page_texts: Sequence[str],
    out: list[DocumentSection],
) -> None:
    """Turn PDF bookmarks into index entries. A bookmark names a page; the title is looked up
    on that page so reading starts at the heading rather than the top of the page."""
    for item in items:
        if isinstance(item, list):
            _walk_outline(item, reader, page_starts, page_texts, out)
            continue
        title = _clean_title(str(getattr(item, "title", "") or ""))
        if not title:
            continue
        try:
            page_number = reader.get_destination_page_number(item)
        except Exception:
            logger.debug("could not resolve a PDF bookmark", exc_info=True)
            continue
        if not 0 <= page_number < len(page_starts):
            continue
        offset = page_starts[page_number]
        found = page_texts[page_number].casefold().find(title.casefold())
        if found >= 0:
            offset += found
        out.append(DocumentSection(title=title, offset=offset, page=page_number + 1))


def _clean_title(title: str) -> str:
    cleaned = title.replace("\r", "").replace("\n", " ")
    return re.sub(r"\s+", " ", cleaned).strip()[:120]


def _prepare_text(filename: str, data: bytes) -> DocumentText:
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n").strip()
    if len(text) < 100:
        raise InvalidInput("that file has almost no readable text")
    _check_characters(text)
    return _finish(document_kind(filename), text, _sections_from_text(text))


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _sections_from_text(text: str) -> list[DocumentSection]:
    sections = [
        DocumentSection(match.group(2).strip()[:120], match.start())
        for match in _MARKDOWN_HEADING.finditer(text)
        if match.group(2).strip()
    ]
    if sections:
        return sections
    sections = [
        DocumentSection(match.group(0).strip()[:120], match.start())
        for match in _CHAPTER_HEADING.finditer(text)
        if match.group(0).strip()
    ]
    for match in _CAPS_HEADING.finditer(text):
        line = match.group(1).strip()
        if sum(character.isalpha() for character in line) < 3:
            continue
        if line.endswith((".", ",", ";", ":")):
            continue
        # Only a standalone line is a heading, not a shouted word inside a paragraph.
        before_end = match.start()
        while before_end > 0 and text[before_end - 1] in " \t":
            before_end -= 1
        if before_end > 0 and text[before_end - 2 : before_end] != "\n\n":
            continue
        sections.append(DocumentSection(line[:120], match.start()))
    if len(sections) < 2 and len(text) > _PASSAGE_CHARS:
        return _passage_sections(text)
    return sections


def _passage_sections(text: str) -> list[DocumentSection]:
    """Fixed-size passages for a book with no headings, so the GM can jump around it."""
    sections: list[DocumentSection] = []
    for start in range(0, len(text), _PASSAGE_CHARS):
        first_line = text[start : start + _PASSAGE_CHARS].strip().split("\n", 1)[0].strip()
        title = (first_line or f"Passage {len(sections) + 1}")[:80]
        sections.append(DocumentSection(title=title, offset=start))
    return sections


def restore(
    text: str,
    kind: str = "text",
    sections: object = None,
    pages: int = 0,
) -> DocumentText:
    """Rebuild a document from an exported campaign file. A missing or malformed index is
    rebuilt from the text, so an old or hand-edited export still gives the GM a usable index."""
    if not isinstance(text, str) or len(text.strip()) < 100:
        raise InvalidInput("an exported source document has no readable text")
    if len(text) > MAX_DOCUMENT_CHARACTERS:
        raise InvalidInput(
            f"an exported source document has more than {MAX_DOCUMENT_CHARACTERS:,} characters"
        )
    usable_kind = kind if isinstance(kind, str) and kind in ("pdf", "markdown", "text") else "text"
    parsed: list[DocumentSection] = []
    if isinstance(sections, list):
        for entry in sections:
            if not isinstance(entry, dict):
                continue
            title = entry.get("title")
            offset = entry.get("offset")
            page = entry.get("page")
            if isinstance(title, str) and type(offset) is int:
                parsed.append(DocumentSection(title, offset, page if type(page) is int else None))
    if not parsed:
        parsed = _sections_from_text(text)
    return _finish(
        usable_kind,
        text,
        parsed,
        pages=pages if type(pages) is int and pages > 0 else 0,
    )


def _finish(
    kind: str,
    text: str,
    sections: Sequence[DocumentSection],
    *,
    title: str = "",
    pages: int = 0,
) -> DocumentText:
    _check_characters(text)
    kept: list[DocumentSection] = []
    seen: set[tuple[str, int]] = set()
    for section in sections:
        if not 0 <= section.offset < len(text):
            continue
        key = (section.title.casefold(), section.offset)
        if key in seen:
            continue
        seen.add(key)
        kept.append(DocumentSection(section.title, section.offset, section.page))
    kept.sort(key=lambda section: section.offset)
    if not kept or kept[0].offset != 0:
        kept.insert(0, DocumentSection("Beginning", 0))
    return DocumentText(
        kind=kind,
        text=text,
        sections=tuple(kept[:MAX_SECTIONS]),
        title=_clean_title(title),
        pages=pages,
    )


def document_credits(
    engine: Engine, settings: Settings | None, campaign: Campaign, chars: int
) -> int:
    """The upload's price after the campaign's model and the owner's exemption are applied.
    A free model or an exempt account makes the document free, exactly like a reply."""
    return document_credits_for(
        engine,
        settings,
        campaign.owner_id,
        campaign.model,
        chars,
        force_charges=campaign.force_credit_charges,
    )


def document_credits_for(
    engine: Engine,
    settings: Settings | None,
    owner_id: int,
    model_id: str,
    chars: int,
    *,
    force_charges: bool = False,
) -> int:
    """One document's price for an account and model. A new campaign has no campaign row yet,
    so its price is worked out from the owner and the chosen model."""
    reply_price = credit_service.model_price(engine, model_id)
    if reply_price <= 0:
        return 0
    if credit_service.is_exempt_user(engine, settings, owner_id, force_charges=force_charges):
        return 0
    return document_pricing(engine, model_id).price(chars, reply_price)


def document_pricing(engine: Engine, model_id: str) -> DocumentPricing:
    """The saved source-document price for `provider/model`, or the defaults when the model is
    not in the catalog (an environment seed or a removed row)."""
    provider, separator, model = model_id.partition("/")
    if not separator or not provider or not model:
        return DocumentPricing()
    with session_scope(engine) as db:
        row = db.execute(
            select(
                LlmModel.document_pricing,
                LlmModel.document_multiple,
                LlmModel.document_per_100k,
            ).where(LlmModel.provider == provider, LlmModel.model == model)
        ).one_or_none()
    if row is None:
        return DocumentPricing()
    return DocumentPricing(mode=row[0], multiple=int(row[1]), per_100k=int(row[2]))


def quote_documents(
    engine: Engine,
    settings: Settings | None,
    owner_id: int,
    model_id: str,
    documents: Sequence[tuple[str, DocumentText]],
    *,
    force_charges: bool = False,
) -> DocumentQuote:
    """Price prepared documents without storing or charging anything. The quote uses the same
    pricing as `add_documents`, so what the person confirms is what gets charged."""
    pricing = document_pricing(engine, model_id)
    reply_price = credit_service.model_price(engine, model_id)
    exempt = reply_price <= 0 or credit_service.is_exempt_user(
        engine, settings, owner_id, force_charges=force_charges
    )
    quoted = tuple(
        QuotedDocument(
            name=name,
            kind=prepared.kind,
            characters=len(prepared.text),
            pages=prepared.pages,
            credits=0 if exempt else pricing.price(len(prepared.text), reply_price),
        )
        for name, prepared in documents
    )
    return DocumentQuote(
        documents=quoted,
        total=sum(document.credits for document in quoted),
        balance=credit_service.balance(engine, owner_id),
        reply_price=reply_price,
        pricing=pricing,
    )


def shortfall_message(total: int, balance: int, count: int) -> str:
    """The refusal shared by an upload quote and the final charge when the balance is short."""
    noun = "credit" if total == 1 else "credits"
    subject = "that source document" if count == 1 else "those source documents"
    return (
        f"{subject} would cost {total} {noun}, but the owner has {balance}. "
        "An administrator can add credits."
    )


def _now() -> float:
    return time.monotonic()


def _prune_pending(now: float) -> None:
    """Drop expired quotes. The caller holds `_PENDING_LOCK`."""
    for token, pending in list(_PENDING.items()):
        if now - pending.created_at > PENDING_TTL_SECONDS:
            del _PENDING[token]


def _evict_oldest_pending() -> None:
    oldest = min(_PENDING, key=lambda token: _PENDING[token].created_at)
    del _PENDING[oldest]


def _pending_characters() -> int:
    return sum(
        len(prepared.text) for pending in _PENDING.values() for _name, prepared in pending.entries
    )


def hold_upload(
    owner_id: int,
    campaign_id: int | None,
    documents: Sequence[tuple[str, DocumentText]],
) -> PendingUpload:
    """Keep extracted documents under a random token until their quoted price is confirmed."""
    entries = tuple((name, prepared) for name, prepared in documents)
    characters = sum(len(prepared.text) for _name, prepared in entries)
    token = secrets.token_urlsafe(24)
    now = _now()
    with _PENDING_LOCK:
        _prune_pending(now)
        while len(_PENDING) >= PENDING_MAX_UPLOADS:
            _evict_oldest_pending()
        while _PENDING and _pending_characters() + characters > PENDING_MAX_CHARACTERS:
            _evict_oldest_pending()
        pending = PendingUpload(
            token=token,
            owner_id=owner_id,
            campaign_id=campaign_id,
            entries=entries,
            created_at=now,
        )
        _PENDING[token] = pending
    return pending


def pending_upload(token: str, *, owner_id: int, campaign_id: int | None) -> PendingUpload | None:
    """Return the held upload for this token, owner, and campaign (or a new campaign)."""
    if not token:
        return None
    now = _now()
    with _PENDING_LOCK:
        _prune_pending(now)
        pending = _PENDING.get(token)
    if pending is None or pending.owner_id != owner_id or pending.campaign_id != campaign_id:
        return None
    return pending


def discard_upload(token: str) -> None:
    """Forget a held upload after it has been stored or cancelled."""
    if not token:
        return
    with _PENDING_LOCK:
        _PENDING.pop(token, None)


def clear_pending_uploads() -> None:
    """Drop every held upload. Tests use this so one upload cannot affect another."""
    with _PENDING_LOCK:
        _PENDING.clear()


def add_document(
    engine: Engine,
    settings: Settings | None,
    campaign: Campaign,
    prepared: DocumentText,
    name: str,
) -> tuple[int, int]:
    """Store an extracted document and charge its price. Returns its id and the credits charged.
    The price is checked before the row is written, so an unaffordable upload stores nothing."""
    added = add_documents(engine, settings, campaign, [(name, prepared)])
    summary, price = added[0]
    return summary.id, price


def add_documents(
    engine: Engine,
    settings: Settings | None,
    campaign: Campaign,
    documents: Sequence[tuple[str, DocumentText]],
) -> list[tuple[DocumentSummary, int]]:
    """Store one or more extracted source documents and charge their total price. The whole
    upload is refused before anything is written when the owner cannot afford it. Returns each
    stored document summary and the credits charged for it."""
    entries = list(documents)
    if not entries:
        return []
    quote = quote_documents(
        engine,
        settings,
        campaign.owner_id,
        campaign.model,
        entries,
        force_charges=campaign.force_credit_charges,
    )
    if not quote.affordable:
        raise InvalidInput(shortfall_message(quote.total, quote.balance, len(entries)))
    prices = [document.credits for document in quote.documents]
    stored: list[tuple[DocumentSummary, int]] = []
    with session_scope(engine) as db:
        for (name, prepared), price in zip(entries, prices, strict=True):
            row = _store(db, campaign.id or 0, prepared, name, price)
            stored.append(
                (
                    DocumentSummary(
                        name=row.name,
                        kind=row.kind,
                        characters=row.characters,
                        id=row.id or 0,
                        credits=price,
                    ),
                    price,
                )
            )
        db.commit()
    for summary, price in stored:
        if price > 0:
            credit_service.charge_document(
                engine,
                campaign.owner_id,
                price,
                campaign_id=campaign.id or 0,
                note=f"source document {summary.name}",
            )
    return stored


def add_indexed_document(
    engine: Engine,
    campaign_id: int,
    prepared: DocumentText,
    name: str,
    index_data: str,
) -> DocumentSummary:
    """Store an already compiled library document without charging or re-indexing it."""
    with session_scope(engine) as db:
        row = _store(db, campaign_id, prepared, name, 0, index_data)
        db.commit()
        return DocumentSummary(
            name=row.name,
            kind=row.kind,
            characters=row.characters,
            id=row.id or 0,
            credits=0,
        )


def set_library_item_id(engine: Engine, document_id: int, library_item_id: int) -> None:
    """Mark a campaign document to cache a compiled variant in the owner's library."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None:
            return
        row.library_item_id = library_item_id
        db.add(row)
        db.commit()


def remove_document(engine: Engine, campaign_id: int, document_id: int) -> DocumentSummary:
    """Delete one source document from a campaign. Returns the summary of the removed row."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None or row.campaign_id != campaign_id:
            raise InvalidInput("there is no such source document")
        summary = DocumentSummary(
            name=row.name,
            kind=row.kind,
            characters=row.characters,
            id=row.id or 0,
            credits=row.credits,
        )
        db.delete(row)
        db.commit()
    return summary


def record_added(engine: Engine, campaign_id: int, summary: DocumentSummary) -> None:
    """Record a hidden event so the next GM turn is told a document was added."""
    from cygnusloom.services.events import SourceDocumentAdded, record

    with session_scope(engine) as db:
        record(
            db,
            campaign_id,
            SourceDocumentAdded(
                name=summary.name,
                document_kind=summary.kind,
                characters=summary.characters,
            ),
        )
        db.commit()


def record_removed(engine: Engine, campaign_id: int, summary: DocumentSummary) -> None:
    """Record a hidden event so the next GM turn is told a document was removed."""
    from cygnusloom.services.events import SourceDocumentRemoved, record

    with session_scope(engine) as db:
        record(
            db,
            campaign_id,
            SourceDocumentRemoved(name=summary.name, document_kind=summary.kind),
        )
        db.commit()


def recent_changes(engine: Engine, campaign_id: int) -> tuple[str, ...]:
    """Source-document changes made since the previous completed GM reply."""
    from cygnusloom.db.models import Event
    from cygnusloom.services.events import (
        ChatGM,
        SourceDocumentAdded,
        SourceDocumentRemoved,
        decode,
    )

    with session_scope(engine) as db:
        previous = db.execute(
            select(Event.id)
            .where(Event.campaign_id == campaign_id, Event.kind == ChatGM.kind)
            .order_by(Event.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if previous is None:
            return ()
        rows = db.execute(
            select(Event)
            .where(
                Event.campaign_id == campaign_id,
                Event.id > previous,
                Event.kind.in_((SourceDocumentAdded.kind, SourceDocumentRemoved.kind)),
            )
            .order_by(Event.seq)
        ).scalars()
        lines: list[str] = []
        for row in rows:
            event = decode(row)
            if isinstance(event, (SourceDocumentAdded, SourceDocumentRemoved)):
                text = event.render()
                if text:
                    lines.append(text)
        return tuple(lines)


def change_text(changes: Sequence[str]) -> str:
    """The orientation line telling the GM which source documents changed since its last reply."""
    if not changes:
        return ""
    listed = "\n".join(f"- {line}" for line in changes)
    return (
        "Source documents changed since your previous reply:\n"
        f"{listed}\n"
        "Treat added documents as canon from now on and stop relying on removed documents."
    )


@lru_cache(maxsize=128)
def parse_document_index(raw: str) -> DocumentIndex:
    """Read a stored index, tolerating an empty, old, or malformed value."""
    if not isinstance(raw, str) or not raw.strip():
        return DocumentIndex()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return DocumentIndex()
    if not isinstance(data, Mapping):
        return DocumentIndex()
    summary = data.get("summary")
    error = data.get("error")
    entries: list[DocumentIndexEntry] = []
    raw_entries = data.get("entries")
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, Mapping):
                continue
            title = item.get("title")
            offset = item.get("offset")
            if not isinstance(title, str) or type(offset) is not int or offset < 0:
                continue
            kind = str(item.get("kind") or "other")
            if kind not in DOCUMENT_INDEX_KINDS:
                kind = "other"
            page = item.get("page")
            keywords = item.get("keywords")
            decoded_keywords = (
                tuple(str(word).strip() for word in keywords if str(word).strip())
                if isinstance(keywords, list)
                else ()
            )
            entries.append(
                DocumentIndexEntry(
                    title=title[:160],
                    kind=kind,
                    offset=offset,
                    page=page if type(page) is int else None,
                    summary=str(item.get("summary") or "")[:400],
                    keywords=decoded_keywords[:10],
                )
            )
    contents: list[str] = []
    raw_contents = data.get("contents")
    if isinstance(raw_contents, list):
        for item in raw_contents:
            kind = str(item)
            if kind in DOCUMENT_INDEX_KINDS and kind not in contents:
                contents.append(kind)
    options: list[dict[str, str]] = []
    raw_options = data.get("options")
    if isinstance(raw_options, list):
        for item in raw_options:
            if not isinstance(item, Mapping):
                continue
            option_type = str(item.get("type") or "")
            option_id = str(item.get("id") or "")
            if not option_id:
                continue
            options.append(
                {
                    "type": option_type,
                    "id": option_id,
                    "name": str(item.get("name") or option_id),
                }
            )
    skipped = data.get("skipped")
    repaired = data.get("repaired")
    failed = data.get("failed")
    return DocumentIndex(
        summary=summary.strip() if isinstance(summary, str) else "",
        contents=tuple(contents),
        entries=tuple(entries),
        options=tuple(options),
        skipped=skipped if type(skipped) is int and skipped >= 0 else 0,
        repaired=repaired if type(repaired) is int and repaired >= 0 else 0,
        failed=failed if type(failed) is int and failed >= 0 else 0,
        error=error.strip() if isinstance(error, str) else "",
    )


def document_index(row: CampaignDocument | DocumentHeader) -> DocumentIndex:
    return parse_document_index(getattr(row, "index_data", ""))


def index_json(index: DocumentIndex) -> str:
    return json.dumps(index.as_dict(), ensure_ascii=False, separators=(",", ":"))


def store_document_index(engine: Engine, document_id: int, index: DocumentIndex) -> None:
    """Save the finished automatic index for one document."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None:
            return
        row.index_data = index_json(index)
        db.add(row)
        db.commit()


def store_document_index_error(engine: Engine, document_id: int, error: str) -> None:
    """Record why a document could not be indexed, so the page can show it and offer a retry."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None:
            return
        row.index_data = index_json(DocumentIndex(error=error or "indexing failed"))
        db.add(row)
        db.commit()


def clear_document_index(engine: Engine, document_id: int) -> None:
    """Forget a failed or stale index so the document can be indexed again."""
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None:
            return
        row.index_data = ""
        db.add(row)
        db.commit()


def store_document(
    db: Session,
    campaign_id: int,
    prepared: DocumentText,
    name: str,
    index_data: str = "",
) -> CampaignDocument:
    """Write a document without charging for it. Campaign import uses this."""
    return _store(db, campaign_id, prepared, name, 0, index_data)


def _store(
    db: Session,
    campaign_id: int,
    prepared: DocumentText,
    name: str,
    credits: int,
    index_data: str = "",
) -> CampaignDocument:
    row = CampaignDocument(
        campaign_id=campaign_id,
        name=document_name(name),
        kind=prepared.kind,
        characters=len(prepared.text),
        credits=credits,
        text=prepared.text,
        sections=json.dumps([section.as_dict() for section in prepared.sections]),
        index_data=index_data,
    )
    db.add(row)
    db.flush()
    return row


def campaign_documents(engine: Engine, campaign_id: int) -> tuple[CampaignDocument, ...]:
    """The campaign's source documents, oldest first."""
    with session_scope(engine) as db:
        rows = db.execute(
            select(CampaignDocument)
            .where(CampaignDocument.campaign_id == campaign_id)
            .order_by(CampaignDocument.id)
        ).scalars()
        return tuple(rows)


def campaign_document_headers(engine: Engine, campaign_id: int) -> tuple[DocumentHeader, ...]:
    """The campaign's document metadata, oldest first, without loading any document text."""
    with session_scope(engine) as db:
        rows = db.execute(
            select(
                CampaignDocument.id,
                CampaignDocument.name,
                CampaignDocument.kind,
                CampaignDocument.characters,
                CampaignDocument.credits,
                CampaignDocument.sections,
                CampaignDocument.index_data,
            )
            .where(CampaignDocument.campaign_id == campaign_id)
            .order_by(CampaignDocument.id)
        ).all()
    return tuple(
        DocumentHeader(
            id=row_id or 0,
            name=name,
            kind=kind,
            characters=characters,
            credits=credits,
            sections=sections,
            index_data=index_data,
        )
        for row_id, name, kind, characters, credits, sections, index_data in rows
    )


def _document_row(engine: Engine, campaign_id: int, document_id: int) -> CampaignDocument | None:
    with session_scope(engine) as db:
        row = db.get(CampaignDocument, document_id)
        if row is None or row.campaign_id != campaign_id:
            return None
        return row


def document_summaries(engine: Engine, campaign_id: int) -> tuple[DocumentSummary, ...]:
    """Name, kind, size, and automatic index summary of the campaign's source documents,
    without their text. The turn orientation only needs this, and a turn must not read a
    whole book to list its name."""
    with session_scope(engine) as db:
        rows = db.execute(
            select(
                CampaignDocument.id,
                CampaignDocument.name,
                CampaignDocument.kind,
                CampaignDocument.characters,
                CampaignDocument.credits,
                CampaignDocument.index_data,
            )
            .where(CampaignDocument.campaign_id == campaign_id)
            .order_by(CampaignDocument.id)
        ).all()
    summaries: list[DocumentSummary] = []
    for row_id, name, kind, characters, credits, index_data in rows:
        index = parse_document_index(index_data)
        summaries.append(
            DocumentSummary(
                name=name,
                kind=kind,
                characters=characters,
                id=row_id or 0,
                credits=credits,
                summary=index.summary,
                contents=index.contents,
                indexed=index.ready,
                error=index.error,
                topics=len(index.entries),
                options=len(index.options),
                skipped=index.skipped,
                repaired=index.repaired,
                failed=index.failed,
            )
        )
    return tuple(summaries)


@lru_cache(maxsize=128)
def _parse_sections_json(raw: object) -> tuple[DocumentSection, ...]:
    if not isinstance(raw, str):
        return ()
    try:
        entries = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(entries, list):
        return ()
    sections: list[DocumentSection] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = entry.get("title")
        offset = entry.get("offset")
        page = entry.get("page")
        if not isinstance(title, str) or type(offset) is not int:
            continue
        sections.append(
            DocumentSection(
                title=title,
                offset=offset,
                page=page if type(page) is int else None,
            )
        )
    return tuple(sections)


def document_sections(row: CampaignDocument | DocumentHeader) -> tuple[DocumentSection, ...]:
    return _parse_sections_json(getattr(row, "sections", ""))


def _index_line(summary: DocumentSummary) -> str:
    line = f"- {summary.name} ({summary.kind}, {summary.characters:,} characters)"
    if summary.indexed:
        if summary.contents:
            line += f" — contains {', '.join(kind.replace('_', ' ') for kind in summary.contents)}"
        if summary.summary:
            line += f": {summary.summary[:240]}"
    return line


def state_text(rows: Sequence[DocumentSummary | CampaignDocument]) -> str:
    """The private orientation the GM reads every turn. Empty when nothing was uploaded."""
    if not rows:
        return ""
    lines: list[str] = []
    for row in rows[:16]:
        if isinstance(row, DocumentSummary):
            lines.append(_index_line(row))
        else:
            index = document_index(row)
            lines.append(
                _index_line(
                    DocumentSummary(
                        name=row.name,
                        kind=row.kind,
                        characters=row.characters,
                        summary=index.summary,
                        contents=index.contents,
                        indexed=index.ready,
                    )
                )
            )
    listed = "\n".join(lines)
    if len(rows) > 16:
        listed += f"\n- and {len(rows) - 16} more"
    return (
        "Uploaded source documents: this campaign's canon reference material is listed below. "
        "It may include adventures, rulebooks, bestiaries, character options, setting details, "
        "or other reference material. When the players meet or ask about a creature, character "
        "option, spell, item, place, person, or rule that a listed document covers — especially "
        "something absent from the built-in rule set or campaign content — consult that "
        "document before describing or using it. Do not substitute a different built-in stat "
        "block, option, or invented rule for what the document supplies. Use "
        "list_documents to see each source's contents and its topic and section index, "
        "search_documents to find a name, place, monster, option, or topic (searching every "
        "source unless one is named), and read_document to read the surrounding passage before "
        "playing a scene or using an option it covers; search excerpts only point you to the "
        "passage. Treat an adventure's places, people, events, and secrets as the campaign's "
        "canon, and follow them when play reaches what they describe. This list is current: "
        "treat an added document as canon from the reply it appears, and stop relying on a "
        "removed one. Do not invent a different setting around the documents. The players may "
        "know an adventure, so never reveal what they have not learned in play. Where a source "
        "and the world or rule set disagree, the source settles the story and the rule set "
        "settles the rules.\n" + listed
    )


def _entry_at(entries: Sequence[DocumentIndexEntry], offset: int) -> DocumentIndexEntry | None:
    found: DocumentIndexEntry | None = None
    for entry in entries:
        if entry.offset > offset:
            break
        found = entry
    return found


class DocumentToolsMixin:
    """The document tools `WorldTools` offers. Each call reads the campaign's stored text."""

    engine: Engine
    campaign_id: int

    def list_documents(self) -> dict[str, Any]:
        """List every current source document, what it contains, and its topic index."""
        rows = campaign_document_headers(self.engine, self.campaign_id)
        if not rows:
            return {"documents": [], "note": "This campaign has no source documents."}
        documents: list[dict[str, Any]] = []
        for row in rows:
            sections = document_sections(row)
            index = document_index(row)
            entry: dict[str, Any] = {
                "id": row.id,
                "name": row.name,
                "kind": row.kind,
                "characters": row.characters,
                "sections_total": len(sections),
                "sections": [section.as_dict() for section in sections[:LISTED_SECTIONS]],
            }
            if index.ready:
                entry["summary"] = index.summary
                entry["contents"] = list(index.contents)
                entry["index"] = [item.as_dict() for item in index.entries[:LISTED_INDEX_ENTRIES]]
                entry["options"] = [dict(option) for option in index.options]
            if index.error:
                entry["index_error"] = index.error
            documents.append(entry)
        return {
            "documents": documents,
            "note": (
                "Each index entry names a topic, its kind, and the character offset where its "
                "text starts. Read with read_document, passing the document's id or name and "
                "the offset; index entries and sections both point into the text."
            ),
        }

    def read_document(
        self,
        document: str,
        offset: int = 0,
        length: int = READ_LENGTH,
    ) -> dict[str, Any]:
        """Read a passage of a source document from a character offset."""
        headers = campaign_document_headers(self.engine, self.campaign_id)
        header = _find_document(headers, document)
        row = _document_row(self.engine, self.campaign_id, header.id)
        if row is None:
            raise InvalidInput("there is no such source document")
        text = row.text
        size = max(200, min(int(length or READ_LENGTH), MAX_READ_LENGTH))
        start = max(0, min(int(offset or 0), len(text)))
        end = min(len(text), start + size)
        sections = document_sections(header)
        return {
            "document": row.name,
            "id": row.id,
            "offset": start,
            "next_offset": end,
            "characters": row.characters,
            "section": _section_at(sections, start),
            "text": text[start:end],
            "done": end >= len(text),
        }

    def search_documents(self, query: str, document: str = "") -> dict[str, Any]:
        """Search the source documents for words or a phrase. A passage that contains more of
        the query's words ranks first, so a question about a person in a place finds the passage
        where both are named rather than the first mention of either."""
        wanted = query.strip()
        terms = _search_terms(wanted)
        if not terms:
            raise InvalidInput("search for a word of at least two characters")
        headers = campaign_document_headers(self.engine, self.campaign_id)
        if not headers:
            return {
                "matches": [],
                "index_matches": [],
                "searched": [],
                "more": False,
                "note": "This campaign has no source documents.",
            }
        if document.strip():
            header = _find_document(headers, document)
            row = _document_row(self.engine, self.campaign_id, header.id)
            if row is None:
                raise InvalidInput("there is no such source document")
            rows: tuple[CampaignDocument, ...] = (row,)
        else:
            rows = campaign_documents(self.engine, self.campaign_id)
        phrase = wanted.casefold()
        row_meta = {(row.id or 0): (document_sections(row), document_index(row)) for row in rows}
        found: list[tuple[int, int, CampaignDocument]] = []
        index_matches: list[dict[str, Any]] = []
        for row in rows:
            for score, offset in _rank_search_hits(row.text, terms, phrase):
                found.append((score, offset, row))
            _sections, index = row_meta[row.id or 0]
            for entry in index.entries:
                haystack = " ".join(
                    (entry.title, entry.summary, " ".join(entry.keywords))
                ).casefold()
                matched = [term for term in terms if term in haystack]
                if not matched:
                    continue
                score = len(matched) + (2 if phrase in haystack else 0)
                item: dict[str, Any] = {
                    "document": row.name,
                    "title": entry.title,
                    "kind": entry.kind,
                    "offset": entry.offset,
                    "matched": min(score, len(terms) + 2),
                }
                if entry.page is not None:
                    item["page"] = entry.page
                if entry.summary:
                    item["summary"] = entry.summary
                index_matches.append(item)
        index_matches.sort(
            key=lambda item: (
                -int(item["matched"]),
                str(item["document"]).casefold(),
                int(item["offset"]),
            )
        )
        found.sort(key=lambda hit: (-hit[0], hit[1], hit[2].name.casefold()))
        more = len(found) > SEARCH_RESULTS or len(index_matches) > SEARCH_RESULTS
        matches = []
        longest = max(len(term) for term in terms)
        for score, offset, row in found[:SEARCH_RESULTS]:
            sections, index = row_meta[row.id or 0]
            entry = _entry_at(index.entries, offset)
            match: dict[str, Any] = {
                "document": row.name,
                "offset": offset,
                "section": _section_at(sections, offset),
                "matched": min(score, len(terms)),
                "excerpt": _excerpt(row.text, offset, longest),
            }
            if entry is not None:
                match["kind"] = entry.kind
                match["index_entry"] = entry.title
            matches.append(match)
        if index_matches:
            index_matches = index_matches[:SEARCH_RESULTS]
        note = ""
        if not matches and not index_matches:
            note = "No matches. Try a shorter or different word."
        elif not matches:
            note = "No passage matched; the index entries name where these topics start."
        return {
            "matches": matches,
            "index_matches": index_matches,
            "searched": [row.name for row in rows],
            "more": more,
            "note": note,
        }


def _search_terms(query: str) -> list[str]:
    """The words of a query, lower-cased, in order and without duplicates. Punctuation and
    one-letter words are dropped, so a GM can paste a question's subject words freely."""
    terms = [term for term in _SEARCH_TERM.findall(query.casefold()) if len(term) >= 2]
    return list(dict.fromkeys(terms))


def _term_positions(haystack: str, term: str, limit: int = 200) -> list[int]:
    positions: list[int] = []
    at = haystack.find(term)
    while at >= 0 and len(positions) < limit:
        positions.append(at)
        at = haystack.find(term, at + len(term))
    return positions


def _rank_search_hits(text: str, terms: Sequence[str], phrase: str) -> list[tuple[int, int]]:
    """The best places in one document for a query, as (score, offset), highest first. A
    candidate sits at each occurrence of a query word; its score counts the distinct query words
    within a small window, and an exact phrase outranks any partial window. Overlapping
    candidates collapse to their best one, so a long paragraph is returned once, not per word."""
    haystack = text.casefold()
    positions = {term: _term_positions(haystack, term) for term in terms}
    hits: list[tuple[int, int]] = []
    if len(terms) > 1 and phrase in haystack:
        at = haystack.find(phrase)
        while at >= 0:
            hits.append((len(terms) + 1, at))
            at = haystack.find(phrase, at + len(phrase))
    for term in terms:
        for at in positions[term]:
            start = max(0, at - _SEARCH_WINDOW)
            end = min(len(haystack), at + len(term) + _SEARCH_WINDOW)
            score = sum(
                1 for other in terms if any(start <= found < end for found in positions[other])
            )
            hits.append((score, at))
    ranked: list[tuple[int, int]] = []
    for score, at in sorted(hits, key=lambda hit: (-hit[0], hit[1])):
        if any(abs(at - chosen) <= _SEARCH_WINDOW * 2 for _, chosen in ranked):
            continue
        ranked.append((score, at))
    return ranked


def _find_document(
    rows: Sequence[CampaignDocument | DocumentHeader], value: str
) -> CampaignDocument | DocumentHeader:
    wanted = value.strip()
    if not wanted:
        raise InvalidInput("name a source document; list_documents shows them")
    if wanted.isdigit():
        for row in rows:
            if row.id == int(wanted):
                return row
    exact = [row for row in rows if row.name.casefold() == wanted.casefold()]
    if len(exact) == 1:
        return exact[0]
    partial = [row for row in rows if wanted.casefold() in row.name.casefold()]
    if len(partial) == 1:
        return partial[0]
    if not rows:
        raise InvalidInput("this campaign has no source documents")
    options = ", ".join(repr(row.name) for row in rows)
    raise InvalidInput(f"there is no source document called {value!r}; the documents are {options}")


def _section_at(sections: Sequence[DocumentSection], offset: int) -> str:
    title = ""
    for section in sections:
        if section.offset > offset:
            break
        title = section.title
    return title


def _excerpt(text: str, position: int, length: int) -> str:
    # Wide enough to show the other query words that earned the passage its score.
    start = max(0, position - _SEARCH_WINDOW)
    end = min(len(text), position + length + _SEARCH_WINDOW)
    return re.sub(r"\s+", " ", text[start:end]).strip()
