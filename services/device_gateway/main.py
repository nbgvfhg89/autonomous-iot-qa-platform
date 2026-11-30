from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional
from fastapi import Depends, FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from services.device_gateway.database import Base, engine, get_db, get_redis_client
from services.device_gateway.models import DeviceModel
from services.device_gateway.schemas import (
    CommandResponse,
    DeviceCommand,
    DeviceInfo,
    DeviceRegisterRequest,
)
from services.device_gateway.ws_manager import TelemetryConnectionManager

manager = TelemetryConnectionManager()
CACHE_TTL_SECONDS = 300


def _to_schema(model: DeviceModel) -> DeviceInfo:
    return DeviceInfo(
        device_id=model.device_id,
        name=model.name,
        protocol=model.protocol,
        status=model.status,
        power_state=model.power_state,
        volume=model.volume,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create PostgreSQL tables on startup and seed default devices if empty
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    from services.device_gateway.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        existing = await session.get(DeviceModel, "dev-001")
        if not existing:
            session.add_all([
                DeviceModel(device_id="dev-001", name="Living Room Soundbar", protocol="HTTP/SSDP"),
                DeviceModel(device_id="dev-002", name="Smart TV Hub", protocol="WebSocket"),
            ])
            await session.commit()
    yield
    await engine.dispose()


app = FastAPI(
    title="Autonomous IoT QA & Device Gateway",
    description="Cloud-native device control and automated testing service",
    version="0.6.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health_check():
    redis = get_redis_client()
    redis_ok = await redis.ping()
    await redis.aclose()
    return {"status": "healthy", "service": "device_gateway", "redis": redis_ok, "postgres": True}


@app.get("/devices/discover", response_model=List[DeviceInfo])
async def discover_devices(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DeviceModel))
    return [_to_schema(row) for row in result.scalars().all()]


@app.post("/devices/register", response_model=DeviceInfo, status_code=status.HTTP_201_CREATED)
async def register_device(payload: DeviceRegisterRequest, db: AsyncSession = Depends(get_db)):
    existing = await db.get(DeviceModel, payload.device_id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Device '{payload.device_id}' is already registered",
        )

    db_device = DeviceModel(
        device_id=payload.device_id,
        name=payload.name,
        protocol=payload.protocol,
    )
    db.add(db_device)
    await db.commit()
    await db.refresh(db_device)

    schema_obj = _to_schema(db_device)
    redis = get_redis_client()
    await redis.set(f"device:{payload.device_id}", schema_obj.model_dump_json(), ex=CACHE_TTL_SECONDS)
    await redis.aclose()

    await manager.broadcast_event({
        "event": "DEVICE_REGISTERED",
        "device_id": payload.device_id,
        "protocol": payload.protocol,
    })
    return schema_obj


@app.get("/devices/{device_id}", response_model=DeviceInfo)
async def get_device_status(device_id: str, db: AsyncSession = Depends(get_db)):
    redis = get_redis_client()
    cached = await redis.get(f"device:{device_id}")
    if cached:
        await redis.aclose()
        return DeviceInfo.model_validate_json(cached)

    db_device = await db.get(DeviceModel, device_id)
    if not db_device:
        await redis.aclose()
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")

    schema_obj = _to_schema(db_device)
    await redis.set(f"device:{device_id}", schema_obj.model_dump_json(), ex=CACHE_TTL_SECONDS)
    await redis.aclose()
    return schema_obj


@app.post("/devices/{device_id}/command", response_model=CommandResponse)
async def send_device_command(device_id: str, command: DeviceCommand, db: AsyncSession = Depends(get_db)):
    db_device = await db.get(DeviceModel, device_id)
    if not db_device:
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")

    action = command.action.upper()
    if action == "POWER_ON":
        db_device.power_state = "ON"
    elif action == "POWER_OFF":
        db_device.power_state = "OFF"
    elif action == "SET_VOLUME":
        if command.value is None:
            raise HTTPException(status_code=400, detail="SET_VOLUME requires a 'value' between 0 and 100")
        db_device.volume = command.value
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported command action: {command.action}")

    await db.commit()
    await db.refresh(db_device)

    schema_obj = _to_schema(db_device)
    redis = get_redis_client()
    await redis.set(f"device:{device_id}", schema_obj.model_dump_json(), ex=CACHE_TTL_SECONDS)
    await redis.aclose()

    await manager.broadcast_event({
        "event": "COMMAND_EXECUTED",
        "device_id": device_id,
        "action": action,
        "power_state": db_device.power_state,
        "volume": db_device.volume,
    })

    return CommandResponse(
        device_id=device_id,
        executed_action=action,
        updated_state=schema_obj,
    )


@app.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deregister_device(device_id: str, db: AsyncSession = Depends(get_db)):
    db_device = await db.get(DeviceModel, device_id)
    if not db_device:
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")

    await db.delete(db_device)
    await db.commit()

    redis = get_redis_client()
    await redis.delete(f"device:{device_id}")
    await redis.aclose()

    await manager.broadcast_event({
        "event": "DEVICE_DEREGISTERED",
        "device_id": device_id,
    })
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/telemetry/history", response_model=List[Dict[str, Any]])
async def get_telemetry_history(
    device_id: Optional[str] = Query(None, description="Filter events by device ID"),
    limit: int = Query(20, ge=1, le=100, description="Max events to return"),
):
    return await manager.get_history(device_id=device_id, limit=limit)


@app.websocket("/ws/telemetry")
async def telemetry_stream(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            message = await websocket.receive_text()
            if message.strip().lower() == "ping":
                await websocket.send_json({"event": "PONG", "status": "connected"})
    except WebSocketDisconnect:
        manager.disconnect(websocket)
