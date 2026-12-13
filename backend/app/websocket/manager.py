import json
from collections import defaultdict
from uuid import UUID

from fastapi import WebSocket


class ConnectionManager:
    """Per-workspace WebSocket room manager."""

    def __init__(self):
        self._rooms: dict[str, dict[WebSocket, UUID]] = defaultdict(dict)

    async def connect(self, workspace_id: str, websocket: WebSocket, user_id: UUID) -> None:
        await websocket.accept()
        self._rooms[workspace_id][websocket] = user_id

    def disconnect(self, workspace_id: str, websocket: WebSocket) -> None:
        room = self._rooms.get(workspace_id)
        if room is not None:
            room.pop(websocket, None)
            if not room:
                self._rooms.pop(workspace_id, None)

    def users(self, workspace_id: str) -> set[UUID]:
        return set(self._rooms.get(workspace_id, {}).values())

    async def broadcast(self, workspace_id: str, payload: dict, *, recipients: set[UUID] | None = None) -> None:
        """Send a JSON payload to the selected connections in a workspace room."""
        try:
            text = json.dumps(payload)
        except (TypeError, ValueError):
            return
        for ws, user_id in list(self._rooms.get(workspace_id, {}).items()):
            if recipients is not None and user_id not in recipients:
                continue
            try:
                await ws.send_text(text)
            except Exception:
                self.disconnect(workspace_id, ws)

    async def resync(self):
        for workspace_id in list(self._rooms):
            await self.broadcast(workspace_id, {"type": "workspace.resync"})


manager = ConnectionManager()
