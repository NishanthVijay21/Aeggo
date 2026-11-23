
import hashlib
import hmac
import httpx
from config import settings

BASE = f"https://graph.facebook.com/{settings.WA_API_VERSION}"
HEADERS = {"Authorization": f"Bearer {settings.WA_ACCESS_TOKEN}"}


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    """Checks X-Hub-Signature-256 so only Meta can call your webhook.
    If WA_APP_SECRET is not set (testing only), the check is skipped."""
    if not settings.WA_APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(
        settings.WA_APP_SECRET.encode(), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


async def _post(phone_number_id: str, payload: dict) -> dict:
    payload = {"messaging_product": "whatsapp", **payload}
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            f"{BASE}/{phone_number_id}/messages", json=payload, headers=HEADERS
        )
        r.raise_for_status()
        return r.json()


async def send_text(pnid: str, to: str, text: str) -> dict:
    return await _post(pnid, {"to": to, "type": "text", "text": {"body": text}})


async def send_buttons(pnid: str, to: str, text: str, buttons: list[tuple[str, str]]) -> dict:
    """buttons = [(id, title)], max 3, title max 20 chars."""
    return await _post(pnid, {
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": text},
            "action": {"buttons": [
                {"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in buttons
            ]},
        },
    })


async def send_location_request(pnid: str, to: str, text: str) -> dict:
    """Shows a 'Send location' button inside WhatsApp."""
    return await _post(pnid, {
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "location_request_message",
            "body": {"text": text},
            "action": {"name": "send_location"},
        },
    })
async def send_list(pnid: str, to: str, text: str, button_label: str,
                    rows: list[dict], section_title: str = "Menu") -> dict:
    """rows = [{"id", "title" (max 24), "description" (max 72)}], max 10 rows total."""
    return await _post(pnid, {
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": text},
            "action": {
                "button": button_label[:20],
                "sections": [{"title": section_title[:24], "rows": rows}],
            },
        },
    })
async def upload_media(pnid: str, data: bytes, mime: str = "image/png",
                       filename: str = "qr.png") -> str:
    """Uploads a file to WhatsApp and returns its media id (no public hosting needed)."""
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"{BASE}/{pnid}/media",
            headers=HEADERS,
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (filename, data, mime)},
        )
        r.raise_for_status()
        return r.json()["id"]


async def send_image(pnid: str, to: str, media_id: str, caption: str = "") -> dict:
    return await _post(pnid, {
        "to": to,
        "type": "image",
        "image": {"id": media_id, "caption": caption[:1024]},
    })