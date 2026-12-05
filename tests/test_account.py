"""Isolated account/billing tests. All provider traffic uses MockTransport."""

import hashlib
import hmac
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.core.db import Base, get_db
from app.core.settings import settings
from app.models.user import ProcessedWebhook, Subscription, User
from app.routes.account import account_router
from app.routes.subscription import user_router, verify_signature
from app.services import subscription as service
from app.services.account import get_subscription_state
from app.services.dependencies import current_user

pytestmark = pytest.mark.asyncio


class AccountMarkup(HTMLParser):
    """Validate account-owned nesting without imposing rules on shared templates."""

    VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )

    def __init__(self, html):
        super().__init__()
        self.stack = []
        self.elements = []
        self.feed(html)
        self.close()
        assert self.elements, "Account content is missing from the base template"
        assert not self.stack, "Account content contains unclosed elements"

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.stack and attrs.get("id") != "page-account":
            return
        element = {
            "tag": tag,
            "attrs": attrs,
            "text": "",
            "parent": self.stack[-1]["tag"] if self.stack else None,
        }
        self.elements.append(element)
        if tag not in self.VOID_TAGS:
            self.stack.append(element)

    def handle_endtag(self, tag):
        if not self.stack:
            return
        assert self.stack[-1]["tag"] == tag, (
            f"Unexpected </{tag}> inside <{self.stack[-1]['tag']}>"
        )
        self.stack.pop()

    def handle_data(self, data):
        for element in self.stack:
            element["text"] += data


@pytest_asyncio.fixture
async def billing(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'billing.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[
                    Base.metadata.tables[model.__tablename__]
                    for model in (User, Subscription, ProcessedWebhook)
                ],
            )
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner, other = uuid.uuid4(), uuid.uuid4()
    async with sessions() as db:
        db.add_all(
            [
                User(
                    id=owner,
                    name="Account Owner",
                    email="owner@example.test",
                    google_sub="owner",
                ),
                User(
                    id=other,
                    name="Private Other",
                    email="private@example.test",
                    google_sub="other",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Subscription(
                    user_id=owner,
                    subscription_id="sub_owner",
                    paddle_customer_id="ctm_owner",
                    status="active",
                    price_id="pri_solo",
                    plan_interval="month",
                    current_period_end=datetime.now(UTC) + timedelta(days=10),
                ),
                Subscription(
                    user_id=other,
                    subscription_id="sub_other",
                    paddle_customer_id="ctm_other",
                    status="active",
                    price_id="pri_studio",
                ),
            ]
        )
        await db.commit()

    state = SimpleNamespace(
        owner=owner,
        other=other,
        sessions=sessions,
        authenticated=True,
        requests=[],
        fail=None,
        malformed=False,
    )
    # object.__setattr__ intentionally exercises compatibility with SecretStr even
    # while the shared settings currently annotate the Paddle fields as str.
    for name, value in {
        "PADDLE_API_KEY": SecretStr("mock-api-secret"),
        "PADDLE_WEBHOOK_SECRET": SecretStr("mock-webhook-secret"),
        "PADDLE_CLIENT_TOKEN": SecretStr("test_client_token"),
        "PADDLE_PRICE_ID_SOLO": "pri_solo",
        "PADDLE_PRICE_ID_STUDIO": "pri_studio",
        "PADDLE_BASE_URL": "https://paddle.invalid",
        "PADDLE_ENVIRONMENT": "sandbox",
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(service, "bill_overage", AsyncMock(return_value=True))

    def provider(request):
        state.requests.append(request)
        assert request.headers["authorization"] == "Bearer mock-api-secret"
        if state.fail == "timeout":
            raise httpx.ReadTimeout("mock timeout", request=request)
        if state.fail:
            return httpx.Response(
                state.fail, json={"error": {"detail": "private provider failure"}}
            )
        if state.malformed:
            return httpx.Response(200, json={"unexpected": True})
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("portal-sessions"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "urls": {
                            "general": {"overview": "https://portal.example.test/owned"}
                        }
                    }
                },
            )
        if request.url.path == "/transactions":
            return httpx.Response(200, json={"data": {"id": "txn_mock"}})
        data = {
            "id": "sub_owner",
            "customer_id": "ctm_owner",
            "status": "active",
            "scheduled_change": None,
        }
        if request.url.path.endswith("/pause"):
            data["status"] = "paused"
        if request.url.path.endswith("/cancel"):
            if body["effective_from"] == "immediately":
                data["status"] = "canceled"
                data["canceled_at"] = datetime.now(UTC).isoformat()
            else:
                data["scheduled_change"] = {
                    "action": "cancel",
                    "effective_at": (
                        datetime.now(UTC) + timedelta(days=10)
                    ).isoformat(),
                }
        if request.url.path.endswith("/preview"):
            data["update_summary"] = {
                "result": {"action": "charge", "amount": "1234", "currency_code": "USD"}
            }
        if body.get("items"):
            data["items"] = [{"price": {"id": body["items"][0]["price_id"]}}]
        return httpx.Response(200, json={"data": data})

    transport = httpx.MockTransport(provider)
    monkeypatch.setattr(
        service,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(
                transport=transport, **kwargs
            ),
            HTTPError=httpx.HTTPError,
        ),
    )
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="isolated-test-session-secret")
    app.include_router(account_router)
    app.include_router(user_router)
    app.mount("/static", StaticFiles(directory="app/static"), name="static")

    async def database():
        async with sessions() as db:
            yield db

    async def user():
        if not state.authenticated:
            return None
        async with sessions() as db:
            return await db.get(User, owner)

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[current_user] = user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        state.client = client
        response = await client.get("/account")
        assert response.status_code == 200
        csrf_match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
        assert csrf_match is not None, "Account page is missing its CSRF token"
        state.csrf = csrf_match.group(1)
        state.headers = {"X-CSRF-Token": state.csrf, "Origin": "http://testserver"}
        state.requests.clear()
        yield state
    await engine.dispose()


async def owner_subscription(billing, **changes):
    async with billing.sessions() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == billing.owner)
        )
        for name, value in changes.items():
            setattr(subscription, name, value)
        await db.commit()
        return subscription


async def test_account_real_profile_and_subscription_no_fabricated_usage(billing):
    response = await billing.client.get("/account")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    for text in (
        "Account Owner",
        "owner@example.test",
        "Solo",
        "sub_owner",
        "Current period ends",
        "Pause subscription",
        "Cancel subscription",
        "Billing portal &amp; invoices",
    ):
        assert text in response.text
    for private in (
        "private@example.test",
        "sub_other",
        "mock-api-secret",
        "mock-webhook-secret",
        "1,000 submissions",
        "$29",
    ):
        assert private not in response.text
    assert "data-buy-plan" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/billing/checkout",
        "/billing/pause",
        "/billing/resume",
        "/billing/cancel",
        "/billing/cancel/undo",
        "/billing/change-plan",
        "/billing/change-plan/preview",
    ],
)
async def test_all_mutations_require_auth_and_csrf(billing, path):
    payload = {"plan": "studio"} if "plan" in path or "checkout" in path else None
    for headers in (
        {},
        {"X-CSRF-Token": "wrong"},
        {**billing.headers, "Origin": "https://evil.example"},
        {**billing.headers, "Sec-Fetch-Site": "cross-site"},
    ):
        response = await billing.client.post(path, json=payload, headers=headers)
        assert response.status_code == 403
    billing.authenticated = False
    assert (
        await billing.client.post(path, json=payload, headers=billing.headers)
    ).status_code == 401
    assert (await billing.client.get("/account")).status_code == 401
    assert not billing.requests


async def test_pause_resume_cancel_undo_and_ownership(billing):
    # Client-supplied IDs are ignored: every action resolves the signed-in owner.
    for action, expected in (
        ("pause", "paused"),
        ("resume", "active"),
        ("cancel", "active"),
        ("cancel/undo", "active"),
    ):
        response = await billing.client.post(
            f"/billing/{action}",
            json={"subscription_id": "sub_other", "user_id": str(billing.other)},
            headers=billing.headers,
        )
        if action == "resume":
            assert (
                response.status_code == 422
            )  # Strict body schema rejects foreign IDs.
            response = await billing.client.post(
                f"/billing/{action}", headers=billing.headers
            )
        assert response.status_code == 200, response.text
        subscription = await owner_subscription(billing)
        assert subscription.status == expected
        assert bool(subscription.cancel_at) == (action == "cancel")
        assert "/sub_owner" in billing.requests[-1].url.path
    async with billing.sessions() as db:
        other = await db.scalar(
            select(Subscription).where(Subscription.user_id == billing.other)
        )
        assert other.status == "active" and other.cancel_at is None
    resume = next(
        request for request in billing.requests if request.url.path.endswith("/resume")
    )
    assert json.loads(resume.content)["on_resume"] == "continue_existing_billing_period"


@pytest.mark.parametrize("failure", [500, 400, "timeout", "malformed"])
async def test_provider_failures_leave_state_unchanged(billing, failure):
    if failure == "malformed":
        billing.malformed = True
    else:
        billing.fail = failure
    response = await billing.client.post("/billing/pause", headers=billing.headers)
    assert response.status_code == 502
    assert "private provider failure" not in response.text
    assert (await owner_subscription(billing)).status == "active"
    assert len(billing.requests) == 1  # no potentially billable retry
    page = await billing.client.get("/account")
    assert page.status_code == 200 and "temporarily unavailable" in page.text


async def test_checkout_server_binds_owner_and_allowlisted_price(billing):
    assert (
        await billing.client.post(
            "/billing/checkout", json={"plan": "solo"}, headers=billing.headers
        )
    ).status_code == 409
    await owner_subscription(
        billing, status="trial", subscription_id=None, paddle_customer_id=None
    )
    page = await billing.client.get("/account")
    assert "Buy Solo" in page.text and "test_client_token" in page.text
    for body in (
        {"plan": "invented"},
        {"plan": "solo", "user_id": str(billing.other)},
        {"plan": "solo", "price_id": "pri_other"},
    ):
        assert (
            await billing.client.post(
                "/billing/checkout", json=body, headers=billing.headers
            )
        ).status_code == 422
    response = await billing.client.post(
        "/billing/checkout", json={"plan": "studio"}, headers=billing.headers
    )
    assert response.status_code == 200 and response.json() == {
        "transaction_id": "txn_mock"
    }
    payload = json.loads(billing.requests[-1].content)
    assert payload["custom_data"] == {"user_id": str(billing.owner), "plan": "studio"}
    assert payload["items"] == [{"price_id": "pri_studio", "quantity": 1}]
    assert (
        await owner_subscription(billing)
    ).status == "trial"  # activation requires webhook


async def test_state_guards_and_missing_provider_id(billing):
    assert (
        await billing.client.post("/billing/resume", headers=billing.headers)
    ).status_code == 409
    assert (
        await billing.client.post("/billing/cancel/undo", headers=billing.headers)
    ).status_code == 409
    await owner_subscription(billing, cancel_at=datetime.now(UTC) + timedelta(days=1))
    assert (
        await billing.client.post("/billing/pause", headers=billing.headers)
    ).status_code == 409
    await owner_subscription(billing, subscription_id=None)
    assert (
        await billing.client.post("/billing/cancel", headers=billing.headers)
    ).status_code == 404
    assert not billing.requests


async def test_paused_cancel_is_immediate(billing):
    await owner_subscription(billing, status="paused")
    response = await billing.client.post("/billing/cancel", headers=billing.headers)
    assert response.status_code == 200
    assert json.loads(billing.requests[-1].content)["effective_from"] == "immediately"
    assert (await owner_subscription(billing)).status == "canceled"


async def test_plan_preview_and_change_normalize_plan_ids(billing):
    assert (
        await billing.client.post(
            "/billing/change-plan", json={"plan": "solo"}, headers=billing.headers
        )
    ).status_code == 409
    response = await billing.client.post(
        "/billing/change-plan/preview", json={"plan": "studio"}, headers=billing.headers
    )
    assert (
        response.status_code == 200 and response.json()["amount_display"] == "12.34 USD"
    )
    assert (await owner_subscription(billing)).price_id == "pri_solo"
    assert (
        await billing.client.post(
            "/billing/change-plan", json={"plan": "studio"}, headers=billing.headers
        )
    ).status_code == 200
    assert (await owner_subscription(billing)).price_id == "pri_studio"


async def test_naive_dates_and_scheduled_pause_not_reported_as_cancel():
    now = datetime.now(UTC)
    subscription = Subscription(
        status="trial", trial_end=now.replace(tzinfo=None) - timedelta(days=1)
    )
    data = get_subscription_state(subscription, now)
    assert data["trial_days_left"] == 0 and data["can_buy"]
    parsed = service.SubscriptionWebhook.from_payload(
        {"scheduled_change": {"action": "pause", "effective_at": now.isoformat()}}
    )
    assert parsed.cancel_at is None


async def test_signed_webhook_syncs_checkout_and_rejects_replay_and_bad_signature(
    billing,
):
    await owner_subscription(
        billing, subscription_id=None, paddle_customer_id=None, status="trial"
    )
    data = {
        "event_id": "evt_mock",
        "event_type": "subscription.created",
        "occurred_at": datetime.now(UTC).isoformat(),
        "notification_id": "ntf_mock",
        "data": {
            "id": "sub_new",
            "customer_id": "ctm_new",
            "status": "active",
            "custom_data": {"user_id": str(billing.owner)},
            "items": [{"price": {"id": "pri_studio"}}],
        },
    }
    raw = json.dumps(data).encode()
    timestamp = str(int(datetime.now(UTC).timestamp()))
    signature = hmac.new(
        b"mock-webhook-secret", timestamp.encode() + b":" + raw, hashlib.sha256
    ).hexdigest()
    headers = {"Paddle-Signature": f"ts={timestamp};h1={signature}"}
    assert (
        await billing.client.post("/webhook/paddle", content=raw)
    ).status_code == 401
    assert (
        await billing.client.post("/webhook/paddle", content=raw, headers=headers)
    ).status_code == 200
    subscription = await owner_subscription(billing)
    assert (
        subscription.subscription_id == "sub_new"
        and subscription.price_id == "pri_studio"
        and subscription.status == "active"
    )
    repeated = await billing.client.post(
        "/webhook/paddle", content=raw, headers=headers
    )
    assert repeated.json()["status"] == "skipped"
    assert not verify_signature("ts=0;h1=bad", raw)
    assert not billing.requests


@pytest.mark.parametrize(
    "status",
    [None, "trial", "active", "paused", "past_due", "canceled", "pending_cancel"],
)
async def test_account_renders_valid_markup_through_real_base_with_back_to_notes(
    billing, status
):
    if status is None:
        async with billing.sessions() as db:
            subscription = await db.scalar(
                select(Subscription).where(Subscription.user_id == billing.owner)
            )
            await db.delete(subscription)
            await db.commit()
    elif status == "pending_cancel":
        await owner_subscription(
            billing, cancel_at=datetime.now(UTC) + timedelta(days=1)
        )
    else:
        await owner_subscription(
            billing,
            status=status,
            subscription_id=None if status == "trial" else "sub_owner",
        )
    response = await billing.client.get("/account")
    assert response.status_code == 200
    html = response.text
    # Exercise the real base and workspace shell, not an isolated template.
    for inherited in (
        "<!doctype html>",
        "<title>Account — Ytnotes</title>",
        'id="accountSidebar"',
        'id="accountSidebarToggle"',
        "/static/css/notes-workspace.css",
        "/static/css/account.css",
        "/static/js/account-layout.js",
        'id="confirmationDialog"',
        "<main>",
        "/static/js/account-billing.js",
    ):
        assert inherited in html
    markup = AccountMarkup(html)
    headings = [node for node in markup.elements if node["tag"] == "h1"]
    assert len(headings) == 1 and headings[0]["text"] == "Account"
    assert headings[0]["parent"] == "header"
    assert 'href="/dashboard" aria-label="Back to library"' in html
    assert 'href="/dashboard?type=youtube"' not in html
    assert 'aria-label="New note"' not in html
    assert 'id="sidebarAccountTrigger"' in html
    assert 'id="sidebarAccountMenu"' in html
    assert 'id="sidebarLogoutForm"' in html
    assert 'href="/account#subscription-heading"' in html
    assert "/static/js/sidebar-account.js" in html
    assert "/static/favicon.svg" in html
    assert 'id="sidebar"' not in html
    assert 'href="/projects"' not in html
    assert "Formdata" not in html
    config_match = re.search(
        r'<script type="application/json" id="billing-config">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert config_match is not None, "Account page is missing its billing configuration"
    config = json.loads(config_match.group(1))
    assert config["csrfToken"] == billing.csrf
    assert response.headers["cache-control"] == "private, no-store"


async def test_no_subscription_account_is_accessible(billing):
    async with billing.sessions() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == billing.owner)
        )
        await db.delete(subscription)
        await db.commit()
    response = await billing.client.get("/account")
    assert response.status_code == 200
    assert "No subscription" in response.text and "Buy Solo" in response.text
    assert "data-billing-action" not in response.text
    assert not billing.requests


@pytest.mark.parametrize(
    "status,can_buy,action",
    [
        ("trial", False, "cancel"),
        ("active", False, "pause"),
        ("paused", False, "resume"),
        ("past_due", False, "cancel"),
        ("canceled", True, None),
    ],
)
async def test_account_actions_follow_real_subscription_state(
    billing, status, can_buy, action
):
    await owner_subscription(billing, status=status)
    response = await billing.client.get("/account")
    assert response.status_code == 200
    assert ("Buy Solo" in response.text) == can_buy
    if action:
        assert f'data-billing-action="{action}"' in response.text
    if status == "past_due":
        assert "payment is past due" in response.text


async def test_checkout_reuses_pending_transaction_in_same_session(billing):
    await owner_subscription(billing, status="canceled")
    for _ in range(2):
        response = await billing.client.post(
            "/billing/checkout", json={"plan": "solo"}, headers=billing.headers
        )
        assert (
            response.status_code == 200
            and response.json()["transaction_id"] == "txn_mock"
        )
    assert len(billing.requests) == 1


async def test_csrf_token_does_not_work_without_its_session(billing):
    billing.client.cookies.clear()
    response = await billing.client.post("/billing/pause", headers=billing.headers)
    assert response.status_code == 403
    assert not billing.requests


async def test_resume_new_billing_period_is_explicit_and_never_retried(billing):
    await owner_subscription(billing, status="paused")
    billing.fail = 400
    response = await billing.client.post("/billing/resume", headers=billing.headers)
    assert response.status_code == 502 and len(billing.requests) == 1
    assert (await owner_subscription(billing)).status == "paused"
    billing.fail = None
    response = await billing.client.post(
        "/billing/resume",
        json={"on_resume": "start_new_billing_period"},
        headers=billing.headers,
    )
    assert response.status_code == 200
    assert (
        json.loads(billing.requests[-1].content)["on_resume"]
        == "start_new_billing_period"
    )


async def test_webhook_ownership_failure_does_not_persist_dedup_guard(billing):
    data = {
        "event_id": "evt_wrong_owner",
        "event_type": "subscription.updated",
        "occurred_at": datetime.now(UTC).isoformat(),
        "notification_id": "ntf_owner",
        "data": {
            "id": "sub_other",
            "customer_id": "ctm_other",
            "status": "paused",
            "custom_data": {"user_id": str(billing.owner)},
        },
    }
    raw = json.dumps(data).encode()
    timestamp = str(int(datetime.now(UTC).timestamp()))
    signature = hmac.new(
        b"mock-webhook-secret", timestamp.encode() + b":" + raw, hashlib.sha256
    ).hexdigest()
    response = await billing.client.post(
        "/webhook/paddle",
        content=raw,
        headers={"Paddle-Signature": f"ts={timestamp};h1={signature}"},
    )
    assert response.status_code == 503
    async with billing.sessions() as db:
        assert (
            await db.scalar(
                select(ProcessedWebhook).where(
                    ProcessedWebhook.event_id == "evt_wrong_owner"
                )
            )
            is None
        )
        other = await db.scalar(
            select(Subscription).where(Subscription.user_id == billing.other)
        )
        assert other.status == "active"
    assert not billing.requests


async def signed_webhook(
    billing, payload, event_type="subscription.updated", event_id="evt_review"
):
    raw = json.dumps(
        {
            "event_id": event_id,
            "event_type": event_type,
            "occurred_at": datetime.now(UTC).isoformat(),
            "notification_id": "ntf_review",
            "data": payload,
        }
    ).encode()
    timestamp = str(int(datetime.now(UTC).timestamp()))
    signature = hmac.new(
        b"mock-webhook-secret", timestamp.encode() + b":" + raw, hashlib.sha256
    ).hexdigest()
    return await billing.client.post(
        "/webhook/paddle",
        content=raw,
        headers={"Paddle-Signature": f"ts={timestamp};h1={signature}"},
    )


@pytest.mark.parametrize(
    "event_type,status,scheduled_action,expected_status",
    [
        ("subscription.paused", "paused", None, "paused"),
        ("subscription.resumed", "active", None, "active"),
        ("subscription.canceled", "canceled", None, "canceled"),
        ("subscription.updated", "active", "cancel", "active"),
        ("subscription.updated", "active", "pause", "active"),
        ("transaction.payment_failed", "active", None, "past_due"),
    ],
)
async def test_webhook_existing_subscription_lifecycle_stays_atomic_and_idempotent(
    billing, event_type, status, scheduled_action, expected_status
):
    effective_at = datetime.now(UTC) + timedelta(days=5)
    payload = {
        "id": "sub_owner",
        "customer_id": "ctm_owner",
        "status": status,
        "custom_data": {"user_id": str(billing.owner)},
        "scheduled_change": {
            "action": scheduled_action,
            "effective_at": effective_at.isoformat(),
        }
        if scheduled_action
        else None,
    }
    if event_type == "transaction.payment_failed":
        payload = {"id": "txn_failed", "subscription_id": "sub_owner"}
    if event_type == "subscription.canceled":
        payload["canceled_at"] = datetime.now(UTC).isoformat()
    response = await signed_webhook(billing, payload, event_type)
    assert response.status_code == 200, response.text
    subscription = await owner_subscription(billing)
    assert subscription.status == expected_status
    assert bool(subscription.cancel_at) == (scheduled_action == "cancel")
    if event_type == "subscription.canceled":
        assert subscription.canceled_at is not None
    repeated = await signed_webhook(billing, payload, event_type)
    assert repeated.status_code == 200 and repeated.json()["status"] == "skipped"
    async with billing.sessions() as db:
        assert (
            await db.scalar(
                select(ProcessedWebhook).where(
                    ProcessedWebhook.event_id == "evt_review"
                )
            )
            is not None
        )
        other = await db.scalar(
            select(Subscription).where(Subscription.user_id == billing.other)
        )
        assert other.status == "active"
    assert isinstance(service.bill_overage, AsyncMock)
    service.bill_overage.assert_not_awaited()
    assert not billing.requests


async def test_webhook_failure_after_flush_rolls_back_state_and_allows_retry(
    billing, monkeypatch
):
    original_save = service.save

    async def fail_after_save(db, obj):
        await original_save(db, obj)
        raise RuntimeError("mock failure after subscription flush")

    monkeypatch.setattr(service, "save", fail_after_save)
    payload = {
        "id": "sub_owner",
        "customer_id": "ctm_owner",
        "status": "paused",
        "custom_data": {"user_id": str(billing.owner)},
    }
    response = await signed_webhook(billing, payload, "subscription.paused")
    assert response.status_code == 503
    assert (await owner_subscription(billing)).status == "active"
    async with billing.sessions() as db:
        assert (
            await db.scalar(
                select(ProcessedWebhook).where(
                    ProcessedWebhook.event_id == "evt_review"
                )
            )
            is None
        )
    monkeypatch.setattr(service, "save", original_save)
    assert (
        await signed_webhook(billing, payload, "subscription.paused")
    ).status_code == 200
    assert (await owner_subscription(billing)).status == "paused"
    assert not billing.requests


async def test_repurchase_webhook_clears_old_canceled_subscription_dates(billing):
    old_date = datetime.now(UTC) - timedelta(days=30)
    await owner_subscription(
        billing,
        status="canceled",
        canceled_at=old_date,
        cancel_at=old_date,
        current_period_start=old_date,
        current_period_end=old_date,
    )
    payload = {
        "id": "sub_repurchase",
        "customer_id": "ctm_owner",
        "status": "active",
        "custom_data": {"user_id": str(billing.owner)},
        "items": [{"price": {"id": "pri_studio"}}],
    }
    response = await signed_webhook(billing, payload, "subscription.created")
    assert response.status_code == 200, response.text
    subscription = await owner_subscription(billing)
    assert (
        subscription.subscription_id == "sub_repurchase"
        and subscription.status == "active"
    )
    assert subscription.cancel_at is None and subscription.canceled_at is None
    assert (
        subscription.current_period_start is None
        and subscription.current_period_end is None
    )
    assert isinstance(service.bill_overage, AsyncMock)
    service.bill_overage.assert_not_awaited()
    assert not billing.requests
