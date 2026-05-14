import json
from fastapi import WebSocket
from typing import Dict, List


class ConnectionManager:
    def __init__(self):
        # FIX: one active socket per user — each new connect replaces the previous one.
        # This prevents the notification-storm caused by multiple open sockets
        # accumulating across React StrictMode double-mounts and rapid reconnects.
        self.active: Dict[str, WebSocket] = {}

    async def connect(self, user_id: str, ws: WebSocket):
        await ws.accept()
        # Close any existing socket for this user before storing the new one
        existing = self.active.get(str(user_id))
        if existing and existing is not ws:
            try:
                await existing.close()
            except Exception:
                pass
        self.active[str(user_id)] = ws

    def disconnect(self, user_id: str, ws: WebSocket):
        current = self.active.get(str(user_id))
        if current is ws:
            del self.active[str(user_id)]

    async def send_to_user(self, user_id: str, data: dict):
        ws = self.active.get(str(user_id))
        if not ws:
            return
        try:
            await ws.send_text(json.dumps(data, default=str))
        except Exception:
            # Socket is dead — remove it
            self.active.pop(str(user_id), None)


manager = ConnectionManager()
