import bcrypt
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from app.core.db import db_insert, db_select_one
from app.core.auth import create_token, get_current_user

router = APIRouter(prefix="/auth", tags=["auth"])


class RegisterIn(BaseModel):
    email: str
    password: str
    name: str = ""


class LoginIn(BaseModel):
    email: str
    password: str


class SuperAdminRegisterIn(BaseModel):
    name: str
    email: str
    password: str


@router.post("/login")
async def login(body: LoginIn):
    user = None
    role = None
    table = None

    for t, r in [("super_admin", "super_admin"), ("admin", "admin"), ("user", "user")]:
        u = await db_select_one(t, {"email": body.email})
        if u and bcrypt.checkpw(body.password.encode(), u["password_hash"].encode()):
            user = u
            role = r
            table = t
            break

    if not user:
        raise HTTPException(401, "Invalid credentials")

    dept_id = user.get("dept_id") if table in ("admin", "user") else None
    token = create_token(str(user["id"]), user["email"], role=role, dept_id=dept_id)

    result = {"token": token, "role": role, "user": {"id": user["id"], "email": user["email"], "name": user.get("name", "")}}
    if dept_id:
        result["user"]["dept_id"] = dept_id
    return result


@router.post("/register/super-admin")
async def register_super_admin(body: SuperAdminRegisterIn):
    for table in ("super_admin", "admin", "user"):
        existing = await db_select_one(table, {"email": body.email})
        if existing:
            raise HTTPException(400, "Email already registered")

    hashed = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    sa = await db_insert("super_admin", {
        "name": body.name,
        "email": body.email,
        "password_hash": hashed,
    })
    token = create_token(str(sa["id"]), sa["email"], role="super_admin")
    return {"token": token, "role": "super_admin", "user": {"id": sa["id"], "email": sa["email"], "name": sa["name"]}}


@router.get("/me")
async def get_me(user: dict = Depends(get_current_user)):
    """Return the full profile of the currently logged-in account."""
    role = user.get("role")
    user_id = user["sub"]

    table_map = {"super_admin": "super_admin", "admin": "admin", "user": "user"}
    table = table_map.get(role)
    if not table:
        raise HTTPException(403, "Unknown role")

    record = await db_select_one(table, {"id": user_id})
    if not record:
        raise HTTPException(404, "Account not found")

    # Strip sensitive field
    record.pop("password_hash", None)

    return {
        "id": record["id"],
        "email": record["email"],
        "name": record.get("name", ""),
        "role": role,
        "dept_id": record.get("dept_id"),
        "created_at": record.get("created_at"),
    }
