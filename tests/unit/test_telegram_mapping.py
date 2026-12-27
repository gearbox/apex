"""Unit tests for the pure ops-event -> Telegram-message mapping module."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import msgspec
import pytest

from src.api.schemas.ops_events import (
    FeedbackSubmittedOpsPayload,
    GenerationCreatedOpsPayload,
    GenerationFailedOpsPayload,
    GpuNodeStartedOpsPayload,
    HealthTransitionOpsPayload,
    OpsEventEnvelope,
    OpsEventType,
    PushSubscriptionsCleanupFailedOpsPayload,
    SignupBonusHeldOpsPayload,
    TokenRevocationFailedOpsPayload,
    UserRegisteredOpsPayload,
    VideoTaskOrphanedOpsPayload,
    VideoTaskReceiptUnrecordedOpsPayload,
)
from src.api.services.generation.provider_failures import ProviderFailure, ProviderFailureKind
from src.api.services.telegram.mapping import map_ops_event
from src.core.enums import NotificationClass

_encoder = msgspec.json.Encoder()


def _envelope(event_type: OpsEventType, product_id: str, payload: object) -> OpsEventEnvelope:
    return OpsEventEnvelope(
        event_type=event_type,
        product_id=product_id,
        payload=msgspec.Raw(_encoder.encode(payload)),
        timestamp=datetime.now(UTC),
        event_id="evt-1",
    )


class TestUserRegistered:
    def test_maps_class_product_tag_and_id(self) -> None:
        user_id = uuid4()
        envelope = _envelope(
            OpsEventType.USER_REGISTERED, "vex", UserRegisteredOpsPayload(user_id=user_id)
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.USER_REGISTERED
        assert notification.product_id == "vex"
        assert "[vex]" in notification.text
        assert str(user_id) in notification.text


class TestGenerationCreated:
    def test_maps_provider_and_generation_type(self) -> None:
        job_id = uuid4()
        envelope = _envelope(
            OpsEventType.GENERATION_CREATED,
            "synthara",
            GenerationCreatedOpsPayload(
                job_id=job_id, user_id=uuid4(), provider="grok", generation_type="t2i"
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.GENERATION_CREATED
        assert "[synthara]" in notification.text
        assert str(job_id) in notification.text
        assert "grok/t2i" in notification.text


class TestGenerationFailed:
    def test_maps_class_and_text(self) -> None:
        job_id = uuid4()
        envelope = _envelope(
            OpsEventType.GENERATION_FAILED,
            "vex",
            GenerationFailedOpsPayload(
                job_id=job_id, user_id=uuid4(), provider="aisha", generation_type="i2v"
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.GENERATION_FAILED
        assert "Generation failed" in notification.text
        assert "aisha/i2v" in notification.text

    def test_authentication_failure_uses_dedicated_notification_class(self) -> None:
        envelope = _envelope(
            OpsEventType.GENERATION_FAILED,
            "vex",
            GenerationFailedOpsPayload(
                job_id=uuid4(),
                user_id=uuid4(),
                provider="grok",
                generation_type="t2i",
                failure_code=ProviderFailure.public_code_for_kind(
                    ProviderFailureKind.AUTHENTICATION_FAILED
                ),
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class is NotificationClass.PROVIDER_AUTHENTICATION_FAILED
        assert "Provider authentication failed" in notification.text
        assert "API key" in notification.text
        assert "all generations for this provider are failing" in notification.text

    def test_non_auth_failure_keeps_generation_failed_class(self) -> None:
        envelope = _envelope(
            OpsEventType.GENERATION_FAILED,
            "vex",
            GenerationFailedOpsPayload(
                job_id=uuid4(),
                user_id=uuid4(),
                provider="grok",
                generation_type="t2i",
                failure_code=ProviderFailure.public_code_for_kind(
                    ProviderFailureKind.PROVIDER_UNAVAILABLE
                ),
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class is NotificationClass.GENERATION_FAILED


class TestGpuNodeStarted:
    def test_maps_session_and_model_type(self) -> None:
        session_id = uuid4()
        envelope = _envelope(
            OpsEventType.GPU_NODE_STARTED,
            "vex",
            GpuNodeStartedOpsPayload(
                session_id=session_id, user_id=uuid4(), model_type="aisha-image"
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.GPU_NODE_STARTED
        assert str(session_id) in notification.text
        assert "aisha-image" in notification.text


class TestHealthTransitions:
    def test_degraded_uses_platform_tag_and_class(self) -> None:
        envelope = _envelope(
            OpsEventType.HEALTH_SUBSYSTEM_DEGRADED,
            "platform",
            HealthTransitionOpsPayload(
                subsystem="redis",
                previous_status="healthy",
                current_status="degraded",
                overall_status="degraded",
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.HEALTH_DEGRADED
        assert "[platform]" in notification.text
        assert "Health degraded" in notification.text
        assert "healthy" in notification.text
        assert "degraded" in notification.text

    def test_restored_uses_restored_class(self) -> None:
        envelope = _envelope(
            OpsEventType.HEALTH_SUBSYSTEM_RESTORED,
            "platform",
            HealthTransitionOpsPayload(
                subsystem="redis",
                previous_status="unhealthy",
                current_status="healthy",
                overall_status="healthy",
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.HEALTH_RESTORED
        assert "Health restored" in notification.text


class TestTokenRevocationFailed:
    def test_maps_class_user_id_and_op(self) -> None:
        user_id = uuid4()
        envelope = _envelope(
            OpsEventType.TOKEN_REVOCATION_FAILED,
            "platform",
            TokenRevocationFailedOpsPayload(user_id=user_id, op="logout_all"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.TOKEN_REVOCATION_FAILED
        assert "[platform]" in notification.text
        assert str(user_id) in notification.text
        assert "logout_all" in notification.text
        assert "remain valid until they expire" in notification.text

    def test_token_reuse_op_is_rendered_verbatim(self) -> None:
        """`op` is interpolated as-is — the more urgent `token_reuse_detected`
        case must be distinguishable in the rendered text from a routine
        `logout_all`, since it's a materially more serious situation."""
        envelope = _envelope(
            OpsEventType.TOKEN_REVOCATION_FAILED,
            "platform",
            TokenRevocationFailedOpsPayload(user_id=uuid4(), op="token_reuse_detected"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "token_reuse_detected" in notification.text

    def test_op_is_html_escaped(self) -> None:
        envelope = _envelope(
            OpsEventType.TOKEN_REVOCATION_FAILED,
            "platform",
            TokenRevocationFailedOpsPayload(user_id=uuid4(), op="<script>alert(1)</script>"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "<script>" not in notification.text
        assert "&lt;script&gt;" in notification.text


class TestPushSubscriptionsCleanupFailed:
    def test_maps_class_user_id_and_op(self) -> None:
        user_id = uuid4()
        envelope = _envelope(
            OpsEventType.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED,
            "platform",
            PushSubscriptionsCleanupFailedOpsPayload(user_id=user_id, op="logout_all"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert (
            notification.notification_class == NotificationClass.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED
        )
        assert "[platform]" in notification.text
        assert str(user_id) in notification.text
        assert "logout_all" in notification.text
        assert "not" in notification.text.lower()

    def test_token_reuse_op_is_rendered_verbatim(self) -> None:
        """Same reasoning as TestTokenRevocationFailed — `op` must be
        distinguishable in the rendered text so an operator can tell a
        routine `logout_all` apart from `token_reuse_detected`."""
        envelope = _envelope(
            OpsEventType.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED,
            "platform",
            PushSubscriptionsCleanupFailedOpsPayload(user_id=uuid4(), op="token_reuse_detected"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "token_reuse_detected" in notification.text

    def test_op_is_html_escaped(self) -> None:
        envelope = _envelope(
            OpsEventType.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED,
            "platform",
            PushSubscriptionsCleanupFailedOpsPayload(
                user_id=uuid4(), op="<script>alert(1)</script>"
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "<script>" not in notification.text
        assert "&lt;script&gt;" in notification.text


class TestHtmlEscaping:
    @pytest.mark.parametrize(
        "raw",
        [
            "<script>alert(1)</script>",
            "a & b < c > d",
        ],
    )
    def test_injected_strings_are_escaped(self, raw: str) -> None:
        envelope = _envelope(
            OpsEventType.HEALTH_SUBSYSTEM_DEGRADED,
            raw,
            HealthTransitionOpsPayload(
                subsystem=raw,
                previous_status=raw,
                current_status=raw,
                overall_status=raw,
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "<script>" not in notification.text
        assert notification.text.count("&lt;") >= 1 or notification.text.count("&amp;") >= 1


class TestUnknownEventType:
    def test_unknown_event_type_maps_to_none(self) -> None:
        # Simulates a rolling-deploy scenario: a newer publisher emits an
        # event_type this dispatcher version doesn't recognize yet. msgspec
        # Struct construction (unlike decode) doesn't validate enum
        # membership, so this mirrors what a forward-incompatible decode
        # would produce.
        envelope = OpsEventEnvelope(
            event_type="ops.some_future.event_type",  # type: ignore[arg-type]
            product_id="vex",
            payload=msgspec.Raw(_encoder.encode(UserRegisteredOpsPayload(user_id=uuid4()))),
            timestamp=datetime.now(UTC),
            event_id="evt-1",
        )

        assert map_ops_event(envelope) is None


class TestFeedbackSubmitted:
    """Feedback C4 — IDs/enums only, every value escaped, job line iff job_id."""

    def test_maps_ids_with_job_line(self) -> None:
        report_id, user_id, job_id = uuid4(), uuid4(), uuid4()
        envelope = _envelope(
            OpsEventType.FEEDBACK_SUBMITTED,
            "vex",
            FeedbackSubmittedOpsPayload(
                report_id=report_id, user_id=user_id, category="billing", job_id=job_id
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.FEEDBACK_SUBMITTED
        assert notification.product_id == "vex"
        assert notification.text == (
            "[vex] 📨 <b>New feedback</b> · <code>billing</code>\n"
            f"report <code>{report_id}</code>\n"
            f"user <code>{user_id}</code>\n"
            f"job <code>{job_id}</code>"
        )

    def test_no_job_line_without_job_id(self) -> None:
        envelope = _envelope(
            OpsEventType.FEEDBACK_SUBMITTED,
            "synthara",
            FeedbackSubmittedOpsPayload(report_id=uuid4(), user_id=uuid4(), category="bug"),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "job" not in notification.text
        assert notification.text.count("\n") == 2

    def test_escapes_every_interpolated_value(self) -> None:
        envelope = _envelope(
            OpsEventType.FEEDBACK_SUBMITTED,
            "<p&>",
            FeedbackSubmittedOpsPayload(
                report_id=uuid4(), user_id=uuid4(), category="<script>&amp", job_id=None
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "[&lt;p&amp;&gt;]" in notification.text
        assert "<code>&lt;script&gt;&amp;amp</code>" in notification.text
        assert "<script>" not in notification.text
        assert "<p&>" not in notification.text


class TestVideoTaskReceipts:
    """R3 — orphaned / unrecorded video tasks: IDs and enums only, product-scoped."""

    def test_orphaned_cancelled(self) -> None:
        job_id, user_id = uuid4(), uuid4()
        envelope = _envelope(
            OpsEventType.VIDEO_TASK_ORPHANED,
            "vex",
            VideoTaskOrphanedOpsPayload(
                provider="alibaba",
                external_task_id="task-1",
                job_id=job_id,
                user_id=user_id,
                model="wan3.0-video",
                token_cost=40,
                resolution="cancelled",
                upstream_status="PENDING",
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.VIDEO_TASK_ORPHANED
        assert notification.product_id == "vex"
        assert "task <code>task-1</code>" in notification.text
        assert "cancelled upstream" in notification.text
        assert "the user was not charged" in notification.text

    def test_orphaned_absorbed_points_at_the_provider_console(self) -> None:
        envelope = _envelope(
            OpsEventType.VIDEO_TASK_ORPHANED,
            "vex",
            VideoTaskOrphanedOpsPayload(
                provider="grok",
                external_task_id="req-<1>",
                job_id=uuid4(),
                user_id=uuid4(),
                model="grok-imagine-video",
                token_cost=10,
                resolution="absorbed",
                upstream_status="done",
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert "provider console" in notification.text
        assert "req-&lt;1&gt;" in notification.text
        assert "req-<1>" not in notification.text

    def test_receipt_unrecorded_carries_the_task_id(self) -> None:
        envelope = _envelope(
            OpsEventType.VIDEO_TASK_RECEIPT_UNRECORDED,
            "synthara",
            VideoTaskReceiptUnrecordedOpsPayload(
                provider="alibaba",
                external_task_id="task-9",
                job_id=uuid4(),
                user_id=uuid4(),
                model="wan3.0-video",
            ),
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.VIDEO_TASK_RECEIPT_UNRECORDED
        assert "<code>task-9</code>" in notification.text
        assert "by hand" in notification.text

    def test_both_classes_are_product_scoped_and_catalogued(self) -> None:
        from src.api.services.admin_notifications import _CATALOG_DESCRIPTIONS
        from src.core.enums import PLATFORM_SCOPED_NOTIFICATION_CLASSES

        for cls in (
            NotificationClass.VIDEO_TASK_ORPHANED,
            NotificationClass.VIDEO_TASK_RECEIPT_UNRECORDED,
        ):
            assert cls not in PLATFORM_SCOPED_NOTIFICATION_CLASSES
            assert _CATALOG_DESCRIPTIONS[cls]


class TestSignupBonusHeld:
    def test_maps_the_limit_to_an_alert_that_says_what_to_do(self) -> None:
        envelope = _envelope(
            OpsEventType.SIGNUP_BONUS_HELD, "synthara", SignupBonusHeldOpsPayload(daily_limit=100)
        )

        notification = map_ops_event(envelope)

        assert notification is not None
        assert notification.notification_class == NotificationClass.SIGNUP_BONUS_HELD
        assert notification.product_id == "synthara"
        assert "daily limit reached: <b>100</b>" in notification.text
        assert "release it" in notification.text

    def test_the_class_is_product_scoped_and_catalogued(self) -> None:
        from src.api.services.admin_notifications import _CATALOG_DESCRIPTIONS
        from src.core.enums import PLATFORM_SCOPED_NOTIFICATION_CLASSES

        assert NotificationClass.SIGNUP_BONUS_HELD not in PLATFORM_SCOPED_NOTIFICATION_CLASSES
        assert _CATALOG_DESCRIPTIONS[NotificationClass.SIGNUP_BONUS_HELD]
