from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.templates import temp
from app.models.user import User
from app.routes.notes import _workspace_context
from app.services.dependencies import current_user

dash_router = APIRouter()


@dash_router.get("/", response_class=HTMLResponse)
@dash_router.get("/dashboard", response_class=HTMLResponse)
async def home(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Depends(current_user)] = None,
):
    if not user:
        return temp.TemplateResponse(request, "index.html")
    return temp.TemplateResponse(
        request, "notes_workspace.html", await _workspace_context(request, db, user)
    )
