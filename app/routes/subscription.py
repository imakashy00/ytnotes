import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from loguru import logger as log
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.settings import settings
from app.models.user import ProcessedWebhook, Subscription, User
from app.services.account import as_utc
from app.services.dependencies import current_user
from app.services.subscription import (
    SubscriptionWebhook,
    handle_paddle_webhook,
    paddle_request,
    plan_from_price_id,
    plan_price_ids,
    secret_value,
)

user_router = APIRouter()


async def billing_user(
    request: Request,
    response: Response,
    user: Annotated[User, Depends(current_user)],
) -> User:
    if user is None:
        raise HTTPException(401, "Authentication required")
    token = request.scope.get("session", {}).get("csrf_token", "")
    supplied = request.headers.get("x-csrf-token", "")
    origin = request.headers.get("origin")
    same_origin = True
    if origin:
        try:
            parsed = urlsplit(origin)
            same_origin = (parsed.scheme, parsed.netloc) == (
                request.url.scheme,
                request.url.netloc,
            )
        except ValueError:
            same_origin = False
    if (
        not token
        or not supplied
        or not secrets.compare_digest(supplied.encode(), token.encode())
        or not same_origin
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise HTTPException(
            403, "Security check failed. Reload your account before retrying."
        )
    response.headers["Cache-Control"] = "private, no-store"
    return user


BillingUser = Annotated[User, Depends(billing_user)]
Database = Annotated[AsyncSession, Depends(get_db)]


class ChangePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: Literal["solo", "studio"]


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on_resume: Literal[
        "continue_existing_billing_period", "start_new_billing_period"
    ] = "continue_existing_billing_period"


class ChangePlanPreviewResponse(BaseModel):
    plan: str
    action: Literal["charge", "credit"]
    amount_display: str
    currency_code: str


class Webhook(BaseModel):
    event_id: str
    event_type: str
    occurred_at: str
    notification_id: str
    data: dict


def verify_signature(sig_header: str, raw_body: bytes) -> bool:
    try:
        parts = dict(item.split("=", 1) for item in sig_header.split(";"))
        timestamp, signature = parts["ts"], parts["h1"]
        # Bound replays even if a signed notification has not been processed yet.
        if abs(datetime.now(UTC).timestamp() - int(timestamp)) > 300:
            return False
        payload = timestamp.encode() + b":" + raw_body
        expected = hmac.new(
            secret_value(settings.PADDLE_WEBHOOK_SECRET).encode(),
            payload,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (KeyError, TypeError, ValueError):
        return False


@user_router.post("/webhook/paddle")
async def process_webhook(
    request: Request,
    db: Database,
    paddle_signature: Annotated[str | None, Header()] = None,
):
    secret = secret_value(settings.PADDLE_WEBHOOK_SECRET)
    if not secret or secret.endswith("_default"):
        raise HTTPException(503, "Webhook not configured")
    raw_body = await request.body()
    if not paddle_signature or not verify_signature(paddle_signature, raw_body):
        raise HTTPException(401, "Invalid signature")
    try:
        webhook = Webhook.model_validate_json(raw_body)
    except ValueError as exc:
        raise HTTPException(400, "Invalid webhook payload") from exc
    try:
        already_processed = await db.scalar(
            select(ProcessedWebhook).where(
                ProcessedWebhook.event_id == webhook.event_id
            )
        )
        if already_processed:
            return {"status": "skipped", "message": "Duplicate event"}
        # Claim and flush first; subscription changes and this guard commit atomically.
        db.add(
            ProcessedWebhook(event_id=webhook.event_id, event_type=webhook.event_type)
        )
        await db.flush()
        await handle_paddle_webhook(webhook.event_type, webhook.data, db)
        await db.commit()
        return JSONResponse({"ok": True})
    except Exception as exc:
        await db.rollback()
        log.warning("Paddle webhook processing failed ({})", type(exc).__name__)
        raise HTTPException(503, "Webhook processing failed; retry later") from exc


async def _get_subscription_or_404(user: User, db: AsyncSession) -> Subscription:
    subscription = await db.scalar(
        select(Subscription).where(Subscription.user_id == user.id).with_for_update()
    )
    if not subscription or not subscription.subscription_id:
        raise HTTPException(404, "Paddle subscription not found")
    return subscription


def _plan_from_price_id(price_id: str | None) -> str:
    return plan_from_price_id(price_id)


def _price_for_plan(plan: str) -> str:
    price = plan_price_ids()[plan]
    if not price or price.endswith("_default"):
        raise HTTPException(503, "This plan is not configured. Please contact support.")
    return price


async def _save_provider_state(
    db: AsyncSession,
    subscription: Subscription,
    data: dict,
    *,
    expected_status: str | None = None,
    cancellation: bool = False,
):
    try:
        parsed = SubscriptionWebhook.from_payload(data)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            502, "Invalid billing response. Refresh your account before retrying."
        ) from exc
    if (
        parsed.subscription_id != subscription.subscription_id
        or parsed.status not in {"active", "trialing", "paused", "past_due", "canceled"}
        or (
            parsed.customer_id and parsed.customer_id != subscription.paddle_customer_id
        )
        or (expected_status and parsed.status != expected_status)
        or (cancellation and not parsed.cancel_at)
    ):
        raise HTTPException(
            502, "Unexpected billing response. Refresh your account before retrying."
        )
    subscription.status = "trial" if parsed.status == "trialing" else parsed.status
    subscription.price_id = parsed.price_id or subscription.price_id
    subscription.plan_interval = parsed.plan_interval or subscription.plan_interval
    subscription.current_period_start = (
        parsed.current_period_start or subscription.current_period_start
    )
    subscription.current_period_end = (
        parsed.current_period_end or subscription.current_period_end
    )
    if parsed.scheduled_change_present:
        subscription.cancel_at = parsed.cancel_at
    subscription.canceled_at = parsed.canceled_at or subscription.canceled_at
    subscription.updated_at = datetime.now(UTC)
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        log.warning("Provider accepted billing action but local persistence failed")
        raise HTTPException(
            503,
            "Paddle accepted the change; account sync is pending. Refresh before retrying.",
        ) from exc


@user_router.post("/billing/checkout")
async def handle_billing_checkout(
    payload: ChangePlanRequest, request: Request, user: BillingUser, db: Database
):
    subscription = await db.scalar(
        select(Subscription).where(Subscription.user_id == user.id).with_for_update()
    )
    if subscription and not (
        subscription.status == "canceled"
        or (subscription.status == "trial" and not subscription.subscription_id)
    ):
        raise HTTPException(
            409, "An existing subscription must be managed, not purchased again."
        )
    price = _price_for_plan(payload.plan)
    pending = request.session.get("billing_checkout", {})
    now = datetime.now(UTC).timestamp()
    if (
        pending.get("user_id") == str(user.id)
        and pending.get("price") == price
        and now - pending.get("created_at", 0) < 1800
    ):
        return {"transaction_id": pending["transaction_id"]}
    # Bind ownership and the price server-side; the browser only receives a transaction ID.
    body = {
        "items": [{"price_id": price, "quantity": 1}],
        "collection_mode": "automatic",
        "custom_data": {"user_id": str(user.id), "plan": payload.plan},
    }
    if subscription and subscription.paddle_customer_id:
        body["customer_id"] = subscription.paddle_customer_id
    data = await paddle_request("POST", "/transactions", body)
    transaction_id = data.get("id")
    if not isinstance(transaction_id, str) or not transaction_id.startswith("txn_"):
        raise HTTPException(
            502, "Invalid checkout response. Please refresh before retrying."
        )
    request.session["billing_checkout"] = {
        "user_id": str(user.id),
        "price": price,
        "transaction_id": transaction_id,
        "created_at": now,
    }
    return {"transaction_id": transaction_id}


@user_router.post("/billing/pause")
async def handle_billing_pause(user: BillingUser, db: Database):
    subscription = await _get_subscription_or_404(user, db)
    if subscription.status != "active" or subscription.cancel_at:
        raise HTTPException(
            409,
            "Only an active subscription without a pending cancellation can be paused.",
        )
    data = await paddle_request(
        "POST",
        f"/subscriptions/{subscription.subscription_id}/pause",
        {"effective_from": "immediately"},
    )
    await _save_provider_state(db, subscription, data, expected_status="paused")
    return {"message": "Subscription paused."}


@user_router.post("/billing/resume")
async def handle_billing_resume(
    user: BillingUser, db: Database, payload: ResumeRequest | None = None
):
    subscription = await _get_subscription_or_404(user, db)
    if subscription.status != "paused" or subscription.cancel_at:
        raise HTTPException(
            409,
            "Only a paused subscription without a pending cancellation can be resumed.",
        )
    # A new billing period can charge immediately and must be explicitly requested.
    # Never retry with a different mode after a provider failure.
    data = await paddle_request(
        "POST",
        f"/subscriptions/{subscription.subscription_id}/resume",
        {
            "effective_from": "immediately",
            "on_resume": payload.on_resume
            if payload
            else "continue_existing_billing_period",
        },
    )
    await _save_provider_state(db, subscription, data, expected_status="active")
    return {"message": "Subscription resumed."}


@user_router.post("/billing/cancel")
async def handle_billing_cancel(user: BillingUser, db: Database):
    subscription = await _get_subscription_or_404(user, db)
    if (
        subscription.status not in {"active", "paused", "past_due", "trial"}
        or subscription.cancel_at
    ):
        raise HTTPException(
            409,
            "This subscription cannot be canceled or already has a pending cancellation.",
        )
    # A paused subscription has no future billing period to schedule against.
    immediate = subscription.status == "paused"
    data = await paddle_request(
        "POST",
        f"/subscriptions/{subscription.subscription_id}/cancel",
        {"effective_from": "immediately" if immediate else "next_billing_period"},
    )
    await _save_provider_state(
        db,
        subscription,
        data,
        expected_status="canceled" if immediate else None,
        cancellation=not immediate,
    )
    return {
        "message": "Subscription canceled."
        if immediate
        else "Cancellation scheduled for the end of the billing period."
    }


@user_router.post("/billing/cancel/undo")
async def handle_undo_cancellation(user: BillingUser, db: Database):
    subscription = await _get_subscription_or_404(user, db)
    if (
        subscription.status == "canceled"
        or not subscription.cancel_at
        or as_utc(subscription.cancel_at) <= datetime.now(UTC)
    ):
        raise HTTPException(409, "No pending cancellation to undo.")
    data = await paddle_request(
        "PATCH",
        f"/subscriptions/{subscription.subscription_id}",
        {"scheduled_change": None},
    )
    if data.get("scheduled_change", "missing") is not None:
        raise HTTPException(
            502, "Cancellation removal was not confirmed. Refresh before retrying."
        )
    await _save_provider_state(db, subscription, data)
    return {"message": "Cancellation removed. Your subscription will continue."}


def _validate_plan_change(subscription: Subscription, new_plan: str) -> str:
    if subscription.status != "active" or subscription.cancel_at:
        raise HTTPException(
            409,
            "Only an active subscription without a pending cancellation can change plans.",
        )
    if plan_from_price_id(subscription.price_id) == new_plan:
        raise HTTPException(409, "Subscription is already on this plan.")
    return _price_for_plan(new_plan)


def _change_body(price: str) -> dict:
    return {
        "items": [{"price_id": price, "quantity": 1}],
        "proration_billing_mode": "prorated_immediately",
    }


def _format_money(amount: str, currency_code: str) -> str:
    # Use the currency code, not an ambiguous symbol. Paddle uses zero-decimal JPY/KRW.
    decimals = 0 if currency_code in {"JPY", "KRW"} else 2
    return f"{int(amount) / (10**decimals):,.{decimals}f} {currency_code}"


@user_router.post("/billing/change-plan/preview")
async def handle_billing_change_plan_preview(
    payload: ChangePlanRequest, user: BillingUser, db: Database
) -> ChangePlanPreviewResponse:
    subscription = await _get_subscription_or_404(user, db)
    price = _validate_plan_change(subscription, payload.plan)
    data = await paddle_request(
        "PATCH",
        f"/subscriptions/{subscription.subscription_id}/preview",
        _change_body(price),
    )
    try:
        result = data["update_summary"]["result"]
        return ChangePlanPreviewResponse(
            plan=payload.plan,
            action=result["action"],
            amount_display=_format_money(result["amount"], result["currency_code"]),
            currency_code=result["currency_code"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            502, "Unable to calculate this plan change. No change was made."
        ) from exc


@user_router.post("/billing/change-plan")
async def handle_billing_change_plan(
    payload: ChangePlanRequest, user: BillingUser, db: Database
):
    subscription = await _get_subscription_or_404(user, db)
    price = _validate_plan_change(subscription, payload.plan)
    data = await paddle_request(
        "PATCH", f"/subscriptions/{subscription.subscription_id}", _change_body(price)
    )
    await _save_provider_state(db, subscription, data, expected_status="active")
    return {"message": "Subscription plan updated."}
