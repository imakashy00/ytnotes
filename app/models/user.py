import secrets
import uuid
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from sqlalchemy import (
    JSON,
    TIMESTAMP,
    CheckConstraint,
    Float,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

WHITELIST = "whitelist"
BLACKLIST = "blacklist"
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.schemas.user import SubscriptionStatus

UUID_PRIMARY_KEY: dict[str, Any] = {
    "primary_key": True,
    "default": uuid.uuid4,
    "server_default": text("gen_random_uuid()"),
}


class NoteType(str, Enum):
    YOUTUBE = "youtube"
    PDF = "pdf"
    MANUAL = "manual"


def generate_short_id() -> str:
    # Generates a highly secure URL-safe 8-character text token
    return secrets.token_urlsafe(6)[:8]


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    google_sub: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    picture: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_login: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    projects: Mapped[list["Project"]] = relationship(
        "Project",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    subscription: Mapped["Subscription"] = relationship(  # type: ignore
        "Subscription",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @property
    def has_access(self) -> bool:
        sub = self.subscription
        return sub.has_access if sub else False


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_subscriptions_user_id"),  # enforce 1:1
        Index("ix_sub_subscription_id", "subscription_id"),
        Index("ix_sub_price_id", "price_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    paddle_customer_id: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    user: Mapped["User"] = relationship(back_populates="subscription")  # type: ignore
    subscription_id: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    price_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )  # Paddle Price ID
    plan_interval: Mapped[str | None] = mapped_column(  # 'monthly' or 'yearly'
        String(10), nullable=True
    )
    submissions_used: Mapped[int] = mapped_column(
        default=0, nullable=False
    )  # resets each period
    storage_bytes_used: Mapped[int] = mapped_column(
        default=0, nullable=False
    )  # running total, not reset
    # Status (align with Paddle statuses you map in webhooks)
    status: Mapped[str] = mapped_column(
        String(30), default=SubscriptionStatus.TRIAL.value, nullable=False
    )  # trial | active | canceled

    trial_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC) + timedelta(days=14),
    )

    # Billing period windows (from Paddle)
    current_period_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Cancellation
    cancel_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    canceled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Flags and timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    @property
    def has_access(self) -> bool:
        """Determine if the user currently has access based on subscription state."""
        now = datetime.now(UTC)

        # 1️⃣ Trial period — valid until trial_end
        if self.status == SubscriptionStatus.TRIAL.value:
            return self.trial_end and now < self.trial_end

        # 2️⃣ Active subscription — valid until the end of the billing period
        if self.status == SubscriptionStatus.ACTIVE.value:
            # If current_period_end is known, enforce it
            if self.current_period_end:
                return now < self.current_period_end
            # Otherwise assume still valid
            return True

        # 3️⃣ Canceled subscription — access until cancel_at (end of billing period)
        if self.status == SubscriptionStatus.CANCELED.value and self.cancel_at:
            return now < self.cancel_at

        # ❌ Otherwise, access revoked
        return False


class ProcessedWebhook(Base):
    __tablename__ = "processed_webhooks"

    # Paddle's root 'event_id' is a completely unique string (e.g., 'evt_01kwq...')
    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)

    # Helpful metadata for debugging or clean-up crons later
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)

    # Connect project directly to the parent User
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # Relationships
    user: Mapped["User"] = relationship(back_populates="projects")  # Link to User model
    notes: Mapped[list["Note"]] = relationship(
        "Note",
        order_by="desc(Note.updated_at), desc(Note.created_at)",
        back_populates="project",
        cascade="save-update, merge",
        passive_deletes=True,
    )


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[NoteType] = mapped_column(
        SQLAlchemyEnum(
            NoteType,
            name="note_type",
            values_callable=lambda enum: [item.value for item in enum],
        ),
        nullable=False,
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False, default='{"ops":[{"insert":"\\n"}]}'
    )
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_meta: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    source_passages: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    revision: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    source_status: Mapped[str] = mapped_column(
        String(30), default="ready", server_default="ready", nullable=False
    )
    source_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation_status: Mapped[str] = mapped_column(
        String(30), default="idle", server_default="idle", nullable=False
    )
    generation_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # Relationships
    project: Mapped["Project | None"] = relationship(back_populates="notes")


class NoteAsset(Base):
    __tablename__ = "note_assets"
    __table_args__ = (Index("ix_note_assets_cleanup", "status", "cleanup_after"),)

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    # Keep cleanup records even if a note/account is removed by a database cascade.
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )
    note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    filename: Mapped[str] = mapped_column(String(150), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="uploading", nullable=False)
    cleanup_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class NoteJob(Base):
    __tablename__ = "note_jobs"
    __table_args__ = (
        Index("ix_note_jobs_claim", "status", "available_at", "lease_until"),
        Index("ix_note_jobs_note_kind", "note_id", "kind", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )
    note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="queued", nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    progress: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_token: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class YoutubeTranscript(Base):
    __tablename__ = "youtube_transcripts"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    video_id: Mapped[str] = mapped_column(String(11), nullable=False, unique=True)

    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    chunks: Mapped[list["YoutubeTranscriptChunk"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="YoutubeTranscriptChunk.chunk_index",
    )


class YoutubeTranscriptChunk(Base):
    __tablename__ = "youtube_transcript_chunks"
    __table_args__ = (
        UniqueConstraint(
            "transcript_id",
            "chunk_index",
            name="uq_transcript_chunk_index",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)

    transcript_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("youtube_transcripts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)

    text: Mapped[str] = mapped_column(Text, nullable=False)

    start_seconds: Mapped[float | None] = mapped_column(Float)
    end_seconds: Mapped[float | None] = mapped_column(Float)

    token_count: Mapped[int | None] = mapped_column(Integer)

    transcript: Mapped["YoutubeTranscript"] = relationship(back_populates="chunks")


class AuthToken(Base):
    """One row per refresh-token JTI. `token_type` says whether the row is
    an active refresh token (whitelist) or an explicitly revoked token
    (blacklist). A jti goes whitelist -> deleted on normal rotation, or
    whitelist -> blacklist on explicit revoke (see token_store.revoke)."""

    __tablename__ = "auth_tokens"
    __table_args__ = (
        CheckConstraint(
            "token_type IN ('whitelist', 'blacklist')", name="ck_auth_tokens_token_type"
        ),
        Index("ix_auth_tokens_expires_at", "expires_at"),
        Index("ix_auth_tokens_user_id", "user_id"),
        {"prefixes": ["UNLOGGED"]},
    )

    jti: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    token_type: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("now()"),
        default=lambda: datetime.now(UTC),
    )
    # Free-form extras (device info, revoke reason, etc.) without a migration
    # every time you want to attach something new to a token row.
    meta: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        default=dict,
    )


class RateLimitBucket(Base):
    """Fixed-window rate-limit counter: one row per (bucket_key, window_start).
    `bucket_key` is typically f"{client_ip}:{route}" or just the client IP."""

    __tablename__ = "rate_limit_buckets"

    __table_args__ = ({"prefixes": ["UNLOGGED"]},)

    bucket_key: Mapped[str] = mapped_column(String, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), primary_key=True
    )
    request_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
