import json
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.templating import _TemplateResponse

from app.core.settings import settings


def strftime_filter(value, fmt="%B %d, %Y"):
    if value is None:
        return ""
    # handle unix timestamps stored as int/float
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value, tz=UTC)
    # handle ISO strings coming from JSON/DB drivers that don't auto-parse
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.strftime(fmt)


temp = Jinja2Templates(directory="app/templates")
temp.env.globals["studio_price_id"] = settings.PADDLE_PRICE_ID_STUDIO

temp.env.filters["from_json"] = json.loads
temp.env.filters["strftime"] = strftime_filter

# Keep Jinja's built-in HTML-safe tojson filter: raw json.dumps can close a
# script element when a note title or source contains an attacker-controlled tag.


def render_template(
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
    toast_message: str | None = None,
) -> _TemplateResponse:
    """Standardizes template responses and injects HTMX triggers cleanly."""

    # Ensure context exists and contains the required request object
    ctx = context or {}
    ctx["request"] = request

    headers = {}

    # Cleanly bundle HTMX toast triggers if provided
    if toast_message:
        trigger_payload = json.dumps({"showToast": toast_message})
        headers["HX-Trigger"] = trigger_payload

    return temp.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
        status_code=status_code,
        headers=headers,
    )
