"""Tables the app owns. The queue library owns its own procrastinate_* tables
and migrates them separately, Alembic never touches those."""
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from llmstxt_core.pipeline import PIPELINE_VERSION


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Site(Base):
    __tablename__ = "sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column(Text, unique=True)
    root_url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="active", server_default="active")
    check_interval_s: Mapped[int] = mapped_column(Integer, default=86400, server_default="86400")
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (CheckConstraint("check_interval_s > 0", name="ck_sites_interval_positive"),)


class Page(Base):
    __tablename__ = "pages"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    meta_description: Mapped[str] = mapped_column(Text)
    heading_outline: Mapped[list[str]] = mapped_column(JSONB)
    truncated_text: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    generation_input_hash: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    description_source: Mapped[str] = mapped_column(Text, default="extracted")
    bucket: Mapped[str] = mapped_column(Text)
    curation_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    disposition: Mapped[str] = mapped_column(Text)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("site_id", "url", name="uq_pages_site_url"),)


class Version(Base):
    __tablename__ = "versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    rendered_text: Mapped[str] = mapped_column(Text)
    render_manifest: Mapped[dict[str, Any]] = mapped_column(JSONB)
    trigger: Mapped[str] = mapped_column(Text)
    generator_version: Mapped[str] = mapped_column(Text)
    degraded_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    pipeline_version: Mapped[str] = mapped_column(
        Text, default=PIPELINE_VERSION, server_default="pipe-1"
    )
    enhancement_state: Mapped[str] = mapped_column(Text, default="none", server_default="none")
    enhancement_detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    # Share of the pages this crawl kept whose extracted text is sparse
    # relative to markup. Null on versions published before the column existed.
    thin_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_summary: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("site_id", "number", name="uq_versions_site_number"),
        CheckConstraint(
            "enhancement_state IN ('none', 'partial', 'full')",
            name="ck_versions_enhancement_state",
        ),
    )


class Check(Base):
    __tablename__ = "checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    trigger: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("versions.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (Index("ix_checks_site_finished", "site_id", "finished_at"),)


class DescriptionCache(Base):
    """One immutable model description keyed by the page identity that produced
    it. The URL is the stable cross run key: pages.id is replaced on every
    inventory refresh, so it cannot anchor a cache that outlives a run."""

    __tablename__ = "description_cache"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    generation_input_hash: Mapped[str] = mapped_column(Text)
    pipeline_version: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        CheckConstraint(
            "char_length(generation_input_hash) = 64", name="ck_description_cache_hash"
        ),
        UniqueConstraint(
            "url", "generation_input_hash", "pipeline_version", "model",
            name="uq_description_cache_key",
        ),
    )


class LlmCall(Base):
    """One row per HTTP dispatch or budget skip. A logical describe batch or
    synthesis operation shares an operation_id and increments attempt for each
    dispatch. Rows are inserted as started before the request and completed
    after, so a worker killed mid call leaves durable evidence, not a gap."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    job_id: Mapped[int] = mapped_column(BigInteger)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    attempt: Mapped[int] = mapped_column(Integer)
    tier: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    pipeline_version: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(Text)
    response_mode: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reserved_tokens: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost_micros: Mapped[int] = mapped_column(BigInteger)
    actual_cost_micros: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_source: Mapped[str] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("operation_id", "attempt", name="uq_llm_calls_operation_attempt"),
        CheckConstraint("char_length(input_hash) = 64", name="ck_llm_calls_input_hash"),
        CheckConstraint("coalesce(latency_ms, 0) >= 0", name="ck_llm_calls_latency"),
        CheckConstraint("attempt > 0", name="ck_llm_calls_attempt"),
        CheckConstraint("reserved_tokens >= 0", name="ck_llm_calls_reserved_tokens"),
        CheckConstraint("coalesce(input_tokens, 0) >= 0", name="ck_llm_calls_input_tokens"),
        CheckConstraint("coalesce(output_tokens, 0) >= 0", name="ck_llm_calls_output_tokens"),
        CheckConstraint("estimated_cost_micros >= 0", name="ck_llm_calls_estimated_cost"),
        CheckConstraint("coalesce(actual_cost_micros, 0) >= 0", name="ck_llm_calls_actual_cost"),
        CheckConstraint("tier IN ('describe', 'synthesize')", name="ck_llm_calls_tier"),
        CheckConstraint(
            "purpose IN ('page_descriptions', 'site_synthesis')", name="ck_llm_calls_purpose"
        ),
        CheckConstraint(
            "response_mode IN ('structured', 'prompt_json')", name="ck_llm_calls_response_mode"
        ),
        CheckConstraint(
            "status IN ('started', 'succeeded', 'failed', 'budget_skipped')",
            name="ck_llm_calls_status",
        ),
        CheckConstraint(
            "cost_source IN ('estimate', 'provider', 'configured_rates')",
            name="ck_llm_calls_cost_source",
        ),
        CheckConstraint(
            "error_kind IS NULL OR error_kind IN ('configuration', 'authentication', "
            "'rate_limited', 'provider_unavailable', 'transport_timeout', "
            "'unsupported_parameter', 'invalid_response', 'token_limit')",
            name="ck_llm_calls_error_kind",
        ),
        Index("ix_llm_calls_site_started", "site_id", "started_at"),
        Index("ix_llm_calls_job", "job_id"),
        Index("ix_llm_calls_started_status", "started_at", "status"),
    )


class JobProgress(Base):
    __tablename__ = "job_progress"

    # The procrastinate job id, one row per job. BigInteger because the queue's
    # own job id is a bigserial. No foreign key to the queue's own tables: those
    # are queue internal and their retention sweep would fight ours.
    job_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    phase: Mapped[str] = mapped_column(Text)
    discovered: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    fetched: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    described: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The denominator captured at run start, so the reader never reads config to
    # size the bar and a run started under an older cap reports its own cap.
    page_cap: Mapped[int] = mapped_column(Integer)
    # Singular reason and degraded_reason, same vocabularies as checks.reason and
    # versions.degraded_reason. The enhancement object's plural degraded_reasons
    # lives on that object, not here.
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "phase IN ('queued', 'crawling', 'describing', 'assembling', "
            "'finishing', 'succeeded', 'degraded', 'failed')",
            name="ck_job_progress_phase",
        ),
        CheckConstraint("discovered >= 0", name="ck_job_progress_discovered_nonneg"),
        CheckConstraint("fetched >= 0", name="ck_job_progress_fetched_nonneg"),
        CheckConstraint("described >= 0", name="ck_job_progress_described_nonneg"),
        Index("ix_job_progress_site_started", "site_id", "started_at"),
    )
