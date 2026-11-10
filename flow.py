import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import db
import geo
import whatsapp as wa

log = logging.getLogger("wa-bot")

GREETINGS = {"hi", "hii", "hello", "hey", "hai", "namaste", "start", "restart"}

SERVICES = [
    ("svc_food", "Food Delivery"),
    ("svc_hotel", "Hotel Booking"),
    ("svc_auditorium", "Auditorium Booking"),
]


@dataclass
class Ctx:
    business: dict
    customer: dict
    conv: dict
    to: str            
    state: str
    context: dict

    @property
    def pnid(self) -> str:
        return self.business["wa_phone_number_id"]



def parse(msg: dict) -> dict:
    t = msg.get("type")
    out = {"kind": t, "text": None, "button_id": None, "lat": None, "lng": None, "body": None}
    if t == "text":
        out["text"] = msg["text"]["body"].strip()
        out["body"] = out["text"]
    elif t == "location":
        loc = msg["location"]
        out["lat"], out["lng"] = loc["latitude"], loc["longitude"]
        out["text"] = loc.get("name") or loc.get("address")
        out["body"] = f"{out['lat']},{out['lng']}"
    elif t == "interactive":
        br = msg["interactive"].get("button_reply") or msg["interactive"].get("list_reply")
        out["button_id"], out["text"] = br["id"], br["title"]
        out["body"] = br["title"]
    return out


# ---------- outbound helpers (send + log) ----------
async def _log_out(ctx: Ctx, resp: dict, msg_type: str, body: str):
    wa_id = (resp.get("messages") or [{}])[0].get("id")
    await db.log_message(ctx.conv["id"], wa_id, "out", msg_type, body, resp)


async def say(ctx: Ctx, text: str):
    await _log_out(ctx, await wa.send_text(ctx.pnid, ctx.to, text), "text", text)


async def buttons(ctx: Ctx, text: str, btns: list[tuple[str, str]]):
    await _log_out(ctx, await wa.send_buttons(ctx.pnid, ctx.to, text, btns), "button", text)


async def ask_location(ctx: Ctx, text: str):
    await _log_out(ctx, await wa.send_location_request(ctx.pnid, ctx.to, text), "location_request", text)


async def go(ctx: Ctx, state: str, **context_updates):
    ctx.state = state
    ctx.context = {**ctx.context, **context_updates}
    await db.set_state(ctx.conv["id"], state, ctx.context)


def is_greeting(m: dict) -> bool:
    return m["kind"] == "text" and m["text"].lower().strip("!. ") in GREETINGS


# ---------- entry point ----------
async def handle_message(business, wa_phone: str, msg: dict, profile_name: str | None):
    customer = await db.get_or_create_customer(business["id"], wa_phone)
    conv = await db.get_or_create_conversation(business["id"], customer["id"])
    m = parse(msg)

    # dedupe: WhatsApp may retry the same webhook
    is_new = await db.log_message(
        conv["id"], msg["id"], "in", msg.get("type", "text"), m["body"], msg
    )
    if not is_new:
        return

    ctx = Ctx(dict(business), dict(customer), dict(conv), wa_phone,
              conv["state"], dict(conv["context"] or {}))
    ctx.context["profile_name"] = profile_name

    handler = {
        "ASK_LOCATION": on_ask_location,
        "CONFIRM_LOCATION": on_confirm_location,
        "ASK_NAME": on_ask_name,
        "READY": on_ready,
    }.get(ctx.state, on_ask_location)
    await handler(ctx, m)


# ---------- state handlers ----------
async def on_ask_location(ctx: Ctx, m: dict):
    greeted = ctx.context.get("greeted")

    # First "Hi": welcome + ask for location (US-03)
    if is_greeting(m) and not greeted:
        await go(ctx, "ASK_LOCATION", greeted=True)
        return await ask_location(
            ctx,
            f"Welcome to {ctx.business['name']}! 👋\n\n"
            "To find the nearest branch, please share your location "
            "using the button below, or type your area (e.g. Aluva).",
        )
    if is_greeting(m):  # greeted already, just repeat the question
        return await ask_location(ctx, "Please share your location or type your area (e.g. Aluva).")

    # Pin shared from WhatsApp (US-04)
    if m["lat"] is not None:
        lat, lng = m["lat"], m["lng"]
        label = m["text"] or await geo.reverse_geocode(lat, lng)
        return await _propose_location(ctx, label, lat, lng)

    # Typed location (US-04)
    if m["kind"] == "text":
        result = await geo.geocode(m["text"])
        if not result:
            return await ask_location(
                ctx,
                "Sorry, I couldn't find that place. 😕\n"
                "Please share your location pin or type a nearby area/landmark.",
            )
        lat, lng, label = result
        return await _propose_location(ctx, label, lat, lng, raw=m["text"])

    await ask_location(ctx, "Please share your location or type your area.")


async def _propose_location(ctx: Ctx, label: str, lat: float, lng: float, raw: str | None = None):
    branches = await db.list_branches(ctx.business["id"])
    branch, dist, in_range = geo.nearest_branch(branches, lat, lng)

    if branch is None:
        log.warning("No branch with coordinates for business %s", ctx.business["id"])
        await say(ctx, "Sorry, no branches are available right now. Please try again later.")
        return await go(ctx, "ASK_LOCATION")

    log.info("Location %.5f,%.5f -> nearest '%s' %.1f km (radius %s, in_range=%s)",
             lat, lng, branch["name"], dist, branch["service_radius_km"], in_range)

    if not in_range:
        await say(
            ctx,
            f"Sorry, we don't serve *{label}* yet. 😔\n"
            f"The nearest branch is *{branch['name']}*, about {dist:.1f} km away, "
            "which is outside its delivery area.\n\nPlease try another location.",
        )
        return await go(ctx, "ASK_LOCATION")

    addr = await db.save_address(ctx.customer["id"], raw or label, lat, lng, branch["id"])
    await go(ctx, "CONFIRM_LOCATION",
             address_id=str(addr["id"]), branch_id=str(branch["id"]),
             branch_name=branch["name"], place_label=label)
    # US-05: confirm what the bot understood
    await buttons(
        ctx,
        f"I found your location as:\n📍 *{label}*\n\n"
        f"Nearest branch: *{branch['name']}* (~{dist:.1f} km)\n\nIs this correct?",
        [("loc_yes", "Yes, correct"), ("loc_no", "No, change")],
    )


async def on_confirm_location(ctx: Ctx, m: dict):
    if m["button_id"] == "loc_yes":
        await db.confirm_address(ctx.context["address_id"], ctx.customer["id"])
        await go(ctx, "ASK_NAME")
        hint = ctx.context.get("profile_name")
        extra = f" (your WhatsApp name is {hint})" if hint else ""
        return await say(ctx, f"Great! 🙌 What's your name?{extra}")

    if m["button_id"] == "loc_no":
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "No problem. Please share your location again or type your area.")

    # anything else: re-ask
    await buttons(
        ctx, f"Is 📍 *{ctx.context.get('place_label')}* correct?",
        [("loc_yes", "Yes, correct"), ("loc_no", "No, change")],
    )


async def on_ask_name(ctx: Ctx, m: dict):
    name = (m["text"] or "").strip() if m["kind"] == "text" else ""
    if not (2 <= len(name) <= 60):
        return await say(ctx, "Please type your name (2 to 60 characters).")
    name = name.title()

    # English only for now; consent is recorded here (US-69)
    await db.update_customer(
        ctx.customer["id"],
        name=name,
        preferred_language="en",
        consent_given_at=datetime.now(timezone.utc),
    )
    ctx.customer["name"] = name
    await go(ctx, "READY")
    await buttons(
        ctx,
        f"You're all set, {name}! ✅\n"
        f"Branch: *{ctx.context.get('branch_name', 'your branch')}*\n\n"
        "What would you like to do?\n\n"
        "_By chatting with us you agree to receive order and booking updates here._",
        SERVICES,
    )


async def on_ready(ctx: Ctx, m: dict):
    # Returning customer: remembered from the database, show services again.
    if is_greeting(m):
        return await buttons(
            ctx,
            f"Welcome back, {ctx.customer['name']}! 😊\n"
            f"Branch: *{ctx.context.get('branch_name', 'your branch')}*\n\n"
            "What would you like to do?",
            SERVICES,
        )

    # Service buttons (svc_food / svc_hotel / svc_auditorium) and free text land here.
    # Service logic is not built yet.
    await say(ctx, "Thanks! This option is coming in the next step.")