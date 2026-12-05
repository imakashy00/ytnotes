"""Non-destructive compatibility for bookmarks and the former projects API.

Mutations redirect with their method/body intact to the CSRF-protected folders
API; no legacy endpoint renders removed templates or cascades note deletion.
"""

from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import RedirectResponse

from app.routes.notes import DB, CurrentUser, NotesAPIRoute, owned_folder, require_user

project_router = APIRouter(route_class=NotesAPIRoute)


@project_router.get("/projects")
async def get_projects(user: CurrentUser):
    require_user(user)
    return RedirectResponse("/", status_code=303)


@project_router.post("/projects")
async def create_project(user: CurrentUser):
    require_user(user)
    return RedirectResponse("/notes/folders", status_code=307)


@project_router.get("/projects/{project_id}")
async def get_project(project_id: UUID, user: CurrentUser, db: DB):
    await owned_folder(db, user, project_id)
    return RedirectResponse("/", status_code=303)


@project_router.patch("/projects/{project_id}")
async def rename_project(project_id: UUID, user: CurrentUser, db: DB):
    await owned_folder(db, user, project_id)
    return RedirectResponse(f"/notes/folders/{project_id}", status_code=307)


@project_router.delete("/projects/{project_id}")
async def delete_project(project_id: UUID, user: CurrentUser, db: DB):
    await owned_folder(db, user, project_id)
    return RedirectResponse(f"/notes/folders/{project_id}", status_code=307)
