import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

import db
import flow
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


# Meta calls this once when you register the webhook
@app.get("/webhook")
async def verify(
    mode: str = Query(alias="hub.mode"),
    token: str = Query(alias="hub.verify_token"),
    challenge: str = Query(alias="hub.challenge"),
):
    if mode == "subscribe" and token == settings.WA_VERIFY_TOKEN:
        return PlainTextResponse(challenge)
    raise HTTPException(403, "Verification failed")


# Meta calls this for every incoming message / status update
@app.post("/webhook")
async def receive(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if not wa.verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(403, "Bad signature")

    # Reply 200 immediately; process in the background so Meta doesn't retry
    background.add_task(process, json.loads(raw))
    return {"status": "received"}


async def process(payload: dict):
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages")
            if not messages:          # delivery/read status updates: ignore for now
                continue

            pnid = value["metadata"]["phone_number_id"]
            business = await db.get_business(pnid)
            if not business:
                log.warning("Unknown phone_number_id %s", pnid)
                continue

            names = {c["wa_id"]: c.get("profile", {}).get("name")
                     for c in value.get("contacts", [])}

            for msg in messages:
                wa_phone = "+" + msg["from"]          # E.164
                try:
                    await flow.handle_message(business, wa_phone, msg, names.get(msg["from"]))
                except Exception:
                    log.exception("Failed handling message %s", msg.get("id"))