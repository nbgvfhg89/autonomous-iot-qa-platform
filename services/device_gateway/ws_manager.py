import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import WebSocket
from sqlalchemy import desc, select
from services.device_gateway.database import AsyncSessionLocal
from services.device_gateway.models import TelemetryEventModel


class TelemetryConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast_event(self, event: Dict[str, Any]):
        now = datetime.now(timezone.utc)
        enriched_event = {
            "timestamp": now.isoformat(),
            **event,
        }

        # Persist telemetry event to PostgreSQL
        async with AsyncSessionLocal() as session:
            db_event = TelemetryEventModel(
                timestamp=now,
                event_type=event.get("event", "UNKNOWN"),
                device_id=event.get("device_id", "system"),
                payload_json=json.dumps(enriched_event),
            )
            session.add(db_event)
            await session.commit()

        # Broadcast to any live WebSocket subscribers
        disconnected = []
        for connection in self.active_connections:
            try:
                await connection.send_json(enriched_event)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn)

    async def get_history(self, device_id: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        async with AsyncSessionLocal() as session:
            stmt = select(TelemetryEventModel).order_by(desc(TelemetryEventModel.id)).limit(limit)
            if device_id:
                stmt = (
                    select(TelemetryEventModel)
                    .where(TelemetryEventModel.device_id == device_id)
                    .order_by(desc(TelemetryEventModel.id))
                    .limit(limit)
                )
            result = await session.execute(stmt)
            rows = result.scalars().all()
            return [json.loads(row.payload_json) for row in reversed(rows)]

