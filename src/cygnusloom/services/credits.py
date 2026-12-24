"""Credits for AI GM replies, measured token usage, and the append-only balance ledger.

A campaign owner pays a flat price per completed AI GM reply, set on the model
(`LlmModel.credits_per_turn`). An uploaded adventure source is charged once, at the model's
configured document price (`LlmModel.document_pricing`; see `services/documents.py`).
Administrators, the single-player account, and members of the
fixed `cygnusloom-credit-exempt` role are exempt unless a debug campaign forces charges. Payment
is not handled here; an administrator grants credits.

Every model call is measured. When the provider reports exact usage it is stored as is; otherwise
the meter estimates from the text so the system still works with providers that omit usage. The
stored per-reply totals are what an administrator reads to choose a model's turn price.
"""

from __future__ import annotations

import logging
import math
import time as clock
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any

from sqlalchemy import Engine, case, func, select, update
from sqlmodel import Session

from cygnusloom.auth.claims import has_admin_role
from cygnusloom.config import DEFAULT_ADMIN_VALUES, Settings
from cygnusloom.db.models import Campaign, CreditEntry, LlmModel, LlmUsage, User, utcnow
from cygnusloom.llm.base import ChatReply, Provider, TextDelta
from cygnusloom.services.accounts import user_roles
from cygnusloom.services.common import InvalidInput, NotFound, session_scope
from cygnusloom.services.state import estimate_tokens

TURN_REASON = "turn"
REFUND_REASON = "refund"
ADMIN_REASON = "admin"
DEBUG_REASON = "debug"
DOCUMENT_REASON = "document"
DOCUMENT_SCAN_REASON = "document_scan"
MAX_BALANCE = 1_000_000_000
MAX_TURN_PRICE = 1_000_000
# Fixed by the bundled Authentik blueprint, unlike the configurable administrator roles.
CREDIT_EXEMPT_ROLE = "cygnusloom-credit-exempt"

logger = logging.getLogger(__name__)


def validate_credits(value: int, *, label: str = "credits") -> int:
    """A whole, non-negative credit amount that fits the database and the UI."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_BALANCE:
        raise InvalidInput(f"{label} must be a whole number from 0 to {MAX_BALANCE}")
    return value


def validate_turn_price(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TURN_PRICE:
        raise InvalidInput(f"credits per turn must be a whole number from 0 to {MAX_TURN_PRICE}")
    return value


def model_price(engine: Engine, model_id: str) -> int:
    """The flat price of one completed AI GM reply with `provider/model`, or 0 when unset."""
    provider, separator, model = model_id.partition("/")
    if not separator or not provider or not model:
        return 0
    with session_scope(engine) as db:
        price = db.execute(
            select(LlmModel.credits_per_turn).where(
                LlmModel.provider == provider, LlmModel.model == model
            )
        ).scalar_one_or_none()
    return int(price or 0)


def balance(engine: Engine, user_id: int) -> int:
    with session_scope(engine) as db:
        value = db.execute(
            select(User.credit_balance).where(User.id == user_id)
        ).scalar_one_or_none()
    return int(value or 0)


def _admin_values(settings: Settings | None) -> tuple[str, ...]:
    return settings.oidc_admin_values if settings is not None else DEFAULT_ADMIN_VALUES


def _has_credit_exempt_role(roles: Iterable[str]) -> bool:
    wanted = CREDIT_EXEMPT_ROLE.casefold()
    return any(role.casefold() == wanted for role in roles)


def is_exempt_user(
    engine: Engine, settings: Settings | None, user_id: int, *, force_charges: bool = False
) -> bool:
    """Whether an account is never charged. Administrators, single-player accounts, and
    accounts in the credit-exempt role are exempt; `force_charges` overrides that so a debug
    campaign can test the paid flow with an exempt account."""
    if force_charges:
        return False
    if settings is not None and settings.single_player:
        return True
    with session_scope(engine) as db:
        user = db.get(User, user_id)
        if user is None:
            return False
        roles = user_roles(user)
        return has_admin_role(roles, _admin_values(settings)) or _has_credit_exempt_role(roles)


def is_exempt(engine: Engine, settings: Settings | None, campaign: Campaign) -> bool:
    """Administrators, single-player accounts, and accounts in the credit-exempt role are not
    charged. The role is read from the campaign owner, who pays for every reply, so joining
    someone else's campaign does not exempt it. A debug campaign can force charges so the flow
    can be tested with an exempt account."""
    return is_exempt_user(
        engine, settings, campaign.owner_id, force_charges=campaign.force_credit_charges
    )


def can_afford(engine: Engine, settings: Settings | None, campaign: Campaign) -> bool:
    """Whether the campaign owner can start another reply. Free models always pass."""
    price = model_price(engine, campaign.model)
    if price <= 0 or is_exempt(engine, settings, campaign):
        return True
    return balance(engine, campaign.owner_id) >= price


def shortfall_message(engine: Engine, campaign: Campaign, price: int | None = None) -> str:
    """A player-facing explanation of why another reply cannot start."""
    price = model_price(engine, campaign.model) if price is None else price
    current = balance(engine, campaign.owner_id)
    noun = "credit" if price == 1 else "credits"
    return (
        f"This campaign needs {price} {noun} per reply with {campaign.model}, but its owner has "
        f"{current}. An administrator can add credits."
    )


@dataclass(frozen=True)
class CreditPolicy:
    """The charge decision for one run of AI GM replies. The price is snapshotted when the run
    starts, so an administrator changing it mid-turn cannot change the price the player was
    shown. Exemption is decided for the campaign owner, who pays for every reply."""

    engine: Engine
    campaign: Campaign
    payer_id: int
    price: int
    exempt: bool

    @classmethod
    def for_campaign(
        cls, engine: Engine, settings: Settings | None, campaign: Campaign
    ) -> CreditPolicy:
        price = model_price(engine, campaign.model)
        return cls(
            engine=engine,
            campaign=campaign,
            payer_id=campaign.owner_id,
            price=price,
            # A free model never needs the account lookup.
            exempt=price <= 0 or is_exempt(engine, settings, campaign),
        )

    def require(self) -> None:
        """Refuse to start a reply the owner cannot pay for. A zero price or an exempt payer is
        always allowed."""
        if self.exempt or self.price <= 0:
            return
        current = balance(self.engine, self.payer_id)
        if current < self.price:
            raise InvalidInput(shortfall_message(self.engine, self.campaign, self.price))

    def charge(self, event_id: int) -> int:
        """Deduct one reply price. Returns the amount charged."""
        if self.exempt or self.price <= 0:
            return 0
        return charge_reply(
            self.engine,
            self.payer_id,
            self.price,
            campaign_id=self.campaign.id or 0,
            model=self.campaign.model,
            event_id=event_id,
        )


def charge_reply(
    engine: Engine,
    user_id: int,
    price: int,
    *,
    campaign_id: int,
    model: str,
    event_id: int,
) -> int:
    """Deduct one completed reply from a balance and record why. A finished reply is always
    charged, even if the balance goes negative because the turn began before the price changed."""
    if price <= 0:
        return 0
    with session_scope(engine) as db:
        exists = db.execute(select(User.id).where(User.id == user_id)).scalar_one_or_none()
        if exists is None:
            raise NotFound("account not found")
        # An atomic subtract keeps two campaigns played at the same time from losing a charge.
        db.execute(
            update(User)
            .where(User.id == user_id)
            .values(credit_balance=User.credit_balance - price)
        )
        after = int(db.execute(select(User.credit_balance).where(User.id == user_id)).scalar_one())
        db.add(
            CreditEntry(
                user_id=user_id,
                campaign_id=campaign_id,
                event_id=event_id,
                model=model,
                delta=-price,
                balance_after=after,
                reason=TURN_REASON,
                note="AI GM reply",
            )
        )
        db.commit()
    return price


def charge_document(
    engine: Engine,
    user_id: int,
    price: int,
    *,
    campaign_id: int | None = None,
    note: str,
    reason: str = DOCUMENT_REASON,
) -> int:
    """Deduct the one-time price of an uploaded source document or a document scan. The charge
    is campaign configuration, not a reply, so the ledger entry links to no event. Like a reply,
    the charge is made even if the balance goes negative after the price was checked."""
    if price <= 0:
        return 0
    with session_scope(engine) as db:
        exists = db.execute(select(User.id).where(User.id == user_id)).scalar_one_or_none()
        if exists is None:
            raise NotFound("account not found")
        db.execute(
            update(User)
            .where(User.id == user_id)
            .values(credit_balance=User.credit_balance - price)
        )
        after = int(db.execute(select(User.credit_balance).where(User.id == user_id)).scalar_one())
        db.add(
            CreditEntry(
                user_id=user_id,
                campaign_id=campaign_id,
                event_id=None,
                model="",
                delta=-price,
                balance_after=after,
                reason=reason,
                note=note,
            )
        )
        db.commit()
    return price


def set_balance(
    engine: Engine,
    user_id: int,
    value: int,
    *,
    reason: str,
    note: str = "",
    campaign_id: int | None = None,
    actor_id: int | None = None,
) -> int:
    """Set an account's balance and write the difference to the ledger. Admin and debug grants
    use this; a charge uses `charge_reply` so it keeps a link to the reply."""
    value = validate_credits(value)
    with session_scope(engine) as db:
        user = db.get(User, user_id)
        if user is None:
            raise NotFound("account not found")
        delta = value - user.credit_balance
        if delta:
            user.credit_balance = value
            db.add(user)
            db.add(
                CreditEntry(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    model="",
                    delta=delta,
                    balance_after=value,
                    reason=reason,
                    note=note or (f"set by account {actor_id}" if actor_id is not None else ""),
                )
            )
            db.commit()
        else:
            db.rollback()
    return value


def refund_replies(db: Session, event_ids: Iterable[int]) -> int:
    """Return the credits charged for removed GM replies. Called inside a rollback's transaction
    so removing the replies and returning their price happen together."""
    ids = tuple(dict.fromkeys(event_ids))
    if not ids:
        return 0
    entries = (
        db.exec(
            select(CreditEntry).where(
                CreditEntry.reason == TURN_REASON, CreditEntry.event_id.in_(ids)
            )
        )
        .scalars()
        .all()
    )
    refunded = 0
    for entry in entries:
        if entry.delta >= 0:
            continue
        exists = db.execute(select(User.id).where(User.id == entry.user_id)).scalar_one_or_none()
        if exists is None:
            continue
        amount = -entry.delta
        db.execute(
            update(User)
            .where(User.id == entry.user_id)
            .values(credit_balance=User.credit_balance + amount)
        )
        after = int(
            db.execute(select(User.credit_balance).where(User.id == entry.user_id)).scalar_one()
        )
        refunded += amount
        db.add(
            CreditEntry(
                user_id=entry.user_id,
                campaign_id=entry.campaign_id,
                event_id=entry.event_id,
                model=entry.model,
                delta=amount,
                balance_after=after,
                reason=REFUND_REASON,
                note=f"refund of charge {entry.id}",
            )
        )
    db.flush()
    return refunded


@dataclass(frozen=True)
class UsageRecord:
    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    estimated: bool = False


def _estimate_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, Mapping) else None
            if isinstance(function, Mapping):
                total += estimate_tokens(str(function.get("name") or ""))
                total += estimate_tokens(str(function.get("arguments") or ""))
    return total


def _estimate_reply_tokens(reply: ChatReply) -> int:
    parts = [reply.text, reply.reasoning]
    parts.extend(f"{request.name}{request.arguments}" for request in reply.tool_requests)
    text = "\n".join(part for part in parts if part)
    return estimate_tokens(text) if text.strip() else 0


def measure_usage(
    model: str, messages: Sequence[Mapping[str, Any]], reply: ChatReply
) -> UsageRecord:
    """Exact provider counts when present, otherwise about four characters per token."""
    if reply.usage is not None:
        return UsageRecord(
            model=model,
            input_tokens=reply.usage.input_tokens,
            output_tokens=reply.usage.output_tokens,
            cached_tokens=reply.usage.cached_tokens,
            reasoning_tokens=reply.usage.reasoning_tokens,
            estimated=False,
        )
    return UsageRecord(
        model=model,
        input_tokens=_estimate_prompt_tokens(messages),
        output_tokens=_estimate_reply_tokens(reply),
        estimated=True,
    )


class UsageMeter:
    """Collects each model call's usage during one run and writes it in one batch when the reply
    that used it is saved. Failed replies therefore leave no measurement, which is the same rule
    as charging: only a completed AI GM reply is billed."""

    def __init__(self, engine: Engine, campaign_id: int, user_id: int, model: str):
        self._engine = engine
        self._campaign_id = campaign_id
        self._user_id = user_id
        self._model = model
        self._pending: list[UsageRecord] = []

    def record(self, messages: Sequence[Mapping[str, Any]], reply: ChatReply) -> UsageRecord:
        measured = measure_usage(self._model, messages, reply)
        self._pending.append(measured)
        return measured

    def assign(self, event_id: int) -> None:
        """Attach the calls collected since the last reply to that reply's event."""
        if not self._pending:
            return
        pending, self._pending = self._pending, []
        with session_scope(self._engine) as db:
            for record in pending:
                db.add(
                    LlmUsage(
                        campaign_id=self._campaign_id,
                        user_id=self._user_id,
                        reply_event_id=event_id,
                        model=record.model,
                        input_tokens=record.input_tokens,
                        output_tokens=record.output_tokens,
                        cached_tokens=record.cached_tokens,
                        reasoning_tokens=record.reasoning_tokens,
                        estimated=record.estimated,
                        created_at=utcnow(),
                    )
                )
            db.commit()


class MeteredProvider:
    """Wraps a provider so every reply is measured. The wrapper delegates unchanged, so the
    turn code sees the same stream and tool calls; only completed replies add a usage record."""

    def __init__(self, provider: Provider, meter: UsageMeter):
        self._provider = provider
        self._meter = meter
        self.name = provider.name

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ChatReply:
        started = clock.perf_counter()
        reply = await self._provider.chat(model, messages, tools)
        self._meter.record(messages, reply)
        _log_call("chat", model, messages, tools, started, reply)
        return reply

    async def stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[TextDelta | ChatReply]:
        started = clock.perf_counter()
        first_delta = 0.0
        async for item in self._provider.stream(model, messages, tools):
            if isinstance(item, ChatReply):
                self._meter.record(messages, item)
                _log_call("stream", model, messages, tools, started, item, first_delta)
            elif isinstance(item, TextDelta) and not first_delta:
                first_delta = clock.perf_counter() - started
            yield item


def _log_call(
    kind: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Any] | None,
    started: float,
    reply: ChatReply,
    first_delta: float = 0.0,
) -> None:
    """One debug line per provider call, so a slow turn can be split into its steps."""
    if not logger.isEnabledFor(logging.DEBUG):
        return
    usage = reply.usage
    detail = f" first delta {first_delta:.2f}s," if first_delta else ""
    logger.debug(
        "provider %s %s: %.2fs%s %d messages, %d tools, in=%d out=%d cached=%d reasoning=%d",
        model,
        kind,
        clock.perf_counter() - started,
        detail,
        len(messages),
        len(tools or ()),
        usage.input_tokens if usage else -1,
        usage.output_tokens if usage else -1,
        usage.cached_tokens if usage else -1,
        usage.reasoning_tokens if usage else -1,
    )


@dataclass(frozen=True)
class ModelUsage:
    """Per-model totals for the administrator's pricing table.

    Token figures use only calls where the provider reported exact usage. Calls without a usage
    report are counted separately and never estimated into these totals. Input is split into
    cache hits and cache misses; output includes reasoning tokens as a subset."""

    model: str
    calls: int
    replies: int
    reported_replies: int
    cache_hit_tokens: int
    cache_miss_tokens: int
    output_tokens: int
    reasoning_tokens: int
    unreported_calls: int
    credits_charged: int

    @property
    def has_reported_usage(self) -> bool:
        return self.reported_replies > 0

    @property
    def reported_calls(self) -> int:
        return self.calls - self.unreported_calls

    def _average(self, total: int) -> int:
        return math.ceil(total / self.reported_replies) if self.reported_replies else 0

    @property
    def avg_cache_hit_input_tokens(self) -> int:
        return self._average(self.cache_hit_tokens)

    @property
    def avg_cache_miss_input_tokens(self) -> int:
        return self._average(self.cache_miss_tokens)

    @property
    def avg_output_tokens(self) -> int:
        return self._average(self.output_tokens)

    @property
    def avg_reasoning_tokens(self) -> int:
        return self._average(self.reasoning_tokens)


@dataclass(frozen=True)
class UsageSlice:
    """Reported token use for one group of calls, such as all calls or the peak-hours slice."""

    calls: int
    replies: int
    cache_hit_tokens: int
    cache_miss_tokens: int
    output_tokens: int
    reasoning_tokens: int


@dataclass(frozen=True)
class UsageBreakdown:
    """Exact reported usage for a model, optionally split into peak and off-peak hours."""

    model: str
    totals: UsageSlice
    peak: UsageSlice | None
    off_peak: UsageSlice | None

    @property
    def has_reported_usage(self) -> bool:
        return self.totals.calls > 0


class _UsageAccumulator:
    """Builds one UsageSlice while keeping reply ids distinct."""

    def __init__(self) -> None:
        self.calls = 0
        self.reply_ids: set[int] = set()
        self.cache_hit_tokens = 0
        self.cache_miss_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0

    def add(
        self,
        reply_id: int | None,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        reasoning_tokens: int,
    ) -> None:
        self.calls += 1
        if reply_id is not None:
            self.reply_ids.add(reply_id)
        self.cache_hit_tokens += cached_tokens
        self.cache_miss_tokens += max(input_tokens - cached_tokens, 0)
        self.output_tokens += output_tokens
        self.reasoning_tokens += reasoning_tokens

    def freeze(self) -> UsageSlice:
        return UsageSlice(
            calls=self.calls,
            replies=len(self.reply_ids),
            cache_hit_tokens=self.cache_hit_tokens,
            cache_miss_tokens=self.cache_miss_tokens,
            output_tokens=self.output_tokens,
            reasoning_tokens=self.reasoning_tokens,
        )


def _within_peak(clock: time, start: time, end: time) -> bool:
    """Whether a UTC clock time falls in the peak window. A window whose start is later than
    its end runs across midnight."""
    if start <= end:
        return start <= clock < end
    return clock >= start or clock < end


def usage_breakdown(
    engine: Engine,
    model: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    peak_start: time | None = None,
    peak_end: time | None = None,
) -> UsageBreakdown:
    """Exact reported usage for one model in a time window, optionally split by UTC peak hours.
    The calculator uses the totals so it can price peak and off-peak calls without guessing a
    share. Estimated rows are excluded."""
    if (peak_start is None) != (peak_end is None):
        raise InvalidInput("peak start and end must be provided together")
    if peak_start is not None and peak_start == peak_end:
        raise InvalidInput("peak start and end must differ")
    filters = [LlmUsage.model == model, LlmUsage.estimated.is_(False)]
    if since is not None:
        filters.append(LlmUsage.created_at >= since)
    if until is not None:
        filters.append(LlmUsage.created_at < until)
    with session_scope(engine) as db:
        rows = db.execute(
            select(
                LlmUsage.created_at,
                LlmUsage.reply_event_id,
                LlmUsage.input_tokens,
                LlmUsage.cached_tokens,
                LlmUsage.output_tokens,
                LlmUsage.reasoning_tokens,
            ).where(*filters)
        ).all()
    totals = _UsageAccumulator()
    peak = _UsageAccumulator() if peak_start is not None else None
    off_peak = _UsageAccumulator() if peak_start is not None else None
    for created_at, reply_id, input_tokens, cached, output, reasoning in rows:
        values = (reply_id, int(input_tokens), int(cached), int(output), int(reasoning))
        totals.add(*values)
        if peak is not None and off_peak is not None and peak_end is not None:
            if _within_peak(created_at.time(), peak_start, peak_end):
                peak.add(*values)
            else:
                off_peak.add(*values)
    return UsageBreakdown(
        model=model,
        totals=totals.freeze(),
        peak=peak.freeze() if peak is not None else None,
        off_peak=off_peak.freeze() if off_peak is not None else None,
    )


def usage_by_model(
    engine: Engine, *, since: datetime | None = None, until: datetime | None = None
) -> tuple[ModelUsage, ...]:
    """Reported calls and completed replies per model, plus the credits actually charged. This is
    the data an administrator uses to set a model's turn price. `since` is inclusive and `until`
    is exclusive; both are compared against the UTC timestamps stored on usage and charge rows."""
    usage_filters = []
    charge_filters = [CreditEntry.reason == TURN_REASON]
    if since is not None:
        usage_filters.append(LlmUsage.created_at >= since)
        charge_filters.append(CreditEntry.created_at >= since)
    if until is not None:
        usage_filters.append(LlmUsage.created_at < until)
        charge_filters.append(CreditEntry.created_at < until)
    reported = LlmUsage.estimated.is_(False)
    with session_scope(engine) as db:
        usage_rows = db.execute(
            select(
                LlmUsage.model,
                func.count(LlmUsage.id),
                func.count(func.distinct(LlmUsage.reply_event_id)),
                func.count(func.distinct(case((reported, LlmUsage.reply_event_id), else_=None))),
                func.coalesce(func.sum(case((reported, LlmUsage.cached_tokens), else_=0)), 0),
                func.coalesce(func.sum(case((reported, LlmUsage.input_tokens), else_=0)), 0),
                func.coalesce(func.sum(case((reported, LlmUsage.output_tokens), else_=0)), 0),
                func.coalesce(func.sum(case((reported, LlmUsage.reasoning_tokens), else_=0)), 0),
                func.coalesce(func.sum(case((LlmUsage.estimated.is_(True), 1), else_=0)), 0),
            )
            .where(*usage_filters)
            .group_by(LlmUsage.model)
            .order_by(LlmUsage.model)
        ).all()
        charge_rows = db.execute(
            select(CreditEntry.model, func.coalesce(func.sum(-CreditEntry.delta), 0))
            .where(*charge_filters)
            .group_by(CreditEntry.model)
        ).all()
    charges = {str(model): int(amount or 0) for model, amount in charge_rows}
    rows = []
    for (
        model,
        calls,
        replies,
        reported_replies,
        cache_hit,
        input_tokens,
        output,
        reasoning,
        unreported,
    ) in usage_rows:
        name = str(model)
        cache_miss = max(int(input_tokens) - int(cache_hit), 0)
        rows.append(
            ModelUsage(
                model=name,
                calls=int(calls),
                replies=int(replies),
                reported_replies=int(reported_replies),
                cache_hit_tokens=int(cache_hit),
                cache_miss_tokens=cache_miss,
                output_tokens=int(output),
                reasoning_tokens=int(reasoning),
                unreported_calls=int(unreported),
                credits_charged=charges.pop(name, 0),
            )
        )
    # A model can have charges from before usage tables were populated, or a reply whose calls
    # were never measured. Keep its price visible.
    for model, charged in sorted(charges.items()):
        if charged:
            rows.append(
                ModelUsage(
                    model=model,
                    calls=0,
                    replies=0,
                    reported_replies=0,
                    cache_hit_tokens=0,
                    cache_miss_tokens=0,
                    output_tokens=0,
                    reasoning_tokens=0,
                    unreported_calls=0,
                    credits_charged=charged,
                )
            )
    return tuple(rows)
