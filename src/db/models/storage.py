"""Database models for storage tracking.

These models track file metadata in PostgreSQL alongside the actual
file storage in R2. This enables:
- Efficient queries for user files without listing R2
- Retention policy enforcement via scheduled cleanup
- Association between uploads, jobs, and outputs
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship

from src.core.enums import GenerationType, JobStatus, Provider, UploadOrigin
from src.db.models.base import Base

if TYPE_CHECKING:
    from .gpu_session import GpuSession
    from .user import User


class UserImage(Base):
    """Tracks user-uploaded images in R2 storage.

    Each record represents a single uploaded image file that can be
    used as input for image-to-image generation.
    """

    __tablename__ = "user_images"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    product_id: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
    )

    # Storage location
    storage_key: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        unique=True,
    )

    # File metadata
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # Display/search-only copy of the client-supplied filename (NFC-normalized,
    # control chars stripped). Never used for storage keys, HTTP headers, R2
    # metadata, or filesystem paths — original_filename (above) is the
    # canonical {uuid}.{ext} system identifier used everywhere else.
    display_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    format: Mapped[str] = mapped_column(String(10), nullable=False)  # png, jpeg, webp

    # Thumbnail support (mirrors GenerationOutput self-referential pattern)
    is_thumbnail: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    parent_image_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_images.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    thumbnail_max_edge: Mapped[int | None] = mapped_column(Integer, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- Extracted-frame lineage (client-captured frames; columns from migration 020) ---
    # At most one of source_output_id / source_upload_id is set — enforced by
    # ck_user_images_single_frame_source. ON DELETE SET NULL is deliberate:
    # deleting the source video must not delete extracted frames; lineage
    # degrades gracefully (source_timestamp_ms may remain set with both FKs
    # null — the CHECK permits this by design). No ORM relationship() objects
    # are declared for these — resolved via repo queries only (avoids FK
    # ambiguity with parent_image_id, the existing self-referential thumbnail FK).
    source_output_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "generation_outputs.id",
            name="fk_user_images_source_output_id",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
    )
    source_upload_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "user_images.id",
            name="fk_user_images_source_upload_id",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    source_timestamp_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Video duration for uploaded videos — display only; the worker always
    # re-probes the file for extraction math (the file is the source of truth).
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Who made the upload (``UploadOrigin``); derivatives carry their parent's.
    origin: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=UploadOrigin.UPLOAD.value,
        server_default=text("'upload'"),
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )

    # Relationships
    user: Mapped[User] = relationship(
        "User",
        back_populates="user_images",
    )
    generation_outputs: Mapped[list[GenerationOutput]] = relationship(
        "GenerationOutput",
        back_populates="input_image",
        foreign_keys="GenerationOutput.input_image_id",
    )
    derivatives: Mapped[list[UserImage]] = relationship(
        "UserImage",
        backref=backref("parent", remote_side="UserImage.id"),
        cascade="all, delete-orphan",
        single_parent=True,
        foreign_keys="UserImage.parent_image_id",
    )

    __table_args__ = (
        Index("ix_user_images_user_created", "user_id", "created_at"),
        Index("ix_user_images_parent_image_id", "parent_image_id"),
        Index("ix_user_images_cleanup", "expires_at"),
        Index("ix_user_images_source_output_id", "source_output_id"),
        Index("ix_user_images_source_upload_id", "source_upload_id"),
        CheckConstraint(
            "NOT (source_output_id IS NOT NULL AND source_upload_id IS NOT NULL)",
            name="ck_user_images_single_frame_source",
        ),
        CheckConstraint(
            "origin IN ('upload', 'studio_final_cut')",
            name="ck_user_images_origin",
        ),
    )

    def __repr__(self) -> str:
        return f"<UserImage {self.id} user={self.user_id} key={self.storage_key}>"


class GenerationJob(Base):
    """Tracks generation jobs and their outputs.

    Links the generation request to its input images and output files.
    """

    __tablename__ = "generation_jobs"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
    )

    # Provider and model tracking
    provider: Mapped[str] = mapped_column(
        String(20),
        default=Provider.AISHA.value,
        index=True,
        nullable=False,
    )
    model: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
        index=True,
    )
    # Job metadata
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="Untitled Job")
    status: Mapped[JobStatus] = mapped_column(
        String(20),
        default=JobStatus.PENDING.value,
        index=True,
        nullable=False,
    )
    worker_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Legacy/internal diagnostics. Never serialize this column to API or SSE.
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Explicitly public-safe text for user-facing REST/SSE failure payloads.
    public_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Durable, cross-process ownership of remote video result materialization.
    # A claim is committed before R2 writes and expires so a crashed poller can
    # be recovered without relying on Redis or process-local locks.
    finalization_claim_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    finalization_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_deleted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    # A generic flag: the library listing leaves the outputs of such a job out. The library does
    # not know why a job is hidden (the studio hides the takes it renders, S4b-4); a direct read
    # of the output by its owner is unaffected.
    hidden_from_library: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    generation_type: Mapped[GenerationType] = mapped_column(String(20), index=True, nullable=False)

    # Generation parameters
    aspect_ratio: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # Prompts
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    enhanced_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    negative_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Analytics (populated on completion or by background job)
    theme_detected: Mapped[str | None] = mapped_column(String(100), index=True, nullable=True)
    theme_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    is_nsfw: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_minor_suspected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Billing
    token_cost: Mapped[int | None] = mapped_column(Integer, nullable=True)
    debit_transaction_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("token_transactions.id"),
        nullable=True,
    )

    # --- Lineage: remix tracking ---
    source_job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    source_output_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "generation_outputs.id",
            name="fk_generation_jobs_source_output",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
    )

    input_image_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_images.id", ondelete="SET NULL"),
        nullable=True,
    )

    # GPU session link (Aisha jobs only; NULL for Grok jobs)
    # See ck_generation_jobs_aisha_has_session in __table_args__ below.
    gpu_session_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("gpu_sessions.id", ondelete="SET NULL"),
        nullable=True,
        index=False,  # partial index defined in migration 006
    )

    # External provider tracking
    # For Grok: stores request_id (for video polling)
    # For Aisha: stores ComfyUI prompt_id
    external_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Relationships
    user: Mapped[User] = relationship(
        "User",
        back_populates="generation_jobs",
    )
    gpu_session: Mapped[GpuSession | None] = relationship(
        "GpuSession",
        foreign_keys="GenerationJob.gpu_session_id",
        lazy="raise_on_sql",  # force explicit eager loading — prevents async lazy-load bugs
        uselist=False,
    )
    outputs: Mapped[list[GenerationOutput]] = relationship(
        "GenerationOutput",
        back_populates="job",
        cascade="all, delete-orphan",
        foreign_keys="GenerationOutput.job_id",
    )
    source_job: Mapped[GenerationJob | None] = relationship(
        "GenerationJob",
        remote_side="GenerationJob.id",
        foreign_keys="GenerationJob.source_job_id",
        uselist=False,
    )
    source_output: Mapped[GenerationOutput | None] = relationship(
        "GenerationOutput",
        foreign_keys="GenerationJob.source_output_id",
        uselist=False,
        overlaps="job",
    )
    input_image: Mapped[UserImage | None] = relationship(
        "UserImage",
        foreign_keys="GenerationJob.input_image_id",
        uselist=False,
        overlaps="generation_outputs",
    )
    sources: Mapped[list[GenerationJobSource]] = relationship(
        "GenerationJobSource",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="GenerationJobSource.position",
        foreign_keys="GenerationJobSource.job_id",
    )

    __table_args__ = (
        CheckConstraint(
            "(finalization_claim_token IS NULL) = (finalization_lease_expires_at IS NULL)",
            name="ck_generation_jobs_finalization_claim_pair",
        ),
        CheckConstraint(
            "(provider != 'aisha') OR (gpu_session_id IS NOT NULL)",
            name="ck_generation_jobs_aisha_has_session",
        ),
        CheckConstraint(
            "NOT (is_deleted AND status IN ('pending', 'queued', 'running'))",
            name="ck_generation_jobs_not_deleted_in_flight",
        ),
        Index(
            "ix_generation_jobs_gpu_session_id_status",
            "gpu_session_id",
            "status",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("ix_generation_jobs_user_status", "user_id", "status"),
        Index("ix_generation_jobs_user_created", "user_id", "created_at"),
        Index("ix_generation_jobs_provider_status", "provider", "status"),
        Index(
            "ix_generation_jobs_finalization_lease",
            "finalization_lease_expires_at",
            postgresql_where=text("finalization_claim_token IS NOT NULL"),
        ),
        Index("ix_generation_jobs_gallery", "user_id", "product_id", "status", "created_at"),
        Index(
            "ix_generation_jobs_deleted",
            "user_id",
            "is_deleted",
            postgresql_where=text("is_deleted = TRUE"),
        ),
    )

    def __repr__(self) -> str:
        return f"<GenerationJob {self.id} user={self.user_id} status={self.status}>"


class GenerationJobSource(Base):
    """An ordered owned-library asset used as input to a generation job.

    The denormalized reference is retained when a source asset is deleted;
    nullable foreign keys then make the missing source explicit without
    rewriting the historical generation request.
    """

    __tablename__ = "generation_job_sources"

    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Product scope is deliberately duplicated from the job to make every
    # table independently scoped, as required by the multi-product model.
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_upload_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_images.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_output_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "generation_outputs.id",
            name="fk_generation_job_sources_source_output_id",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
    )
    asset_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    media_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)

    job: Mapped[GenerationJob] = relationship(
        "GenerationJob",
        back_populates="sources",
        foreign_keys=[job_id],
    )

    __table_args__ = (
        CheckConstraint(
            "NOT (source_upload_id IS NOT NULL AND source_output_id IS NOT NULL)",
            name="ck_generation_job_sources_single_source",
        ),
        Index("ix_generation_job_sources_product_job", "product_id", "job_id"),
        Index("ix_generation_job_sources_source_upload_id", "source_upload_id"),
        Index("ix_generation_job_sources_source_output_id", "source_output_id"),
    )


class GenerationOutput(Base):
    """Tracks generated output images in R2 storage.

    Each generation job can produce multiple output images.
    Outputs are linked to their source job and optionally to input images.
    """

    __tablename__ = "generation_outputs"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )

    product_id: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
    )

    # Optional link to input image (for i2i)
    input_image_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_images.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Storage location
    storage_key: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        unique=True,
    )

    # File metadata
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    format: Mapped[str] = mapped_column(String(10), nullable=False)

    # Thumbnail flag — True for derived previews (image thumbnails, video poster frames)
    is_thumbnail: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    # Size discriminator for thumbnail rows. NULL on full rows.
    # Values match ThumbnailSpec.max_edge (e.g. 150=sm, 512=md).
    thumbnail_max_edge: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Output index (for batch generation)
    output_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Dimensions (nullable; populated for both full and thumbnail rows)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Measured provider duration for video outputs; unknown and image values stay NULL.
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Self-referential FK: thumbnail → full output (ON DELETE CASCADE)
    parent_output_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_outputs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )

    # Relationships
    user: Mapped[User] = relationship(
        "User",
        back_populates="generation_outputs",
    )
    job: Mapped[GenerationJob] = relationship(
        "GenerationJob",
        foreign_keys="GenerationOutput.job_id",
        back_populates="outputs",
    )
    input_image: Mapped[UserImage | None] = relationship(
        "UserImage",
        back_populates="generation_outputs",
        foreign_keys=[input_image_id],
    )
    # Self-referential: a full output has many derivatives (thumbnails/previews).
    derivatives: Mapped[list[GenerationOutput]] = relationship(
        "GenerationOutput",
        backref=backref("parent", remote_side="GenerationOutput.id"),
        cascade="all, delete-orphan",
        single_parent=True,
        foreign_keys="GenerationOutput.parent_output_id",
    )

    __table_args__ = (
        Index("ix_generation_outputs_job", "job_id"),
        Index("ix_generation_outputs_user_created", "user_id", "created_at"),
        Index("ix_generation_outputs_cleanup", "expires_at"),
        Index("ix_generation_outputs_thumbnail", "job_id", "is_thumbnail"),
        Index(
            "uq_generation_outputs_full_job_index",
            "job_id",
            "output_index",
            unique=True,
            postgresql_where=text("is_thumbnail = FALSE"),
        ),
        Index(
            "uq_generation_outputs_thumbnail_parent_bucket",
            "parent_output_id",
            "thumbnail_max_edge",
            unique=True,
            postgresql_where=text(
                "is_thumbnail = TRUE "
                "AND parent_output_id IS NOT NULL "
                "AND thumbnail_max_edge IS NOT NULL"
            ),
        ),
    )

    def __repr__(self) -> str:
        return f"<GenerationOutput {self.id} job={self.job_id} index={self.output_index}>"


class GenerationMaterializationAttempt(Base):
    """Durable record of a remote video R2 materialization attempt.

    Planned keys are written before the first upload.  A later worker can
    therefore reconcile a crash or cancellation without an in-memory list.
    """

    __tablename__ = "generation_materialization_attempts"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    claim_token: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, server_default=text("'planned'"))
    planned_storage_keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    uploaded_storage_keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    reconciliation_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('planned', 'uploading', 'committed', 'cleanup_pending', 'cleaned', 'ambiguous')",
            name="ck_generation_materialization_attempt_state",
        ),
        Index(
            "ix_generation_materialization_attempts_reconcile",
            "product_id",
            "state",
            "updated_at",
            postgresql_where=text(
                "state IN ('planned', 'uploading', 'cleanup_pending', 'ambiguous')"
            ),
        ),
    )


class StorageCleanupRecord(Base):
    """Outbox item for an object that may be deleted only after DB commit."""

    __tablename__ = "storage_cleanup_records"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    reason: Mapped[str] = mapped_column(String(80), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("state IN ('pending', 'deleted')", name="ck_storage_cleanup_records_state"),
        Index(
            "ix_storage_cleanup_records_pending",
            "product_id",
            "created_at",
            postgresql_where=text("state = 'pending'"),
        ),
    )
