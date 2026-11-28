from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlmodel import Session


class NotFound(Exception):
    """The requested item does not exist or is not visible to the caller."""


class Conflict(Exception):
    """The request conflicts with existing state, such as a duplicate account."""


class InvalidInput(Exception):
    """A submitted value failed validation. The message is safe to show the user."""


class ReactionChoice(Exception):
    """A player-controlled character is about to spend a reaction. The engine asks that player
    whether to use it or keep it; nothing is spent until the answer arrives. This is an engine
    signal, not an error: the tool layer turns it into the player's prompt."""

    def __init__(self, character: str, cause: str, resource: str = "reaction") -> None:
        self.character = character
        self.cause = cause
        self.resource = resource
        super().__init__(f"{character} can spend their {resource} on {cause or 'this action'}")


def whole_number(value: object, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise InvalidInput(f"{label} must be a whole number from {low} to {high}")
    return value


def bounded_text(value: object, label: str, limit: int) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > limit:
        raise InvalidInput(f"{label} must be 1 to {limit} characters")
    return text


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as db:
        yield db
