from supabase import create_client, Client
from app.core.config import get_settings

_client: Client | None = None


def get_db() -> Client:
    global _client
    if _client is None:
        s = get_settings()
        _client = create_client(s.supabase_url, s.supabase_service_key)
    return _client


async def get_setting(key: str, fallback: str = "") -> str:
    try:
        res = get_db().table("settings").select("value").eq("key", key).single().execute()
        if res.data and res.data.get("value"):
            return res.data["value"]
    except Exception:
        pass
    return fallback or ""


async def db_insert(table: str, data: dict) -> dict:
    res = get_db().table(table).insert(data).execute()
    return res.data[0]


async def db_update(table: str, match: dict, data: dict) -> dict:
    q = get_db().table(table).update(data)
    for k, v in match.items():
        q = q.eq(k, v)
    res = q.execute()
    return res.data[0] if res.data else {}


async def db_select_one(table: str, match: dict) -> dict | None:
    q = get_db().table(table).select("*")
    for k, v in match.items():
        q = q.eq(k, v)
    res = q.execute()
    return res.data[0] if res.data else None


async def db_select_many(table: str, match: dict, order: str = "created_at", desc: bool = True) -> list:
    q = get_db().table(table).select("*")
    for k, v in match.items():
        q = q.eq(k, v)
    q = q.order(order, desc=desc)
    res = q.execute()
    return res.data or []


async def db_delete(table: str, match: dict) -> None:
    q = get_db().table(table).delete()
    for k, v in match.items():
        q = q.eq(k, v)
    q.execute()


async def db_select_paginated(
    table: str,
    match: dict,
    page: int = 1,
    page_size: int = 20,
    order: str = "created_at",
    desc: bool = True,
) -> dict:
    """Return paginated results with total count."""
    offset = (page - 1) * page_size
    q = get_db().table(table).select("*", count="exact")
    for k, v in match.items():
        q = q.eq(k, v)
    q = q.order(order, desc=desc).range(offset, offset + page_size - 1)
    res = q.execute()
    return {
        "items": res.data or [],
        "total": res.count or 0,
        "page": page,
        "page_size": page_size,
        "pages": max(1, -(-( res.count or 0) // page_size)),
    }


async def db_upsert(table: str, data: dict, on_conflict: str) -> dict:
    """Insert or update a row. on_conflict is the column name(s) to match on."""
    res = get_db().table(table).upsert(data, on_conflict=on_conflict).execute()
    return res.data[0] if res.data else {}


async def db_search_briefs(match: dict, query: str, order: str = "created_at", desc: bool = True) -> list:
    """
    Search briefs by a free-text query against client_name and project_title
    (case-insensitive). `match` is used for exact-equality pre-filters
    (e.g. user_id, dept_id).
    """
    term = f"%{query}%"
    q = get_db().table("brief").select("*")
    for k, v in match.items():
        q = q.eq(k, v)
    # Supabase postgrest: or() with ilike for case-insensitive partial match
    q = q.or_(f"client_name.ilike.{term},project_title.ilike.{term}")
    q = q.order(order, desc=desc)
    res = q.execute()
    return res.data or []
