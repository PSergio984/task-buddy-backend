"""Background work: transactional email, push notifications, reminder sweeps.

Email delivery contract (best-effort per ADR 0001,
``docs/adr/0001-in-process-background-execution.md``):

- One chain pass per send event: Brevo API first, then the SMTP fallback.
  No retries and no durable queue — an in-flight send lost to a
  deploy/restart is accepted.
- When the whole chain exhausts, log EXACTLY ONE structured ERROR line:
  ``email delivery chain exhausted class=<class> to=<redacted>
  channels=brevo,smtp``. Fields: email class (confirmation /
  password_reset / password_changed), PII-redacted recipient (via
  :func:`app.logging_conf.obfuscated` plus ``extra={"email": ...}`` so
  ``EmailObfuscationFilter`` rewrites it), channels tried. An
  intermediate Brevo-stage failure stays WARNING.
- Recovery is user-driven, never system-retried:
  - Confirmation email: ``POST /api/v1/users/resend-confirmation``
    re-issues the link for an existing, unconfirmed account.
  - Password reset: ``POST /api/v1/users/forgot-password`` re-issues a
    reset email.

The outbox-table escape hatch (guaranteed delivery swept by the lifespan
loops) remains DEFERRED unless deliverability complaints arrive — do not
build it here.
"""

import asyncio
import json
import logging
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import urlparse

import httpx
from pywebpush import WebPushException, webpush
from sqlalchemy import delete, exists, select

from app.config import config
from app.database import AsyncSessionLocal
from app.logging_conf import obfuscated
from app.models.notification import Notification, NotificationType, PushSubscription
from app.models.task import Task
from app.models.user import User

logger = logging.getLogger(__name__)


class APIResponseError(Exception):
    pass


def _is_valid_url(url: str | None) -> bool:
    """Helper to validate that a URL starts with https://."""
    return bool(url and url.startswith("https://"))


async def send_brevo_email(
    to_email: str, subject: str, text_body: str, html_body: str | None = None
) -> httpx.Response:
    mail_url = config.MAIL_URL
    if not _is_valid_url(mail_url):
        raise APIResponseError(f"Invalid MAIL_URL: {mail_url}. Must start with https://")
    # Assert for type checker narrowing (mail_url is now guaranteed to be str)
    assert mail_url is not None

    if not config.MAIL_API_KEY:
        raise APIResponseError("Missing MAIL_API_KEY for Brevo transactional email")
    if not config.MAIL_FROM_EMAIL:
        raise APIResponseError("Missing MAIL_FROM_EMAIL for Brevo transactional email")

    payload = {
        "sender": {"email": config.MAIL_FROM_EMAIL, "name": config.MAIL_FROM_NAME},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": text_body,
    }
    if html_body:
        payload["htmlContent"] = html_body

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            mail_url,
            headers={
                "api-key": config.MAIL_API_KEY,
                "accept": "application/json",
                "content-type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()
        return response


def send_smtp_email(
    to_email: str, subject: str, text_body: str, html_body: str | None = None
) -> None:
    if not config.MAIL_SMTP_HOST:
        raise APIResponseError("Missing MAIL_SMTP_HOST for Brevo SMTP transactional email")
    if not config.MAIL_SMTP_USERNAME:
        raise APIResponseError("Missing MAIL_SMTP_USERNAME for Brevo SMTP transactional email")
    if not config.MAIL_SMTP_PASSWORD:
        raise APIResponseError("Missing MAIL_SMTP_PASSWORD for Brevo SMTP transactional email")
    if not config.MAIL_FROM_EMAIL:
        raise APIResponseError("Missing MAIL_FROM_EMAIL for Brevo SMTP transactional email")

    message = EmailMessage()
    message["From"] = f"{config.MAIL_FROM_NAME} <{config.MAIL_FROM_EMAIL}>"
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(text_body)

    if html_body:
        message.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    # Explicitly enforce TLS 1.2 or higher for security compliance
    context.minimum_version = ssl.TLSVersion.TLSv1_2

    with smtplib.SMTP(config.MAIL_SMTP_HOST, config.MAIL_SMTP_PORT, timeout=5) as smtp:
        if config.MAIL_SMTP_USE_TLS:
            smtp.starttls(context=context)
        smtp.login(config.MAIL_SMTP_USERNAME, config.MAIL_SMTP_PASSWORD)
        smtp.send_message(message)


def _get_confirmation_content(
    to_email: str,
    subject: str | None,
    body: str | None,
    confirmation_url: str | None,
) -> tuple[str, str]:
    """Helper to generate subject and body from confirmation URL or direct inputs."""
    if confirmation_url:
        subject = subject or "Successfully signed up - Confirm your email for Task Buddy"
        body = (
            body
            or f"Hi {to_email}, please confirm your email by clicking the following link: {confirmation_url}"
        )

    if subject is None or body is None:
        raise ValueError("Either confirmation_url or subject and body must be provided")

    return subject, body


async def _send_confirmation_email_async(
    to_email: str,
    subject: str | None = None,
    body: str | None = None,
    confirmation_url: str | None = None,
    *,
    suppress_exceptions: bool = False,
) -> None:
    """Internal async implementation of confirmation email sending."""
    from app.libs.email_templates import get_confirmation_html

    try:
        final_subject, text_body = _get_confirmation_content(
            to_email, subject, body, confirmation_url
        )
        html_body = get_confirmation_html(confirmation_url) if confirmation_url else None
    except ValueError:
        if suppress_exceptions:
            logger.error("Invalid call to send_confirmation_email: missing content")
            return
        raise

    # 1. Try Brevo API (Faster and more reliable on cloud platforms like Render)
    try:
        await send_brevo_email(to_email, final_subject, text_body, html_body)
        return
    except Exception:
        logger.warning(
            "Brevo API email failed for %s; falling back to SMTP",
            obfuscated(to_email),
            exc_info=True,
        )

    # 2. Try SMTP Fallback
    try:
        await asyncio.to_thread(send_smtp_email, to_email, final_subject, text_body, html_body)
    except Exception as smtp_error:
        # SC-4 contract: exactly ONE structured ERROR when the chain exhausts;
        # recipient is pre-redacted and also passed via extra so
        # EmailObfuscationFilter rewrites the field at the handler layer.
        logger.error(
            "email delivery chain exhausted class=%s to=%s channels=brevo,smtp",
            "confirmation",
            obfuscated(to_email),
            extra={"email": to_email},
        )
        if not suppress_exceptions:
            raise APIResponseError(
                "Failed to send confirmation email via Brevo API and SMTP"
            ) from smtp_error


def run_async_coroutine(coro):
    """
    Run an async coroutine from a synchronous context.

    Uses a plain threading.Thread instead of a ThreadPoolExecutor: on Python
    3.14 the running-loop binding lives in the task context, which executor
    threads COPY — asyncio.run there then raises 'cannot be called from a
    running event loop' (observed in prod: reminder loop -> sync wrapper).
    threading.Thread starts with a fresh context, so asyncio.run always gets
    a loop-free thread.
    """
    import threading

    results: list = []

    def _run() -> None:
        results.append(asyncio.run(coro))

    thread = threading.Thread(target=_run)
    thread.start()
    thread.join()
    return results[0]


def send_confirmation_email(
    to_email: str,
    subject: str | None = None,
    body: str | None = None,
    confirmation_url: str | None = None,
) -> None:
    """In-process confirmation email send (sync wrapper for BackgroundTasks)."""
    run_async_coroutine(
        _send_confirmation_email_async(
            to_email, subject, body, confirmation_url, suppress_exceptions=True
        )
    )


async def _send_password_reset_email_async(
    to_email: str,
    reset_url: str,
    *,
    suppress_exceptions: bool = False,
) -> None:
    """Internal async implementation of password reset email sending."""
    from app.libs.email_templates import get_password_reset_html

    subject = "Password Reset Request - Task Buddy"
    text_body = f"Hi, you requested a password reset. Please use the following link to reset your password: {reset_url}"
    html_body = get_password_reset_html(reset_url)

    # 1. Try Brevo API (Faster and more reliable on cloud platforms like Render)
    try:
        await send_brevo_email(to_email, subject, text_body, html_body)
        return
    except Exception:
        logger.warning(
            "Brevo API email failed for %s; falling back to SMTP",
            obfuscated(to_email),
            exc_info=True,
        )

    # 2. Try SMTP Fallback
    try:
        await asyncio.to_thread(send_smtp_email, to_email, subject, text_body, html_body)
    except Exception as smtp_error:
        # SC-4 contract: see _send_confirmation_email_async.
        logger.error(
            "email delivery chain exhausted class=%s to=%s channels=brevo,smtp",
            "password_reset",
            obfuscated(to_email),
            extra={"email": to_email},
        )
        if not suppress_exceptions:
            raise APIResponseError("Failed to send email via Brevo API and SMTP") from smtp_error


def send_password_reset_email(to_email: str, reset_url: str) -> None:
    """In-process password reset email send (sync wrapper for BackgroundTasks)."""
    run_async_coroutine(
        _send_password_reset_email_async(to_email, reset_url, suppress_exceptions=True)
    )


async def _send_password_changed_confirmation_async(
    to_email: str,
    *,
    suppress_exceptions: bool = False,
) -> None:
    """Internal async implementation of password changed confirmation email sending."""
    from app.libs.email_templates import get_password_changed_html

    subject = "Security Update: Password Changed - Task Buddy"
    text_body = f"Hi {to_email}, your Task Buddy password was successfully updated."
    html_body = get_password_changed_html(to_email)

    # 1. Try Brevo API (Faster and more reliable on cloud platforms like Render)
    try:
        await send_brevo_email(to_email, subject, text_body, html_body)
        return
    except Exception:
        logger.warning(
            "Brevo API email failed for %s; falling back to SMTP",
            obfuscated(to_email),
            exc_info=True,
        )

    # 2. Try SMTP Fallback
    try:
        await asyncio.to_thread(send_smtp_email, to_email, subject, text_body, html_body)
    except Exception as smtp_error:
        # SC-4 contract: see _send_confirmation_email_async.
        logger.error(
            "email delivery chain exhausted class=%s to=%s channels=brevo,smtp",
            "password_changed",
            obfuscated(to_email),
            extra={"email": to_email},
        )
        if not suppress_exceptions:
            raise APIResponseError("Failed to send email via Brevo API and SMTP") from smtp_error


def send_password_changed_confirmation(to_email: str) -> None:
    """In-process password-changed email send (sync wrapper for BackgroundTasks)."""
    run_async_coroutine(
        _send_password_changed_confirmation_async(to_email, suppress_exceptions=True)
    )


def process_reminders() -> None:
    """In-process reminder scan; the web lifespan loop calls the async core."""
    run_async_coroutine(_process_reminders_async())


def _get_notification_windows(now: datetime) -> list[dict]:
    """Define windows for scanning upcoming, due, and overdue tasks."""
    return [
        {
            "type": NotificationType.REMINDER_BEFORE,
            "start": now + timedelta(minutes=59),
            "end": now + timedelta(minutes=61),
            "title": "Upcoming Task: {title}",
            "message": "Your task '{title}' is due in 1 hour.",
        },
        {
            "type": NotificationType.REMINDER_DUE,
            "start": now - timedelta(minutes=1),
            "end": now + timedelta(minutes=1),
            "title": "Task Due Now: {title}",
            "message": "Your task '{title}' is due now.",
        },
        {
            "type": NotificationType.REMINDER_OVERDUE,
            "start": now - timedelta(hours=24, minutes=1),
            "end": now - timedelta(hours=23, minutes=59),
            "title": "Task Overdue: {title}",
            "message": "Your task '{title}' is 24 hours overdue.",
        },
    ]


async def _fetch_tasks_to_process(db, now: datetime) -> list[Task]:
    """Query tasks with due dates in the broadest possible range."""
    min_start = now - timedelta(hours=24, minutes=10)
    max_end = now + timedelta(minutes=70)

    stmt = select(Task).where(
        Task.completed.is_(False), Task.due_date >= min_start, Task.due_date <= max_end
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


def _redacted_endpoint(endpoint: str) -> str:
    """Keep scheme+host only; push endpoints embed capability secrets."""
    try:
        parsed = urlparse(endpoint)
        host = parsed.hostname
    except ValueError:
        return "<redacted>"
    if parsed.scheme and host:
        return f"{parsed.scheme}://{host}/..."
    return "<redacted>"


async def _prepare_notification_delivery(
    db, task: Task, window: dict
) -> tuple[int, str, str, str, str | None] | None:
    """Create the in-app notification row and snapshot delivery payload."""
    try:
        title = str(window["title"]).format(title=task.title)
        message = str(window["message"]).format(title=task.title)
    except Exception:
        logger.exception(f"Failed to format notification. Window: {window}, Task: {task.id}")
        return None

    action_url = f"/tasks/{task.id}"

    # 1. Create In-App Notification
    notification = Notification(
        user_id=task.user_id,
        task_id=task.id,
        type=window["type"],
        title=title,
        message=message,
        action_url=action_url,
    )
    db.add(notification)

    user_stmt = select(User.email).where(User.id == task.user_id)
    user_email = (await db.execute(user_stmt)).scalar()
    return (task.user_id, title, message, action_url, user_email)


async def _process_task_notifications(
    db, task: Task, windows: list[dict]
) -> list[tuple[int, str, str, str, str | None]]:
    """Processes a single task against all notification windows."""
    deliveries: list[tuple[int, str, str, str, str | None]] = []
    task_due_date = task.due_date
    if not task_due_date:
        return deliveries

    # Ensure task.due_date is timezone aware for comparison
    if task_due_date.tzinfo is None:
        task_due_date = task_due_date.replace(tzinfo=timezone.utc)

    for window in windows:
        win_start = window["start"]
        win_end = window["end"]

        if win_start <= task_due_date <= win_end:
            # Deduplication: Check if notification already exists for this task and type
            exists_stmt = select(
                exists().where(Notification.task_id == task.id, Notification.type == window["type"])
            )
            already_notified = (await db.execute(exists_stmt)).scalar()

            if not already_notified:
                item = await _prepare_notification_delivery(db, task, window)
                if item is not None:
                    deliveries.append(item)
    return deliveries


async def _process_reminders_async() -> None:
    now = datetime.now(timezone.utc)
    windows = _get_notification_windows(now)
    deliveries: list[tuple[int, str, str, str, str | None]] = []

    async with AsyncSessionLocal() as db:
        tasks = await _fetch_tasks_to_process(db, now)
        for task in tasks:
            deliveries.extend(await _process_task_notifications(db, task, windows))
        await db.commit()

    # Dispatch external push/email I/O only after the DB session closes and
    # Notification dedup rows are committed (prevents pool exhaustion & dupes).
    for user_id, title, message, action_url, user_email in deliveries:
        await _send_push_notification_async(user_id, title, message, action_url)
        if user_email:
            await _send_confirmation_email_async(
                user_email, title, message, suppress_exceptions=True
            )


def send_push_notification(
    user_id: int, title: str, message: str, action_url: str | None = None
) -> None:
    """In-process web push send (sync wrapper)."""
    run_async_coroutine(_send_push_notification_async(user_id, title, message, action_url))


async def _send_push_notification_async(
    user_id: int, title: str, message: str, action_url: str | None = None
) -> None:
    if not config.VAPID_PRIVATE_KEY:
        logger.error("VAPID_PRIVATE_KEY not configured, cannot send push notifications")
        return

    # The subscription fetch is the only DB work the send needs — the pool
    # checkout must NOT span the webpush loop: detached _fire_send fan-out
    # would stall pool slots on network I/O (DB_POOL_SIZE + overflow <
    # concurrent sends => QueuePoolTimeout, a permanently dropped push).
    async with AsyncSessionLocal() as db:
        subscriptions = [
            (row.endpoint, row.p256dh, row.auth)
            for row in (
                await db.execute(
                    select(
                        PushSubscription.endpoint,
                        PushSubscription.p256dh,
                        PushSubscription.auth,
                    ).where(PushSubscription.user_id == user_id)
                )
            ).all()
        ]

    if not subscriptions:
        return

    payload = json.dumps({"title": title, "body": message, "action_url": action_url})
    dead_endpoints: list[str] = []

    for endpoint, p256dh, auth in subscriptions:
        try:
            # webpush is synchronous and performs network I/O, so we run it in a thread
            # to avoid blocking the event loop.
            await asyncio.to_thread(
                webpush,
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {"p256dh": p256dh, "auth": auth},
                },
                data=payload,
                vapid_private_key=config.VAPID_PRIVATE_KEY,
                vapid_claims={"sub": f"mailto:{config.VAPID_ADMIN_EMAIL}"},
            )
        except WebPushException as ex:
            if ex.response is not None and ex.response.status_code == 410:
                logger.info(
                    "Push subscription expired for endpoint %s; deleting",
                    _redacted_endpoint(endpoint),
                )
                dead_endpoints.append(endpoint)
            else:
                logger.exception(
                    "Failed to send push notification to %s", _redacted_endpoint(endpoint)
                )
        except Exception:
            logger.exception(
                "Unexpected error sending push notification to %s", _redacted_endpoint(endpoint)
            )

    if dead_endpoints:
        # 410 cleanup runs on a second short session — the send loop above
        # is deliberately outside a pool checkout.
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(PushSubscription).where(PushSubscription.endpoint.in_(dead_endpoints))
            )
            await db.commit()
