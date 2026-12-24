"""Compile library document variants in the background, like campaign document indexing."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import Engine

from cygnusloom.content.library import ContentLibrary
from cygnusloom.llm.base import LLMError, Provider
from cygnusloom.services import library_documents, user_library
from cygnusloom.services.common import InvalidInput

logger = logging.getLogger(__name__)
MAX_ERROR_CHARS = 600


def _is_locked(exc: Exception) -> bool:
    return "database is locked" in str(exc).casefold()


@dataclass
class LibraryCompileJob:
    user_id: int
    item_id: int
    variant_id: int
    name: str
    rule_set_id: str
    status: str = "queued"
    stage: str = "Waiting to start"
    progress: float | None = None
    detail: str = ""
    options: int = 0
    topics: int = 0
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
                "item_id": self.item_id,
                "variant_id": self.variant_id,
                "name": self.name,
                "rule_set_id": self.rule_set_id,
                "status": self.status,
                "stage": self.stage,
                "progress": self.progress,
                "detail": self.detail,
                "options": self.options,
                "topics": self.topics,
                "error": self.error,
            }

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        engine: Engine,
        base_library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
    ) -> None:
        if self._task is not None:
            return
        self._task = loop.create_task(
            self._run(engine, base_library, providers),
            name=f"library-compile-{self.variant_id}",
        )

    async def _run(
        self,
        engine: Engine,
        base_library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
    ) -> None:
        self._set(status="working", stage="Reading the document", progress=0.0, error="")
        user_library.mark_variant_working(engine, self.variant_id)

        def report(stage: str, fraction: float | None, detail: str) -> None:
            if fraction is not None:
                fraction = max(0.0, min(1.0, fraction))
            self._set(stage=stage, progress=fraction, detail=detail)

        try:
            result = None
            for attempt in range(3):
                try:
                    result = await library_documents.compile_library_variant(
                        engine,
                        base_library,
                        providers,
                        self.user_id,
                        self.item_id,
                        self.variant_id,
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
            self._fail(engine, "Compilation was interrupted.")
            raise
        except (InvalidInput, LLMError) as exc:
            self._fail(engine, (str(exc) or "compilation failed")[:MAX_ERROR_CHARS])
        except Exception:
            logger.exception(
                "library document %s variant %s failed to compile",
                self.item_id,
                self.variant_id,
            )
            self._fail(engine, "an unexpected error stopped compilation")
        else:
            self._set(
                status="done",
                stage="Compiled",
                progress=1.0,
                detail="",
                options=len(result.index.options),
                topics=len(result.index.entries),
            )

    def _fail(self, engine: Engine, message: str) -> None:
        self._set(status="failed", stage="Could not compile", progress=None, error=message)
        try:
            user_library.store_variant_error(engine, self.variant_id, message)
        except Exception:
            logger.exception("could not save compile error for variant %s", self.variant_id)


class LibraryJobRegistry:
    """The current compile job of each library variant."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[int, LibraryCompileJob] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def start(
        self,
        engine: Engine,
        base_library: ContentLibrary,
        providers: Callable[[str], tuple[Provider, str]],
        user_id: int,
        item_id: int,
        variant_id: int,
        name: str,
        rule_set_id: str,
    ) -> LibraryCompileJob | None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        with self._lock:
            current = self._jobs.get(variant_id)
            if current is not None and not current.done:
                return current
            loop = running or self._loop
            if loop is None or loop.is_closed():
                return None
            job = LibraryCompileJob(
                user_id=user_id,
                item_id=item_id,
                variant_id=variant_id,
                name=name,
                rule_set_id=rule_set_id,
            )
            self._jobs[variant_id] = job
        if running is loop:
            job.start(loop, engine, base_library, providers)
        else:
            loop.call_soon_threadsafe(job.start, loop, engine, base_library, providers)
        return job

    def snapshot(self, variant_id: int) -> dict[str, object] | None:
        with self._lock:
            job = self._jobs.get(variant_id)
        return job.snapshot() if job is not None else None

    def active(self, user_id: int) -> bool:
        with self._lock:
            jobs = list(self._jobs.values())
        return any(
            job.user_id == user_id and job.status in ("queued", "working") for job in jobs
        )
