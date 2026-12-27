"""Pure ops-event -> Telegram-message mapping. Mirrors push_mapping.py.

No I/O — feed it a decoded ``OpsEventEnvelope`` and get back an
``OpsNotification`` (send it) or ``None`` (skip, e.g. an unknown event_type
during a rolling deploy). Unit-testable in complete isolation from
``TelegramDispatcher``/Redis/Telegram.
"""

from __future__ import annotations

import msgspec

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
from src.api.services.telegram.html import escape
from src.core.enums import NotificationClass


class OpsNotification(msgspec.Struct, kw_only=True):
    notification_class: NotificationClass
    product_id: str
    text: str  # final HTML message, ready to send as-is


def map_ops_event(envelope: OpsEventEnvelope) -> OpsNotification | None:
    """Map a decoded OpsEventEnvelope to a Telegram notification, or None to skip."""
    if envelope.event_type is OpsEventType.USER_REGISTERED:
        return _map_user_registered(envelope)
    if envelope.event_type is OpsEventType.GENERATION_CREATED:
        return _map_generation_created(envelope)
    if envelope.event_type is OpsEventType.GENERATION_FAILED:
        return _map_generation_failed(envelope)
    if envelope.event_type is OpsEventType.GPU_NODE_STARTED:
        return _map_gpu_node_started(envelope)
    if envelope.event_type is OpsEventType.HEALTH_SUBSYSTEM_DEGRADED:
        return _map_health_transition(
            envelope,
            notification_class=NotificationClass.HEALTH_DEGRADED,
            headline="Health degraded",
            icon="🔻",
        )
    if envelope.event_type is OpsEventType.HEALTH_SUBSYSTEM_RESTORED:
        return _map_health_transition(
            envelope,
            notification_class=NotificationClass.HEALTH_RESTORED,
            headline="Health restored",
            icon="✅",
        )
    if envelope.event_type is OpsEventType.TOKEN_REVOCATION_FAILED:
        return _map_token_revocation_failed(envelope)
    if envelope.event_type is OpsEventType.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED:
        return _map_push_subscriptions_cleanup_failed(envelope)
    if envelope.event_type is OpsEventType.FEEDBACK_SUBMITTED:
        return _map_feedback_submitted(envelope)
    if envelope.event_type is OpsEventType.VIDEO_TASK_ORPHANED:
        return _map_video_task_orphaned(envelope)
    if envelope.event_type is OpsEventType.VIDEO_TASK_RECEIPT_UNRECORDED:
        return _map_video_task_receipt_unrecorded(envelope)
    if envelope.event_type is OpsEventType.SIGNUP_BONUS_HELD:
        return _map_signup_bonus_held(envelope)
    return None


def _tag(product_id: str) -> str:
    return f"[{escape(product_id)}]"


def _map_user_registered(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=UserRegisteredOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🆕 <b>New registration</b>\n"
        f"user <code>{escape(str(payload.user_id))}</code>"
    )
    return OpsNotification(
        notification_class=NotificationClass.USER_REGISTERED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_generation_created(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=GenerationCreatedOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🎨 <b>New generation</b>\n"
        f"job <code>{escape(str(payload.job_id))}</code> · "
        f"{escape(payload.provider)}/{escape(payload.generation_type)}"
    )
    return OpsNotification(
        notification_class=NotificationClass.GENERATION_CREATED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_generation_failed(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=GenerationFailedOpsPayload)
    auth_failure = payload.failure_code == ProviderFailure.public_code_for_kind(
        ProviderFailureKind.AUTHENTICATION_FAILED
    )
    failure_detail = ""
    notification_class = NotificationClass.GENERATION_FAILED
    if auth_failure:
        failure_detail = (
            "\n"
            f"<b>Provider authentication failed</b>: {escape(payload.provider)} rejected its "
            "API key; all generations for this provider are failing until the credentials are fixed"
        )
        notification_class = NotificationClass.PROVIDER_AUTHENTICATION_FAILED
    text = (
        f"{_tag(envelope.product_id)} ❌ <b>Generation failed</b>\n"
        f"job <code>{escape(str(payload.job_id))}</code> · "
        f"{escape(payload.provider)}/{escape(payload.generation_type)}{failure_detail}"
    )
    return OpsNotification(
        notification_class=notification_class,
        product_id=envelope.product_id,
        text=text,
    )


def _map_gpu_node_started(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=GpuNodeStartedOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🖥 <b>GPU node started</b>\n"
        f"session <code>{escape(str(payload.session_id))}</code> · {escape(payload.model_type)}"
    )
    return OpsNotification(
        notification_class=NotificationClass.GPU_NODE_STARTED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_health_transition(
    envelope: OpsEventEnvelope,
    *,
    notification_class: NotificationClass,
    headline: str,
    icon: str,
) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=HealthTransitionOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} {icon} <b>{headline}</b>\n"
        f"{escape(payload.subsystem)}: {escape(payload.previous_status)} → "
        f"{escape(payload.current_status)}\n"
        f"overall: <b>{escape(payload.overall_status)}</b>"
    )
    return OpsNotification(
        notification_class=notification_class,
        product_id=envelope.product_id,
        text=text,
    )


def _map_token_revocation_failed(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=TokenRevocationFailedOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🚨 <b>Token revocation failed</b>\n"
        f"user <code>{escape(str(payload.user_id))}</code> · op: <code>{escape(payload.op)}</code>\n"
        f"bulk access-token revocation could not reach Redis — this user's existing "
        f"access tokens and content cookies remain valid until they expire"
    )
    return OpsNotification(
        notification_class=NotificationClass.TOKEN_REVOCATION_FAILED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_push_subscriptions_cleanup_failed(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=PushSubscriptionsCleanupFailedOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🚨 <b>Push subscription cleanup failed</b>\n"
        f"user <code>{escape(str(payload.user_id))}</code> · op: <code>{escape(payload.op)}</code>\n"
        f"push subscriptions were <b>not</b> deleted — devices that should have been "
        f"unsubscribed may still receive notifications"
    )
    return OpsNotification(
        notification_class=NotificationClass.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_feedback_submitted(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=FeedbackSubmittedOpsPayload)
    job_line = "" if payload.job_id is None else f"\njob <code>{escape(str(payload.job_id))}</code>"
    text = (
        f"{_tag(envelope.product_id)} 📨 <b>New feedback</b> · "
        f"<code>{escape(payload.category)}</code>\n"
        f"report <code>{escape(str(payload.report_id))}</code>\n"
        f"user <code>{escape(str(payload.user_id))}</code>{job_line}"
    )
    return OpsNotification(
        notification_class=NotificationClass.FEEDBACK_SUBMITTED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_video_task_orphaned(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=VideoTaskOrphanedOpsPayload)
    cancelled = payload.resolution == "cancelled"
    outcome = (
        "task was cancelled upstream"
        if cancelled
        else "task could not be cancelled and may still bill the provider account — "
        "audit it in the provider console"
    )
    status_line = (
        ""
        if payload.upstream_status is None
        else f" · upstream: <code>{escape(payload.upstream_status)}</code>"
    )
    text = (
        f"{_tag(envelope.product_id)} {'🧹' if cancelled else '⚠️'} <b>Orphaned video task</b>\n"
        f"{escape(payload.provider)} task <code>{escape(payload.external_task_id)}</code>"
        f"{status_line}\n"
        f"job <code>{escape(str(payload.job_id))}</code> · "
        f"user <code>{escape(str(payload.user_id))}</code>\n"
        f"{outcome}; the user was not charged"
    )
    return OpsNotification(
        notification_class=NotificationClass.VIDEO_TASK_ORPHANED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_video_task_receipt_unrecorded(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=VideoTaskReceiptUnrecordedOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} 🚨 <b>Video task receipt not recorded</b>\n"
        f"{escape(payload.provider)} task <code>{escape(payload.external_task_id)}</code>\n"
        f"job <code>{escape(str(payload.job_id))}</code> · "
        f"user <code>{escape(str(payload.user_id))}</code>\n"
        f"the task is accepted upstream but untracked — cancel or audit it by hand"
    )
    return OpsNotification(
        notification_class=NotificationClass.VIDEO_TASK_RECEIPT_UNRECORDED,
        product_id=envelope.product_id,
        text=text,
    )


def _map_signup_bonus_held(envelope: OpsEventEnvelope) -> OpsNotification:
    payload = msgspec.json.decode(envelope.payload, type=SignupBonusHeldOpsPayload)
    text = (
        f"{_tag(envelope.product_id)} ⏸ <b>Sign-up bonuses on hold</b>\n"
        f"the limit of {payload.daily_limit} bonuses in 24 hours is reached. New users can sign "
        f"up, but their bonus waits until you release it in the admin panel"
    )
    return OpsNotification(
        notification_class=NotificationClass.SIGNUP_BONUS_HELD,
        product_id=envelope.product_id,
        text=text,
    )
