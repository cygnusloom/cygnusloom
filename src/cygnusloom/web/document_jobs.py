"""Index uploaded source documents in the background.

Every uploaded document is glanced over automatically: the model summarizes it, builds a topic
index, and extracts its playable character options. That work makes several model calls and can
take minutes for a full rulebook, so it runs as an asyncio task on the app's event loop rather
than inside the upload response. The registry is per app process, like the turn jobs: the stored
index on the document row is the durable result, and a page in another worker still shows the
finished index after a reload.

Jobs share the app's provider factory so a real provider's HTTP client stays on the one event
loop. Status snapshots are guarded by a small lock because a synchronous page render or status
route can read them from a worker thread.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import Engine

from cygnusloom.content.library import ContentLibrary
from cygnusloom.db.models import Campaign
from cygnusloom.llm.base import LLMError, Provider
from cygnusloom.services import document_options as document_options_service
from cygnusloom.services import documents as documents_service
from cygnusloom.services.common import InvalidInput

logger = logging.getLogger(__name__)

MAX_ERROR_CHARS = 600


def _is_locked(exc: Exception) -> bool:
    """Whether an error is SQLite's transient database lock, which a short wait clears."""
    return "database is locked" in str(exc).casefold()


@dataclass
class DocumentJob:
    """One document's automatic index and option extraction."""

    campaign_id: int
    document_id: int
    name: str
    status: str = "queued"
    stage: str = "Waiting to start"
    progress: float | None = None
    detail: str = ""
    added: int = 0
    skipped: int = 0
    repaired: int = 0
    failed: int = 0
    topics: int = 0
    options: int = 0
    error: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def done(self) -> bool:
        with self._lock:
            return self.status in ("done", "failed")

    def _set(self, **values: object) -> None:
        with self._lock:
            for key, value in values.items():
                setattr(self, key, value)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "document_id": self.document_id,
                "name": self.name,
                "status": self.status,
                "stage": self.stage,
                "progress": self.progress,
                "detail": self.detail,
                "added": self.added,
                "skipped": self.skipped,
                "repaired": self.repaired,
                "failed": self.failed,
                "topics": self.topics,
                "options": self.options,
                "error": self.error,
            }

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        engine: Engine,
        library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
        campaign: Campaign,
    ) -> None:
        """Create the job's task on the app's event loop. Must run on that loop's thread."""
        if self._task is not None:
            return
        self._task = loop.create_task(
            self._run(engine, library, providers, campaign),
            name=f"document-index-{self.document_id}",
        )

    async def _run(
        self,
        engine: Engine,
        library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
        campaign: Campaign,
    ) -> None:
        self._set(
            status="working",
            stage="Reading the document",
            progress=0.0,
            detail="",
            error="",
        )

        def report(stage: str, fraction: float | None, detail: str) -> None:
            if fraction is not None:
                fraction = max(0.0, min(1.0, fraction))
            self._set(stage=stage, progress=fraction, detail=detail)

        try:
            result = None
            for attempt in range(3):
                try:
                    result = await document_options_service.index_document(
                        engine,
                        library,
                        providers,
                        campaign,
                        self.document_id,
                        progress=report,
                    )
                    break
                except Exception as exc:
                    if attempt >= 2 or not _is_locked(exc):
                        raise
                    self._set(stage="Reading the document", detail="Waiting for the database")
                    await asyncio.sleep(0.2 * (attempt + 1))
            assert result is not None
        except asyncio.CancelledError:
            self._set(status="failed", stage="Stopped", error="Indexing was interrupted.")
            raise
        except (InvalidInput, LLMError) as exc:
            message = (str(exc) or "indexing failed")[:MAX_ERROR_CHARS]
            self._fail(engine, message)
        except Exception:
            logger.exception(
                "automatic indexing of document %s in campaign %s failed",
                self.document_id,
                self.campaign_id,
            )
            self._fail(engine, "an unexpected error stopped indexing")
        else:
            self._set(
                status="done",
                stage="Indexed",
                progress=1.0,
                detail="",
                added=len(result.added),
                skipped=result.skipped,
                repaired=len(result.repaired),
                failed=len(result.failed),
                topics=len(result.index.entries),
                options=len(result.index.options),
            )
            try:
                from cygnusloom.services import library_documents

                library_documents.cache_campaign_document(
                    engine, library, campaign, self.document_id, result
                )
            except Exception:
                logger.exception(
                    "could not save document %s to the owner's library", self.document_id
                )

    def _fail(self, engine: Engine, message: str) -> None:
        self._set(status="failed", stage="Could not index", progress=None, error=message)
        try:
            documents_service.store_document_index_error(engine, self.document_id, message)
        except Exception:
            logger.exception("could not save the indexing error for document %s", self.document_id)


class DocumentJobRegistry:
    """The current indexing job of each source document, at most one per document."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[int, DocumentJob] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the app's event loop so worker-thread renders can schedule jobs on it."""
        with self._lock:
            self._loop = loop

    def start(
        self,
        engine: Engine,
        library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
        campaign: Campaign,
        document_id: int,
        name: str,
    ) -> DocumentJob | None:
        """Start indexing the document unless it is already running; return its job."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        with self._lock:
            current = self._jobs.get(document_id)
            if current is not None and not current.done:
                return current
            loop = running or self._loop
            if loop is None or loop.is_closed():
                return None
            job = DocumentJob(
                campaign_id=campaign.id or 0,
                document_id=document_id,
                name=name,
            )
            self._jobs[document_id] = job
        if running is loop:
            job.start(loop, engine, library, providers, campaign)
        else:
            loop.call_soon_threadsafe(job.start, loop, engine, library, providers, campaign)
        return job

    def ensure_many(
        self,
        engine: Engine,
        library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
        campaign: Campaign,
        documents: list[tuple[int, str, bool, str]],
    ) -> None:
        """Start missing indexes: tuples of (document_id, name, indexed, error)."""
        for document_id, name, indexed, error in documents:
            if not document_id or indexed or error:
                continue
            self.start(engine, library, providers, campaign, document_id, name)

    def snapshot(self, document_id: int) -> dict[str, object] | None:
        with self._lock:
            job = self._jobs.get(document_id)
        return job.snapshot() if job is not None else None

    def active(self, campaign_id: int) -> bool:
        with self._lock:
            jobs = list(self._jobs.values())
        return any(
            job.campaign_id == campaign_id and job.status in ("queued", "working") for job in jobs
        )
