import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone

from app.core.auth import get_current_user
from app.core.deps import require_admin, require_super_admin
from app.core.db import (
    db_insert, db_select_one, db_select_many, db_update, db_delete,
    db_select_paginated, db_upsert, get_setting, db_search_briefs,
)
from app.core.auth import create_token
from app.core.config import get_settings

router = APIRouter(prefix="/admin", tags=["admin"])


# ── Pydantic models ─────────────────────────────────────────────────────────

class CreateUserIn(BaseModel):
    email: str
    password: str
    name: str = ""
    dept_id: Optional[str] = None


class CreateDepartmentIn(BaseModel):
    name: str
    description: Optional[str] = None
    admin_email: str
    admin_password: str
    admin_name: str = ""


class CreateAdminIn(BaseModel):
    name: str
    email: str
    password: str
    dept_id: str


class ApiKeyIn(BaseModel):
    provider: str           # "groq" | "gemini"
    api_key: str
    label: Optional[str] = None
    model_override: Optional[str] = None
    expiry_date: Optional[str] = None
    is_paid: bool = False


# ── Department routes (super_admin only) ─────────────────────────────────────

@router.post("/departments")
async def super_admin_create_department(
    body: CreateDepartmentIn,
    user: dict = Depends(require_super_admin),
):
    existing_dept = await db_select_one("department", {"name": body.name})
    if existing_dept:
        raise HTTPException(400, "Department already exists")

    dept = await db_insert("department", {
        "name": body.name,
        "created_by": user["sub"],
    })

    # Check email uniqueness across all tables
    for table in ("super_admin", "admin", "user"):
        if await db_select_one(table, {"email": body.admin_email}):
            # Roll back department if admin email fails
            await db_delete("department", {"id": dept["id"]})
            raise HTTPException(400, "Admin email already registered")

    admin_hashed = bcrypt.hashpw(body.admin_password.encode(), bcrypt.gensalt()).decode()
    admin_user = await db_insert("admin", {
        "name": body.admin_name or body.admin_email.split("@")[0],
        "email": body.admin_email,
        "password_hash": admin_hashed,
        "dept_id": dept["id"],
        "created_by": user["sub"],
    })

    admin_token = create_token(
        str(admin_user["id"]), admin_user["email"], role="admin", dept_id=dept["id"]
    )

    return {
        "department": {"id": dept["id"], "name": dept["name"]},
        "admin": {
            "id": admin_user["id"],
            "email": admin_user["email"],
            "name": admin_user.get("name", ""),
        },
        "admin_token": admin_token,
    }


@router.get("/departments")
async def list_departments(user: dict = Depends(require_super_admin)):
    """List all departments."""
    return await db_select_many("department", {}, order="created_at")


# ── Admin management (super_admin only) ──────────────────────────────────────

@router.post("/admins")
async def create_admin(body: CreateAdminIn, user: dict = Depends(require_super_admin)):
    """Create a new admin assigned to a specific department."""
    for table in ("super_admin", "admin", "user"):
        if await db_select_one(table, {"email": body.email}):
            raise HTTPException(400, "Email already registered")

    dept = await db_select_one("department", {"id": body.dept_id})
    if not dept:
        raise HTTPException(404, "Department not found")

    hashed = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    admin = await db_insert("admin", {
        "name": body.name,
        "email": body.email,
        "password_hash": hashed,
        "dept_id": body.dept_id,
        "created_by": user["sub"],
    })
    return {
        "id": admin["id"],
        "email": admin["email"],
        "name": admin.get("name", ""),
        "dept_id": admin["dept_id"],
    }


@router.get("/admins")
async def list_admins(
    dept_id: Optional[str] = Query(None),
    user: dict = Depends(require_super_admin),
):
    """List all admins; optionally filter by department."""
    match = {}
    if dept_id:
        match["dept_id"] = dept_id
    admins = await db_select_many("admin", match, order="created_at")
    return [{k: v for k, v in a.items() if k != "password_hash"} for a in admins]


# ── User management (admin or super_admin) ───────────────────────────────────

@router.get("/users")
async def admin_list_users(user: dict = Depends(require_admin)):
    dept_id = user.get("dept_id")
    if not dept_id and user["role"] == "admin":
        raise HTTPException(403, "No department assigned")
    if user["role"] == "super_admin":
        users = await db_select_many("user", {}, order="created_at")
    else:
        users = await db_select_many("user", {"dept_id": dept_id}, order="created_at")
    return [{k: v for k, v in u.items() if k != "password_hash"} for u in users]


@router.post("/users")
async def admin_create_user(body: CreateUserIn, user: dict = Depends(require_admin)):
    dept_id = user.get("dept_id")

    if user["role"] == "super_admin":
        if not body.dept_id:
            raise HTTPException(400, "super_admin must provide dept_id")
        target_dept = body.dept_id
    else:
        if not dept_id:
            raise HTTPException(403, "No department assigned")
        target_dept = dept_id

    for table in ("super_admin", "admin", "user"):
        if await db_select_one(table, {"email": body.email}):
            raise HTTPException(400, "Email already registered")

    hashed = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    new_user = await db_insert("user", {
        "email": body.email,
        "password_hash": hashed,
        "name": body.name or body.email.split("@")[0],
        "dept_id": target_dept,
        "created_by": user["sub"],
    })
    return {"id": new_user["id"], "email": new_user["email"], "name": new_user["name"]}


@router.delete("/users/{user_id}")
async def admin_delete_user(user_id: str, user: dict = Depends(require_admin)):
    """Delete a user. Admins can only delete users in their own department."""
    target = await db_select_one("user", {"id": user_id})
    if not target:
        raise HTTPException(404, "User not found")

    if user["role"] == "admin":
        dept_id = user.get("dept_id")
        if not dept_id or str(target["dept_id"]) != str(dept_id):
            raise HTTPException(403, "Cannot delete users outside your department")

    await db_delete("user", {"id": user_id})
    return {"message": "User deleted"}


@router.get("/users/{user_id}/briefs")
async def admin_get_user_briefs(
    user_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: dict = Depends(require_admin),
):
    """View paginated brief history for a specific user."""
    target = await db_select_one("user", {"id": user_id})
    if not target:
        raise HTTPException(404, "User not found")

    if user["role"] == "admin":
        dept_id = user.get("dept_id")
        if not dept_id or str(target["dept_id"]) != str(dept_id):
            raise HTTPException(403, "Access denied")

    return await db_select_paginated(
        "brief", {"user_id": user_id}, page=page, page_size=page_size
    )


# ── Brief oversight (admin panel) ───────────────────────────────────────────

@router.get("/briefs")
async def admin_list_briefs(q: Optional[str] = Query(None), user: dict = Depends(require_admin)):
    if user["role"] == "super_admin":
        match = {}
    else:
        dept_id = user.get("dept_id")
        if not dept_id:
            raise HTTPException(403, "No department assigned")
        match = {"dept_id": dept_id}

    if q and q.strip():
        return await db_search_briefs(match, q.strip())
    return await db_select_many("brief", match, order="created_at")


@router.get("/briefs/{brief_id}")
async def admin_get_brief(brief_id: str, user: dict = Depends(require_admin)):
    """View full detail of any brief including share link."""
    brief = await db_select_one("brief", {"id": brief_id})
    if not brief:
        raise HTTPException(404, "Brief not found")

    if user["role"] == "admin":
        dept_id = user.get("dept_id")
        if not dept_id or str(brief["dept_id"]) != str(dept_id):
            raise HTTPException(403, "Access denied")

    share_url = f"{get_settings().frontend_url}/p/{brief['share_token']}"
    return {**brief, "share_url": share_url}


# ── API Key Management (super_admin only) ────────────────────────────────────

@router.post("/api-keys")
async def upsert_api_key(body: ApiKeyIn, user: dict = Depends(require_super_admin)):
    """Configure an AI provider API key. Takes effect immediately — no restart needed."""
    if body.provider not in ("groq", "gemini"):
        raise HTTPException(400, "provider must be 'groq' or 'gemini'")

    now = datetime.now(timezone.utc).isoformat()

    # Store the key value (write-only — never returned)
    await db_upsert(
        "settings",
        {"key": body.provider, "value": body.api_key, "updated_at": now},
        on_conflict="key",
    )

    # Store metadata as separate settings keys
    meta = {
        f"{body.provider}_label": body.label or body.provider,
        f"{body.provider}_model_override": body.model_override or "",
        f"{body.provider}_expiry_date": body.expiry_date or "",
        f"{body.provider}_is_paid": "true" if body.is_paid else "false",
        f"{body.provider}_updated_by": user.get("email", user["sub"]),
        f"{body.provider}_updated_at": now,
    }
    for k, v in meta.items():
        await db_upsert("settings", {"key": k, "value": v, "updated_at": now}, on_conflict="key")

    # Signal AI service to re-initialise its client
    _invalidate_ai_client(body.provider)

    return {
        "provider": body.provider,
        "label": body.label or body.provider,
        "model_override": body.model_override,
        "expiry_date": body.expiry_date,
        "is_paid": body.is_paid,
        "updated_by": user.get("email", user["sub"]),
        "updated_at": now,
        # api_key intentionally omitted from response
    }


@router.get("/api-keys")
async def list_api_keys(user: dict = Depends(require_super_admin)):
    """Return API key metadata. The key value itself is never returned."""
    result = []
    for provider in ("groq", "gemini"):
        key_val = await get_setting(provider, "")
        result.append({
            "provider": provider,
            "is_configured": bool(key_val),
            "label": await get_setting(f"{provider}_label", provider),
            "model_override": await get_setting(f"{provider}_model_override", "") or None,
            "expiry_date": await get_setting(f"{provider}_expiry_date", "") or None,
            "is_paid": (await get_setting(f"{provider}_is_paid", "false")) == "true",
            "updated_by": await get_setting(f"{provider}_updated_by", "") or None,
            "updated_at": await get_setting(f"{provider}_updated_at", "") or None,
        })
    return result


@router.post("/api-keys/{provider}/test")
async def test_api_key(provider: str, user: dict = Depends(require_super_admin)):
    """
    Fire a minimal real request to the provider to verify the configured key works.
    Uses DB-stored key first, falls back to .env.
    """
    if provider not in ("groq", "gemini"):
        raise HTTPException(400, "Unknown provider")

    settings = get_settings()
    api_key = await get_setting(provider, "")

    # Fall back to env var if DB key is empty
    if not api_key:
        api_key = settings.groq_api_key if provider == "groq" else settings.gemini_api_key

    if not api_key:
        return {"provider": provider, "success": False, "error": "No API key configured"}

    try:
        import httpx

        if provider == "groq":
            model_override = await get_setting("groq_model_override", "") or settings.groq_fast_model
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model_override,
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_tokens": 5,
                    },
                )
            if resp.status_code == 200:
                return {"provider": "groq", "success": True}
            return {"provider": "groq", "success": False, "error": resp.text}

        else:  # gemini
            model_override = await get_setting("gemini_model_override", "") or settings.gemini_model
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_override}:generateContent?key={api_key}"
            )
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    url,
                    json={"contents": [{"parts": [{"text": "ping"}]}]},
                )
            if resp.status_code == 200:
                return {"provider": "gemini", "success": True}
            return {"provider": "gemini", "success": False, "error": resp.text}

    except Exception as e:
        return {"provider": provider, "success": False, "error": str(e)}


def _invalidate_ai_client(provider: str):
    """Signal the AI service to re-initialise its client on the next request."""
    try:
        from app.services import ai_service
        if hasattr(ai_service, "_reset_client"):
            ai_service._reset_client(provider)
    except Exception:
        pass
