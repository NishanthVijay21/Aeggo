import hmac
import json
import logging
from contextlib import asynccontextmanager
import bookings
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

import db
import flow
import orders
import tracking
import whatsapp as wa
from config import settings

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("wa-bot")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()
    yield
    await db.disconnect()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True}


# ===================== WhatsApp webhook =====================
@app.get("/webhook")
async def verify(
    mode: str = Query(alias="hub.mode"),
    token: str = Query(alias="hub.verify_token"),
    challenge: str = Query(alias="hub.challenge"),
):
    if mode == "subscribe" and token == settings.WA_VERIFY_TOKEN:
        return PlainTextResponse(challenge)
    raise HTTPException(403, "Verification failed")


@app.post("/webhook")
async def receive(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if not wa.verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(403, "Bad signature")
    background.add_task(process, json.loads(raw))
    return {"status": "received"}


async def process(payload: dict):
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            # delivery status updates: log failures so they're not silent
            for st in value.get("statuses", []):
                if st.get("status") == "failed":
                    log.error("WhatsApp delivery FAILED for %s: %s",
                              st.get("id"), st.get("errors"))
            messages = value.get("messages")
            if not messages:
                continue

            pnid = value["metadata"]["phone_number_id"]
            business = await db.get_business(pnid)
            if not business:
                log.warning("Unknown phone_number_id %s", pnid)
                continue

            names = {c["wa_id"]: c.get("profile", {}).get("name")
                     for c in value.get("contacts", [])}

            for msg in messages:
                wa_phone = "+" + msg["from"]
                try:
                    await flow.handle_message(business, wa_phone, msg, names.get(msg["from"]))
                except Exception:
                    log.exception("Failed handling message %s", msg.get("id"))


# ===================== Admin API (the future dashboard calls these) =====================
def require_key(x_api_key: str = Header(default="")):
    if not hmac.compare_digest(x_api_key.encode(), settings.ADMIN_API_KEY.encode()):
        raise HTTPException(401, "Invalid API key")


class PaidIn(BaseModel):
    provider_ref: str | None = None    # UPI reference / gateway payment id


class StatusIn(BaseModel):
    status: str                        # PREPARING | OUT_FOR_DELIVERY | DELIVERED
    rider_name: str | None = None
    rider_phone: str | None = None


class LocationIn(BaseModel):
    lat: float
    lng: float


@app.post("/admin/orders/{order_no}/mark-paid", dependencies=[Depends(require_key)])
async def mark_paid(order_no: int, body: PaidIn = PaidIn()):
    """Cashier confirms the UPI payment arrived. A payment gateway webhook would call
    orders.confirm_payment() the same way."""
    try:
        changed = await orders.confirm_payment(order_no, body.provider_ref)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "changed": changed}
@app.post("/admin/bookings/{booking_no}/mark-paid", dependencies=[Depends(require_key)])
async def mark_booking_paid(booking_no: int, body: PaidIn = PaidIn()):
    """Cashier confirms a room booking's UPI payment arrived. A payment gateway webhook
    would call bookings.confirm_room_payment() the same way."""
    try:
        changed = await bookings.confirm_room_payment(booking_no, body.provider_ref)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "changed": changed}
@app.post("/admin/auditorium-bookings/{booking_no}/mark-paid", dependencies=[Depends(require_key)])
async def mark_hall_paid(booking_no: int, body: PaidIn = PaidIn()):
    """Cashier confirms an auditorium booking's UPI payment arrived."""
    try:
        changed = await bookings.confirm_hall_payment(booking_no, body.provider_ref)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "changed": changed}


@app.post("/admin/orders/{order_no}/status", dependencies=[Depends(require_key)])
async def update_status(order_no: int, body: StatusIn):
    try:
        o = await orders.set_status(order_no, body.status, body.rider_name, body.rider_phone)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "status": o["status"]}


@app.post("/admin/orders/{order_no}/location", dependencies=[Depends(require_key)])
async def update_location(order_no: int, body: LocationIn):
    try:
        await orders.update_rider_location(order_no, body.lat, body.lng)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


# ===================== Customer tracking page =====================
@app.get("/track/{token}", response_class=HTMLResponse)
async def track(token: str):
    t = await db.get_tracking(token)
    if not t:
        raise HTTPException(404, "Tracking link not found")
    return tracking.render_tracking(t)