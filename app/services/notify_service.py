from app.core.db import db_insert
from app.core.websocket import manager


async def _notify(user_id: str, type: str, title: str, body: str, brief_id: str = None):
    data = {"user_id": user_id, "type": type, "title": title, "body": body, "is_read": False}
    if brief_id:
        data["brief_id"] = brief_id
    notification = await db_insert("notifications", data)
    await manager.send_to_user(user_id, {
        "id":         notification["id"],
        "type":       type,
        "title":      title,
        "body":       body,
        "brief_id":   brief_id,
        "created_at": notification.get("created_at"),
    })
    return notification


async def notify_brief_confirmed(user_id: str, brief_id: str, client_name: str):
    return await _notify(user_id, "BRIEF_CONFIRMED", "Brief confirmed",
        f"{client_name} confirmed the brief — ready to begin.", brief_id)


async def notify_brief_rejected(user_id: str, brief_id: str, client_name: str):
    return await _notify(user_id, "BRIEF_REJECTED", "Feedback received",
        f"{client_name} submitted feedback — review and regenerate.", brief_id)


async def notify_brief_resent(user_id: str, brief_id: str, client_name: str):
    return await _notify(user_id, "BRIEF_RESENT", "Brief resent",
        f"Updated brief sent to {client_name} — awaiting confirmation.", brief_id)
