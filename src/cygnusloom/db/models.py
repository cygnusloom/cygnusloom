from datetime import UTC, datetime

from sqlalchemy import Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel

from cygnusloom.config import (
    DEFAULT_DOCUMENT_MULTIPLE,
    DEFAULT_DOCUMENT_PER_100K,
    DEFAULT_DOCUMENT_PRICING,
    DEFAULT_MODEL_CONTEXT_TOKENS,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    """An account mirrored from the identity provider. Cygnus Loom never stores credentials.

    The provider's issuer and subject identify the account; email is private and only
    administrators see it. `display_name` is the player-chosen name other players and the GM
    see; it is seeded from the provider's name or generated from random words. `roles` is a
    JSON list snapshotted from the ID token at the last sign-in."""

    __tablename__ = "user"
    __table_args__ = (UniqueConstraint("issuer", "subject"),)

    id: int | None = Field(default=None, primary_key=True)
    issuer: str = Field(default="", index=True, max_length=255)
    subject: str = Field(default="", max_length=255)
    email: str = Field(default="", index=True, max_length=255)
    email_verified: bool = Field(default=False)
    display_name: str = Field(default="", max_length=120)
    # A view preference, not campaign state: whether this account sees the GM's hidden Log lines
    # and can open the Context and Transcript of each reply.
    show_internal_thinking: bool = Field(default=False)
    # The last measured-usage date filter this account applied on the admin models page. Dates
    # are ISO calendar days in UTC; the mode is "all", "from", or "between".
    usage_filter_mode: str = Field(default="all", max_length=8)
    usage_filter_start: str = Field(default="", max_length=10)
    usage_filter_end: str = Field(default="", max_length=10)
    roles: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    # Credits a player spends on AI GM replies. Administrators, the single-player account, and
    # credit-exempt accounts are exempt, so the balance is informational for them unless a debug
    # campaign forces charges.
    credit_balance: int = Field(default=0)
    disabled: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow)
    last_login_at: datetime | None = Field(default=None)


class LlmModel(SQLModel, table=True):
    """A language model an administrator made available. `provider` and `model` form the id
    `provider/model` used by campaigns. API keys are encrypted with the application secret.

    `credits_per_turn` is the average price of one completed AI GM reply with this model. It is
    shown in the campaign's model picker and deducted from the campaign owner's balance.
    `document_pricing` chooses how an uploaded adventure source is priced: `hybrid` charges the
    greater of `document_multiple` replies or `document_per_100k` credits per started 100,000
    characters, `turns` charges only the reply multiple once per document, and `characters`
    charges only the size fee. A free model or an exempt account uploads for free either way.
    `stream_usage` asks the provider for token counts in streamed replies; turn it off for an
    OpenAI-compatible server that rejects the `stream_options` request field. `context_tokens`
    is the model's prompt budget; older chat is summarized at 70% of it.
    `calculator_json` holds the model's saved cost-calculator token prices and optional peak
    hours as JSON; it is configuration for administrators, not part of gameplay."""

    __tablename__ = "llm_model"
    __table_args__ = (UniqueConstraint("provider", "model"),)

    id: int | None = Field(default=None, primary_key=True)
    provider: str = Field(index=True, max_length=64)
    model: str = Field(max_length=120)
    base_url: str = Field(default="", max_length=500)
    api_key: str = Field(default="", sa_column=Column(Text, nullable=False))
    credits_per_turn: int = Field(default=0)
    # How an uploaded adventure source is priced; see the class docstring.
    document_pricing: str = Field(default=DEFAULT_DOCUMENT_PRICING, max_length=16)
    document_multiple: int = Field(default=DEFAULT_DOCUMENT_MULTIPLE)
    document_per_100k: int = Field(default=DEFAULT_DOCUMENT_PER_100K)
    stream_usage: bool = Field(default=True)
    # The prompt budget for campaigns using this model. Older chat is summarized at 70% of it.
    context_tokens: int = Field(default=DEFAULT_MODEL_CONTEXT_TOKENS)
    calculator_json: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    enabled: bool = Field(default=True)
    is_default: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow)


class LlmUsage(SQLModel, table=True):
    """Measured token use for one model call. Rows are grouped by `reply_event_id` so an
    administrator can see what a completed AI GM reply actually costs. Usage is kept for exempt
    accounts too, which makes it the source for choosing each model's `credits_per_turn`.
    User and campaign ids are snapshots: deleting either does not erase the measurement."""

    __tablename__ = "llm_usage"

    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(index=True)
    user_id: int = Field(index=True)
    reply_event_id: int | None = Field(default=None, index=True)
    model: str = Field(default="", index=True, max_length=120)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cached_tokens: int = Field(default=0)
    reasoning_tokens: int = Field(default=0)
    # True when the provider reported no usage and the counts were estimated from text.
    estimated: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow)


class CreditEntry(SQLModel, table=True):
    """An append-only change to an account's credit balance. `balance_after` makes the history
    readable even after later charges, and `event_id` links a turn charge to the GM reply it paid
    for so a rollback can refund it. User and campaign ids are snapshots."""

    __tablename__ = "credit_entry"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True)
    campaign_id: int | None = Field(default=None, index=True)
    event_id: int | None = Field(default=None, index=True)
    model: str = Field(default="", max_length=120)
    delta: int
    balance_after: int
    reason: str = Field(max_length=32)
    note: str = Field(default="", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)


class UserSession(SQLModel, table=True):
    """A server-side login session. The cookie holds only this opaque id, so an administrator
    can revoke it and sign-in state survives without trusting a large signed cookie."""

    __tablename__ = "user_session"

    id: str = Field(primary_key=True, max_length=64)
    user_id: int = Field(foreign_key="user.id", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    auth_time: datetime = Field(default_factory=utcnow)
    ip: str = Field(default="", max_length=64)
    user_agent: str = Field(default="", max_length=255)
    # Presented to the identity provider as id_token_hint when this session signs out.
    oidc_id_token: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class DesktopLogin(SQLModel, table=True):
    """A one-time sign-in handed from a browser to the desktop app.

    ``flow`` identifies the approval page. Once the player approves, ``code_hash`` holds a
    hash of the one-time code sent to the app's loopback listener, and ``user_id`` names the
    account the app should sign in as. Nothing in this row is a credential: the code is used
    once, expires within minutes, and only ever reaches the app's own loopback address.
    """

    __tablename__ = "desktop_login"

    id: int | None = Field(default=None, primary_key=True)
    flow: str = Field(index=True, unique=True, max_length=64)
    redirect_uri: str = Field(max_length=500)
    state: str = Field(max_length=200)
    next_path: str = Field(default="/campaigns", max_length=500)
    user_id: int | None = Field(default=None, index=True)
    auth_time: datetime | None = Field(default=None)
    code_hash: str | None = Field(default=None, index=True, unique=True, max_length=64)
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    used_at: datetime | None = Field(default=None)


class AdminAudit(SQLModel, table=True):
    """One administrator action. Actor and target are snapshots, so the record survives a
    deleted account. This table is append-only: there is no update or delete route."""

    __tablename__ = "admin_audit"

    id: int | None = Field(default=None, primary_key=True)
    actor_id: int = Field(index=True)
    actor_email: str = Field(default="", max_length=255)
    action: str = Field(max_length=80)
    target_type: str = Field(max_length=32)
    target_id: str = Field(default="", max_length=64)
    details: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    ip: str = Field(default="", max_length=64)


class Campaign(SQLModel, table=True):
    """A chat owned by one account. `name` is the campaign's label: the name the campaign list
    shows, which the player can change. `model` is the LLM every reply in the chat uses, and it
    can be switched at any time. It is configuration, not part of the log.

    `world_template` and `rule_set` name directories under the bundled content. `setting` is the
    optional free-form setting or story the player asked for at creation; it reaches the GM's
    prompt every turn and is blank when the player left it out. `table_genres` is the optional
    JSON list of creative categories the player narrowed the generation tables and modules to at
    creation; `table_tones` is the matching list of module tones. Blank means the rule set's own
    choice. `force_credit_charges` is a debug-panel switch that charges an
    otherwise exempt account in this campaign. `use_inventory_space` is a per-campaign switch, on
    by default, for the rule set's slot limits; turning it off lets characters carry anything
    reasonable. `use_survival_needs` is a per-campaign switch, on by default, for food, water,
    and rest privation; turning it off means rests spend no supplies and hunger and thirst are
    not tracked. `start_level` is the level every new player character begins at in a rule set
    with levels, on by default; the levels above 1 are taken on the normal level-up pages right
    after creation. `follow_owner_level`, on by default, keeps that level equal to the campaign
    owner's character level as it rises, so a character joining later begins at the table's
    level. `allow_respec`, off by default, lets each player rebuild their character's sheet,
    refunding its levels, experience, and advancement picks. `gm_plays_hirelings`, off by
    default, hands each hireling's encounter turn to the GM: the turn waits for a Start button
    and the GM acts for the hireling. Off, the player plays the hirelings' turns."""

    __tablename__ = "campaign"

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(foreign_key="user.id", index=True)
    name: str = Field(max_length=120)
    world_template: str = Field(max_length=64)
    rule_set: str = Field(max_length=64)
    # A private library rule set or world the owner chose at creation is copied here so the
    # campaign keeps working if the library entry is edited or deleted, and exports can carry it.
    rule_set_bundle: str = Field(default="", sa_column=Column(Text, nullable=False))
    world_bundle: str = Field(default="", sa_column=Column(Text, nullable=False))
    # The campaign contract's major version. Rows from another major remain stored and
    # exportable, but the engine will not play them.
    major_version: int = Field(default=4)
    model: str = Field(max_length=120)
    setting: str = Field(default="", sa_column=Column(Text, nullable=False))
    table_genres: str = Field(default="", sa_column=Column(Text, nullable=False))
    table_tones: str = Field(default="", sa_column=Column(Text, nullable=False))
    force_credit_charges: bool = Field(default=False)
    use_inventory_space: bool = Field(default=True)
    use_survival_needs: bool = Field(default=True)
    start_level: int = Field(default=1)
    follow_owner_level: bool = Field(default=True)
    allow_respec: bool = Field(default=False)
    gm_plays_hirelings: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow)


class CampaignDocument(SQLModel, table=True):
    """A source document the owner uploaded, such as a published adventure, character options,
    setting details, or a bestiary. A campaign may have several, added at creation or later in
    Settings. It holds the extracted text, never the original file, so the GM reads it as plain
    text with the document tools. `sections` is a JSON list of `{title, offset, page}` entries
    that indexes the text. `index_data` is the automatic content index: a summary, the kinds
    of material the document holds, and where its topics are. `credits` is what the upload
    cost; it is 0 for an exempt account or a free model."""

    __tablename__ = "campaign_document"

    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    name: str = Field(max_length=200)
    kind: str = Field(default="text", max_length=16)
    characters: int = Field(default=0)
    credits: int = Field(default=0)
    text: str = Field(default="", sa_column=Column(Text, nullable=False))
    sections: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    index_data: str = Field(default="", sa_column=Column(Text, nullable=False, server_default=""))
    # How this campaign document captures an owner's library copy after indexing succeeds:
    # 0 means no capture, -1 creates a new library document item, and a positive id saves the
    # compiled variant into that existing library item.
    library_item_id: int = Field(default=0)
    created_at: datetime = Field(default_factory=utcnow)


class UserLibraryItem(SQLModel, table=True):
    """Private content an account keeps for reuse across its campaigns.

    ``kind`` is ``document``, ``definitions``, ``rule_set``, or ``world``. A document stores its
    extracted text and section index, with one compiled variant per rule set in
    ``user_library_variant``. JSON assets store their definitions as a JSON list in
    ``json_data``; ``content_id`` names a rule set's or world's head id, and ``rule_set_id`` is
    the optional validation rule set for a definition pack."""

    __tablename__ = "user_library_item"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    name: str = Field(max_length=200)
    kind: str = Field(default="definitions", max_length=20)
    content_id: str = Field(default="", max_length=64)
    rule_set_id: str = Field(default="", max_length=64)
    document_kind: str = Field(default="", max_length=16)
    characters: int = Field(default=0)
    text: str = Field(default="", sa_column=Column(Text, nullable=False))
    sections: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    json_data: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class UserLibraryVariant(SQLModel, table=True):
    """One ruleset-specific compiled index and JSON definition set for a library document.

    ``status`` moves from pending to working to ready, or failed with ``error``. The stored
    ``definitions`` JSON list is what a campaign imports when the document is added with this
    variant; ``index_data`` is the same document index format a campaign document stores."""

    __tablename__ = "user_library_variant"
    __table_args__ = (UniqueConstraint("item_id", "rule_set_id"),)

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="user_library_item.id", index=True)
    rule_set_id: str = Field(max_length=64)
    rule_set_name: str = Field(default="", max_length=120)
    model: str = Field(default="", max_length=120)
    status: str = Field(default="ready", max_length=16)
    error: str = Field(default="", sa_column=Column(Text, nullable=False))
    index_data: str = Field(default="", sa_column=Column(Text, nullable=False))
    definitions: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class CampaignMember(SQLModel, table=True):
    """A player an owner shared a campaign with. The owner is implicit and never needs a row.
    A membership gives the account access to play; it is configuration, not part of the log, so
    removing it takes the account's access without changing the story. A removed row is kept with
    `removed_at` set, so an active join code cannot let that account walk back in."""

    __tablename__ = "campaign_member"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id"),)

    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    removed_at: datetime | None = Field(default=None)


class CampaignInvite(SQLModel, table=True):
    """A shareable join code for a campaign. A code stays usable by any signed-in account until
    the owner deactivates it; deactivating it never removes an existing member."""

    __tablename__ = "campaign_invite"

    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    code: str = Field(index=True, unique=True, max_length=64)
    label: str = Field(default="", max_length=120)
    created_by: int = Field(foreign_key="user.id")
    created_at: datetime = Field(default_factory=utcnow)
    active: bool = Field(default=True)


class Event(SQLModel, table=True):
    """One entry in a campaign's log of what happened. Events are only appended, or removed
    from the end by a rollback. See `cygnusloom.services.events`.

    Ids are never reused, so a rolled-back event cannot be mistaken for a later one. `seq`
    numbers the events of one campaign from 1 without gaps. The unique constraint makes a second
    writer fail instead of interleaving its events."""

    __tablename__ = "event"
    __table_args__ = (UniqueConstraint("campaign_id", "seq"), {"sqlite_autoincrement": True})

    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    seq: int
    channel: str = Field(max_length=16)
    kind: str = Field(max_length=64)
    payload: str = Field(sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
