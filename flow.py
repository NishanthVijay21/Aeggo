"""Conversation flow.
Onboarding : ASK_LOCATION -> CONFIRM_LOCATION -> ASK_NAME -> READY
Food       : FOOD_MENU -> FOOD_QTY -> FOOD_CART -> FOOD_CONFIRM -> AWAIT_PAYMENT -> READY
After payment, status updates and notifications are driven by orders.py.
"""
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import ai
import db
import geo
import orders
import payments
import whatsapp as wa
from config import settings
from payments import inr
import hotel_ai
from hotel_utils import (beds_label, checkout_text, fmt, nights_word,
                         price_stay, room_caption, today_ist)
import json
import bookings
import aud_ai
from aud_utils import (SLOTS, checkout_text as aud_checkout_text, event_label,
                       hall_caption, price_hall, slot_label)
log = logging.getLogger("wa-bot")

GREETINGS = {"hi", "hii", "hello", "hey", "hai", "namaste", "start", "restart"}
TRACK_WORDS = {"track", "track order", "order status", "status", "where is my order"}

SERVICES = [
    ("svc_food", "Food Delivery"),
    ("svc_hotel", "Hotel Booking"),
    ("svc_auditorium", "Auditorium Booking"),
]

PAY_BUTTONS = [
    ("pay_check", "Check payment"),
    ("pay_resend", "Resend QR"),
    ("pay_cancel", "Cancel order"),
]

MAX_QTY = 20
MAX_NIGHTS = 30
MAX_GUESTS = 10
MAX_BEDS = 6
MAX_ROOM_CARDS = 6
ROOM_PAY_BUTTONS = [("rpay_check", "Check payment"), ("rpay_resend", "Resend QR"),
                    ("rpay_cancel", "Cancel booking")]
BOOKING_WORDS = {"my booking", "my bookings", "booking", "bookings", "booking status",
                 "my room", "my reservation", "my reservations"}
MAX_HEADCOUNT = 2000
MAX_HALL_CARDS = 4
AUD_CONTROLS = [("aud_date", "Change date"), ("aud_slot", "Change slot"), ("aud_guests", "Change headcount")]
HALL_PAY_BUTTONS = [("apay_check", "Check payment"), ("apay_resend", "Resend QR"),
                    ("apay_cancel", "Cancel booking")]
BOOKING_WORDS = {"my booking", "my bookings", "booking", "bookings", "booking status",
                 "my room", "my reservation", "my reservations",
                 "my orders", "my order", "orders", "order history", "my history", "history"}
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


# =====================================================================
# Parsing + outbound helpers
# =====================================================================
def parse(msg: dict) -> dict:
    t = msg.get("type")
    out = {
        "kind": t, "text": None, "button_id": None,
        "lat": None, "lng": None, "body": None, "flow_data": None,
    }
    if t == "text":
        out["text"] = msg["text"]["body"].strip()
        out["body"] = out["text"]
    elif t == "location":
        loc = msg["location"]
        out["lat"], out["lng"] = loc["latitude"], loc["longitude"]
        out["text"] = loc.get("name") or loc.get("address")
        out["body"] = f"{out['lat']},{out['lng']}"
    elif t == "interactive":
        inter = msg["interactive"]
        if inter.get("type") == "nfm_reply":
            raw = inter["nfm_reply"].get("response_json") or "{}"
            try:
                out["flow_data"] = json.loads(raw)
            except json.JSONDecodeError:
                out["flow_data"] = {}
            out["body"] = raw
        else:
            br = inter.get("button_reply") or inter.get("list_reply")
            out["button_id"], out["text"] = br["id"], br["title"]
            out["body"] = br["title"]
    return out


async def _log_out(ctx: Ctx, resp: dict, msg_type: str, body: str):
    wa_id = (resp.get("messages") or [{}])[0].get("id")
    await db.log_message(ctx.conv["id"], wa_id, "out", msg_type, body, resp)


async def say(ctx: Ctx, text: str):
    await _log_out(ctx, await wa.send_text(ctx.pnid, ctx.to, text), "text", text)


async def buttons(ctx: Ctx, text: str, btns: list[tuple[str, str]]):
    text = text[:1024]   # WhatsApp limit for button message bodies
    await _log_out(ctx, await wa.send_buttons(ctx.pnid, ctx.to, text, btns), "button", text)


async def ask_location(ctx: Ctx, text: str):
    await _log_out(ctx, await wa.send_location_request(ctx.pnid, ctx.to, text), "location_request", text)


async def send_list(ctx: Ctx, text: str, button_label: str, rows: list[dict]):
    await _log_out(ctx, await wa.send_list(ctx.pnid, ctx.to, text, button_label, rows), "list", text)
async def send_hotel_flow(ctx: Ctx, body_text: str):
    resp = await wa.send_flow(
        ctx.pnid,
        ctx.to,
        body_text=body_text,
        cta_label="Select stay details",
        flow_id=settings.HOTEL_FLOW_ID,
        screen="HOTEL_DETAILS",
        data={"min_date": today_ist().isoformat()},
        mode=settings.HOTEL_FLOW_MODE,
        flow_token=f"hotel_{ctx.conv['id']}",
    )
    await _log_out(ctx, resp, "flow", body_text)

async def go(ctx: Ctx, state: str, **context_updates):
    ctx.state = state
    ctx.context = {**ctx.context, **context_updates}
    await db.set_state(ctx.conv["id"], state, ctx.context)


def is_greeting(m: dict) -> bool:
    return m["kind"] == "text" and m["text"].lower().strip("!. ") in GREETINGS


# =====================================================================
# Entry point
# =====================================================================
async def handle_message(business, wa_phone: str, msg: dict, profile_name: str | None):
    customer = await db.get_or_create_customer(business["id"], wa_phone)
    conv = await db.get_or_create_conversation(business["id"], customer["id"])
    m = parse(msg)

    is_new = await db.log_message(
        conv["id"], msg["id"], "in", msg.get("type", "text"), m["body"], msg
    )
    if not is_new:
        return

    ctx = Ctx(dict(business), dict(customer), dict(conv), wa_phone,
              conv["state"], dict(conv["context"] or {}))
    ctx.context["profile_name"] = profile_name

    # Tracking works from any state except early onboarding, and never changes the state
    bid = m["button_id"] or ""
    wants_track = bid.startswith("track_") or (
        m["kind"] == "text" and m["text"].lower().strip("?!. ") in TRACK_WORDS
    )
    if wants_track and ctx.state not in ("ASK_LOCATION", "CONFIRM_LOCATION", "ASK_NAME"):
        return await send_tracking(ctx, bid.removeprefix("track_") if bid.startswith("track_") else None)
    wants_bookings = (
        bid.startswith(("bk_", "ab_", "od_")) or bid == "mybookings"
        or (bid.startswith("rpay_") and ctx.state != "HOTEL_PAY")        # old payment buttons
        or (bid.startswith("apay_") and ctx.state != "AUD_PAY")
        or (m["kind"] == "text" and m["text"].lower().strip("?!. ") in BOOKING_WORDS)
    )
    if wants_bookings and ctx.state not in ("ASK_LOCATION", "CONFIRM_LOCATION", "ASK_NAME"):
                return await send_my_bookings(ctx, bid if bid.startswith(("bk_", "ab_", "od_")) else None)
# Scenario B: a full request typed in one message
    if (m["kind"] == "text" and not is_greeting(m)
            and ctx.state in ("ASK_LOCATION", "READY", "FOOD_MENU", "FOOD_CART", "FOOD_CONFIRM")
            and ai.looks_like_order(m["text"])):
        if await handle_order_message(ctx, m):
            return
        if ctx.state == "ASK_LOCATION":
            return await ask_location(
                ctx,
                "Sorry, I couldn't process your order right now. 🙏\n"
                "Please share your location pin or type just your area (e.g. Petta, Ernakulam) first.",
            )
    # From anywhere in the food flow, "Hi" or a service button goes back to services
    if ctx.state.startswith(("FOOD_", "HOTEL_", "AUD_")) and (is_greeting(m) or bid.startswith("svc_")):
        await go(ctx, "READY")

    handler = {
        "ASK_LOCATION": on_ask_location,
        "CONFIRM_LOCATION": on_confirm_location,
        "ASK_NAME": on_ask_name,
        "READY": on_ready,
        "FOOD_MENU": on_food_menu,
        "FOOD_QTY": on_food_qty,
        "FOOD_CART": on_food_cart,
        "FOOD_CONFIRM": on_food_confirm,
        "FOOD_PICK": on_food_pick,
        "AWAIT_PAYMENT": on_await_payment,
        "HOTEL_DATES": on_hotel_dates,
        "HOTEL_GUESTS": on_hotel_guests,
        "HOTEL_BEDS": on_hotel_beds,
        "HOTEL_ROOMS": on_hotel_rooms,
        "HOTEL_CHECKOUT": on_hotel_checkout,
        "HOTEL_PAY": on_hotel_pay,
        "AUD_DATE": on_aud_date,
        "AUD_SLOT": on_aud_slot,
        "AUD_GUESTS": on_aud_guests,
        "AUD_EVENT": on_aud_event,
        "AUD_HALLS": on_aud_halls,
        "AUD_CHECKOUT": on_aud_checkout,
        "AUD_PAY": on_aud_pay,
    }.get(ctx.state, on_ask_location)
    await handler(ctx, m)


# =====================================================================
# FREE TEXT / UNKNOWN INPUT: one place for everything the bot can't interpret.
# Later, replace the body with AI parsing ("I want 2 dosas at Aluva").
# =====================================================================
async def handle_free_text(ctx: Ctx, m: dict):
    await say(ctx, "Sorry, I didn't understand that. 🙏\nPlease use the options below.")
    await resend_prompt(ctx)


async def resend_prompt(ctx: Ctx):
    s = ctx.state
    if s == "READY":
        await send_services(ctx, "What would you like to do?")
    elif s == "FOOD_MENU":
        await send_menu(ctx)
    elif s == "FOOD_QTY":
        await send_qty_prompt(ctx)
    elif s == "FOOD_CART":
        await send_cart(ctx)
    elif s == "FOOD_CONFIRM":
        await send_summary(ctx)
    elif s == "AWAIT_PAYMENT":
        await send_pay_buttons(ctx)
    elif s == "FOOD_PICK":                  # <-- new
        await send_menu(ctx)    
    elif s == "CONFIRM_LOCATION":
        await buttons(
            ctx, f"Is 📍 *{ctx.context.get('place_label')}* correct?",
            [("loc_yes", "Yes, correct"), ("loc_no", "No, change")],
        )
    elif s == "ASK_NAME":
        await say(ctx, "What's your name?")
    elif s == "HOTEL_DATES":
        await ask_dates(ctx)
    elif s == "HOTEL_GUESTS":
        await ask_guests(ctx)
    elif s == "HOTEL_BEDS":
        await ask_beds(ctx)
    elif s == "HOTEL_ROOMS":
        await buttons(ctx, "Tap *Select this room* on a room above, or:",
                      [("htl_other", "Other rooms"), ("htl_dates", "Change dates")])
    elif s == "HOTEL_ROOM":
        room = next((r for r in await available_rooms(ctx)
                     if str(r["id"]) == _stay(ctx).get("room_id")), None)
        if room:
            await send_room_detail(ctx, room, with_photos=False)
        else:
            await show_rooms(ctx)
    elif s == "HOTEL_CHECKOUT":
        await send_checkout(ctx)
    elif s == "HOTEL_PAY":
        await buttons(ctx, "After paying, tap *Check payment*. We'll also message you here "
                           "as soon as it's confirmed. ✅", ROOM_PAY_BUTTONS)
    elif s == "AUD_DATE":
        await ask_aud_date(ctx)
    elif s == "AUD_SLOT":
        await ask_slot(ctx)
    elif s == "AUD_GUESTS":
        await ask_headcount(ctx)
    elif s == "AUD_EVENT":
        await ask_event(ctx)
    elif s == "AUD_HALLS":
        await buttons(ctx, "Tap *Select this hall* on a hall above, or:", AUD_CONTROLS)
    elif s == "AUD_CHECKOUT":
        await send_aud_checkout(ctx)
    elif s == "AUD_PAY":
        await buttons(ctx, "After paying, tap *Check payment*. We'll also message you here "
                           "as soon as it's confirmed. ✅", HALL_PAY_BUTTONS)
    else:
        await ask_location(ctx, "Please share your location or type your area.")


# =====================================================================
# ONBOARDING
# =====================================================================
async def on_ask_location(ctx: Ctx, m: dict):
    greeted = ctx.context.get("greeted")

    if is_greeting(m) and not greeted:
        await go(ctx, "ASK_LOCATION", greeted=True)
        return await ask_location(
            ctx,
            f"Welcome to {ctx.business['name']}! 👋\n\n"
            "To find the nearest branch, please share your location "
            "using the button below, or type your area (e.g. Aluva).",
        )
    if is_greeting(m):
        return await ask_location(ctx, "Please share your location or type your area (e.g. Aluva).")

    if m["lat"] is not None:
        lat, lng = m["lat"], m["lng"]
        label = m["text"] or await geo.reverse_geocode(lat, lng)
        return await _propose_location(ctx, label, lat, lng)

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
    await buttons(
        ctx,
        f"I found your location as:\n📍 *{label}*\n\n"
        f"Nearest branch: *{branch['name']}* (~{dist:.1f} km)\n\nIs this correct?",
        [("loc_yes", "Yes, correct"), ("loc_no", "No, change")],
    )


async def on_confirm_location(ctx: Ctx, m: dict):
    if m["button_id"] == "loc_yes":
        await db.confirm_address(ctx.context["address_id"], ctx.customer["id"])
        if ctx.customer.get("name"):
            await go(ctx, "READY", cart={})
            pending = ctx.context.get("pending_request")
            if pending:
                await go(ctx, "READY", pending_request=None)
                return await apply_order_request(ctx, pending["items"])
            return await send_services(ctx, "Location saved ✅ What would you like to do?")
        await go(ctx, "ASK_NAME", cart={})
        hint = ctx.context.get("profile_name")
        extra = f" (your WhatsApp name is {hint})" if hint else ""
        return await say(ctx, f"Great! 🙌 What's your name?{extra}")

    if m["button_id"] == "loc_no":
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "No problem. Please share your location again or type your area.")

    await handle_free_text(ctx, m)


async def on_ask_name(ctx: Ctx, m: dict):
    name = (m["text"] or "").strip() if m["kind"] == "text" else ""
    if ai.looks_like_order(name):
        return await say(ctx, "Please type your name first, then I can take your order! 😊")
    
    if not (2 <= len(name) <= 60):
        return await say(ctx, "Please type your name (2 to 60 characters).")
    name = name.title()

    await db.update_customer(
        ctx.customer["id"],
        name=name,
        preferred_language="en",
        consent_given_at=datetime.now(timezone.utc),  # US-69
    )
    ctx.customer["name"] = name
    await go(ctx, "READY")
    pending = ctx.context.get("pending_request")
    if pending:
        await go(ctx, "READY", pending_request=None)
        return await apply_order_request(
            ctx, pending["items"], intro=f"Thanks {name}! ✅ Here's your order:"
        )
    await send_services(
        ctx,
        f"You're all set, {name}! ✅\n"
        f"Branch: *{ctx.context.get('branch_name', 'your branch')}*\n\n"
        "What would you like to do?\n\n"
        "_By chatting with us you agree to receive order and booking updates here._",
    )


# =====================================================================
# SERVICES
# =====================================================================
async def send_services(ctx: Ctx, text: str):
    await send_list(ctx, text, "View options", [
        {"id": "svc_food", "title": "Food Delivery", "description": "Order from the menu"},
        {"id": "svc_hotel", "title": "Hotel Booking", "description": "Book a room"},
        {"id": "svc_auditorium", "title": "Auditorium Booking", "description": "Book a hall for your event"},
        {"id": "mybookings", "title": "My orders & bookings", "description": "Food orders, rooms and halls"},
    ])


async def on_ready(ctx: Ctx, m: dict):
    if is_greeting(m):
        return await send_services(
            ctx,
            f"Welcome back, {ctx.customer['name']}! 😊\n"
            f"Branch: *{ctx.context.get('branch_name', 'your branch')}*\n\n"
            "What would you like to do?",
        )

    if m["button_id"] == "svc_food":
        return await start_food(ctx)
    if m["button_id"] == "svc_hotel":
        return await start_hotel(ctx)

    if m["button_id"] == "svc_auditorium":
        return await start_auditorium(ctx)

    await handle_free_text(ctx, m)


# =====================================================================
# FOOD: menu -> qty -> cart
# =====================================================================
def calc_subtotal(cart: dict) -> float:
    return sum(i["price"] * i["qty"] for i in cart.values())


def calc_prep_time(cart: dict) -> int:
    """Prep time adds up with quantity: each unit adds its prep time."""
    return sum(i["prep"] * i["qty"] for i in cart.values())


def price_cart(cart: dict) -> dict:
    subtotal = round(calc_subtotal(cart), 2)
    fee = round(settings.DELIVERY_FEE, 2)
    tax = round(subtotal * settings.TAX_PERCENT / 100, 2)
    return {
        "subtotal": subtotal, "fee": fee, "tax": tax,
        "total": round(subtotal + fee + tax, 2), "prep": calc_prep_time(cart),
    }


def cart_text(cart: dict) -> str:
    lines = ["🛒 *Your cart*", ""]
    for i in cart.values():
        lines.append(f"{i['qty']} × {i['name']}: {inr(i['price'] * i['qty'])} ({i['prep'] * i['qty']} min)")
    lines += [
        "",
        f"Subtotal: *{inr(calc_subtotal(cart))}*",
        f"⏱ Estimated preparation time: *{calc_prep_time(cart)} min*",
    ]
    return "\n".join(lines)


async def start_food(ctx: Ctx):
    branch_id = ctx.context.get("branch_id") or await db.get_default_branch_id(ctx.customer["id"])
    if not branch_id:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "Please share your location first so I can find your branch.")

    updates = {"branch_id": str(branch_id), "cart": ctx.context.get("cart") or {}}
    if not ctx.context.get("branch_name"):
        branch = await db.get_branch(branch_id)
        updates["branch_name"] = branch["name"] if branch else "your branch"

    await go(ctx, "FOOD_MENU", **updates)
    await send_menu(ctx)


async def send_menu(ctx: Ctx):
    items = await db.list_menu_items(ctx.context["branch_id"])
    if not items:
        await go(ctx, "READY")
        return await send_services(
            ctx, "Sorry, the menu isn't available right now. 😔\nPlease choose another option:"
        )

    rows = [{
        "id": f"item_{i['id']}",
        "title": i["name"][:24],
        "description": (f"{inr(i['price'])} • {i['prep_time_min']} min"
                        + (f" • {i['description']}" if i["description"] else ""))[:72],
    } for i in items]

    body = f"🍽️ Here's the menu at *{ctx.context.get('branch_name', 'your branch')}*.\nTap *View Menu* to pick an item."
    cart = ctx.context.get("cart") or {}
    if cart:
        body += f"\n\n🛒 In cart: {sum(i['qty'] for i in cart.values())} item(s) • {inr(calc_subtotal(cart))}"
    await send_list(ctx, body, "View Menu", rows)


async def on_food_menu(ctx: Ctx, m: dict):
    bid = m["button_id"] or ""
    if bid.startswith("item_"):
        item = await db.get_menu_item(bid.removeprefix("item_"), ctx.context["branch_id"])
        if not item:
            await say(ctx, "Sorry, that item is no longer available. 😔")
            return await send_menu(ctx)
        await go(ctx, "FOOD_QTY", selected_item={
            "id": str(item["id"]),
            "name": item["name"],
            "price": float(item["price"]),
            "prep": int(item["prep_time_min"]),
        })
        return await send_qty_prompt(ctx)

    await handle_free_text(ctx, m)


async def send_qty_prompt(ctx: Ctx):
    it = ctx.context["selected_item"]
    await buttons(
        ctx,
        f"*{it['name']}*: {inr(it['price'])} • {it['prep']} min each\n\n"
        f"How many would you like? Tap a button or type a number (1 to {MAX_QTY}).",
        [("qty_1", "1"), ("qty_2", "2"), ("qty_3", "3")],
    )


async def on_food_qty(ctx: Ctx, m: dict):
    qty = None
    if (m["button_id"] or "").startswith("qty_"):
        qty = int(m["button_id"].removeprefix("qty_"))
    elif m["kind"] == "text" and re.fullmatch(r"\d{1,3}", m["text"]):
        qty = int(m["text"])
        if not 1 <= qty <= MAX_QTY:
            await say(ctx, f"Please enter a quantity between 1 and {MAX_QTY}.")
            return await send_qty_prompt(ctx)

    if qty is None:
        return await handle_free_text(ctx, m)

    it = ctx.context["selected_item"]
    cart = dict(ctx.context.get("cart") or {})
    line = cart.get(it["id"]) or {**it, "qty": 0}
    line["qty"] += qty
    cart[it["id"]] = line

    await go(ctx, "FOOD_CART", cart=cart, selected_item=None)
    await send_cart(ctx)


async def send_cart(ctx: Ctx):
    cart = ctx.context.get("cart") or {}
    if not cart:
        await go(ctx, "FOOD_MENU")
        return await send_menu(ctx)
    await buttons(
        ctx,
        cart_text(cart) + "\n\nWhat next?",
        [("cart_add", "Add more items"), ("cart_checkout", "Checkout"), ("cart_clear", "Clear cart")],
    )


async def on_food_cart(ctx: Ctx, m: dict):
    bid = m["button_id"]

    if bid == "cart_add":
        await go(ctx, "FOOD_MENU")
        return await send_menu(ctx)

    if bid == "cart_clear":
        await go(ctx, "FOOD_MENU", cart={})
        await say(ctx, "Cart cleared. 🗑️")
        return await send_menu(ctx)

    if bid == "cart_checkout":
        await go(ctx, "FOOD_CONFIRM")
        return await send_summary(ctx)

    await handle_free_text(ctx, m)
# =====================================================================
# SCENARIO B: whole request in one message ("I want 2 dosas at Aluva")
# =====================================================================
async def handle_order_message(ctx: Ctx, m: dict) -> bool:
    """Returns True if the message was handled as an order request."""
    req = await ai.extract(m["text"])
    if not req:
        return False
# 1. Save extracted name FIRST, before any early return
    extracted_name = (req.get("customer_name") or "").strip()
    if extracted_name and not ctx.customer.get("name") and 2 <= len(extracted_name) <= 60:
        clean_name = extracted_name.title()
        await db.update_customer(
            ctx.customer["id"],
            name=clean_name,
            preferred_language="en",
            consent_given_at=datetime.now(timezone.utc),
        )
        ctx.customer["name"] = clean_name
        log.info("Saved extracted customer name: %s", clean_name)

    intent = req.get("intent")
    onboarded = bool(ctx.customer.get("name"))
    intent = req.get("intent")
    onboarded = bool(ctx.customer.get("name"))

    if intent == "hotel_booking":
        if not onboarded:
            return False
        await start_hotel(ctx, m["text"])          # prefill dates/guests from the message
        return True

    if intent == "auditorium_booking":
        if not onboarded:
            return False
        await start_auditorium(ctx, m["text"])     # prefill date/slot/guests/event from the message
        return True

    if intent != "food_order" or not req.get("items"):
        return False

    pending = {"items": req["items"]}
    loc = (req.get("location_text") or "").strip()

    if loc:                                   # place mentioned: confirm it first (US-05)
        await go(ctx, ctx.state, pending_request=pending)
        await locate_text(ctx, loc)
        return True

    if not onboarded:                         # new customer, no place given
        await go(ctx, "ASK_LOCATION", pending_request=pending, greeted=True)
        await ask_location(
            ctx,
            f"Welcome to {ctx.business['name']}! 👋 I've noted your order.\n\n"
            "Where should we deliver it? Share your location with the button below, "
            "or type your area.",
        )
        return True

    await apply_order_request(ctx, pending["items"])
    return True


async def locate_text(ctx: Ctx, text: str):
    result = await geo.geocode(text)
    if not result:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(
            ctx,
            f"I couldn't find *{text}*. 😕\nPlease share your location pin or type a nearby landmark.",
        )
    lat, lng, label = result
    await _propose_location(ctx, label, lat, lng, raw=text)


async def apply_order_request(ctx: Ctx, items: list[dict], intro: str = ""):
    """Matches the requested items to the live menu, updates the cart and shows the summary."""
    branch_id = ctx.context.get("branch_id") or await db.get_default_branch_id(ctx.customer["id"])
    if not branch_id:
        await go(ctx, "ASK_LOCATION", pending_request={"items": items})
        return await ask_location(ctx, "Please share your location first so I can find your branch.")

    updates = {"branch_id": str(branch_id)}
    if not ctx.context.get("branch_name"):
        branch = await db.get_branch(branch_id)
        updates["branch_name"] = branch["name"] if branch else "your branch"
    await go(ctx, ctx.state, **updates)

    menu = await db.list_all_menu_items(branch_id)
    cart = dict(ctx.context.get("cart") or {})
    notes = [intro] if intro else []

    for idx, req in enumerate(items):
        name = (req.get("name") or "").strip()
        qty = req.get("qty")
        action = req.get("action") or "add"

        # 1. REMOVE: match against items already in the cart
        if action == "remove":
            cart_rows = [{"id": k, "name": v["name"]} for k, v in cart.items()]
            status, found = ai.match_item(name, cart_rows)
            if status == "match":
                iid = found[0]["id"]
                if qty and qty < cart[iid]["qty"]:
                    cart[iid]["qty"] -= qty
                    notes.append(f"🗑️ Removed {qty} × {cart[iid]['name']} from your cart.")
                else:
                    removed = cart.pop(iid)
                    notes.append(f"🗑️ Removed {removed['name']} from your cart.")
            elif status == "ambiguous":
                names = ", ".join(r["name"] for r in found)
                notes.append(f"ℹ️ Multiple items in your cart match “{name}” ({names}). Please specify which one.")
            else:
                notes.append(f"ℹ️ I couldn't find “{name}” in your cart.")
            continue

        # 2. ADD / SET: match against the branch menu
        status, found = ai.match_item(name, menu)

        if status == "none":
            notes.append(f"❌ I couldn't find “{name}” on the menu.")
            continue

        if status == "ambiguous":
            await go(
                ctx, "FOOD_PICK",
                cart=cart,
                pending_qty=qty or 1,
                pending_action=action,
                req_queue=items[idx + 1:],
            )
            if notes:
                await say(ctx, "\n".join(notes))
            rows = [{
                "id": f"item_{i['id']}",
                "title": i["name"][:24],
                "description": f"{inr(i['price'])} • {i['prep_time_min']} min"[:72],
            } for i in found]
            return await send_list(ctx, f"Which one did you mean by “{name}”?", "Choose", rows)

        it = found[0]
        if not qty:
            notes.append(f"ℹ️ You didn't say how many {it['name']}, so I set it to 1.")
            qty = 1
        if qty > MAX_QTY:
            notes.append(f"ℹ️ The maximum is {MAX_QTY} per item, so I set {it['name']} to {MAX_QTY}.")
            qty = MAX_QTY

        iid = str(it["id"])
        line = cart.get(iid) or {
            "id": iid, "name": it["name"], "price": float(it["price"]),
            "prep": int(it["prep_time_min"]), "qty": 0,
        }
        line["qty"] = qty if action == "set" else min(line["qty"] + qty, MAX_QTY)
        cart[iid] = line

    if not cart:
        await go(ctx, "FOOD_MENU", cart={})
        await say(ctx, "\n".join(notes) or "Your cart is now empty.")
        return await send_menu(ctx)

    await go(ctx, "FOOD_CONFIRM", cart=cart, pending_qty=None, pending_action=None, req_queue=[])
    if notes:
        await say(ctx, "\n".join(notes))
    await send_summary(ctx)


async def on_food_pick(ctx: Ctx, m: dict):
    """Customer chose one option from the 'Which one did you mean?' list."""
    bid = m["button_id"] or ""
    if not bid.startswith("item_"):
        return await handle_free_text(ctx, m)

    item = await db.get_menu_item(bid.removeprefix("item_"), ctx.context["branch_id"])
    if not item:
        await say(ctx, "Sorry, that item is no longer available. 😔")
        return await send_menu(ctx)

    iid = str(item["id"])
    cart = dict(ctx.context.get("cart") or {})
    line = cart.get(iid) or {
        "id": iid, "name": item["name"], "price": float(item["price"]),
        "prep": int(item["prep_time_min"]), "qty": 0,
    }
    pending_qty = int(ctx.context.get("pending_qty") or 1)
    pending_action = ctx.context.get("pending_action") or "add"
    line["qty"] = pending_qty if pending_action == "set" else min(line["qty"] + pending_qty, MAX_QTY)
    cart[iid] = line

    queue = ctx.context.get("req_queue") or []
    await go(ctx, "FOOD_CONFIRM", cart=cart, pending_qty=None, pending_action=None, req_queue=[])
    if queue:
        return await apply_order_request(ctx, queue)
    await send_summary(ctx)

# =====================================================================
# CHECKOUT: validate -> summary -> confirm -> QR
# =====================================================================
async def validate_cart(ctx: Ctx) -> tuple[dict, list[str]]:
    """Re-checks every cart line against the live menu (US-17):
    removes unavailable items and refreshes prices."""
    cart = ctx.context.get("cart") or {}
    rows = await db.get_menu_items_by_ids(ctx.context["branch_id"], list(cart.keys()))
    by_id = {str(r["id"]): r for r in rows}

    fresh, notes = {}, []
    for iid, line in cart.items():
        row = by_id.get(iid)
        if not row:
            notes.append(f"❌ {line['name']} is no longer available and was removed.")
            continue
        price = float(row["price"])
        if price != line["price"]:
            notes.append(f"ℹ️ The price of {line['name']} is now {inr(price)}.")
        fresh[iid] = {**line, "name": row["name"], "price": price, "prep": int(row["prep_time_min"])}
    return fresh, notes


async def send_summary(ctx: Ctx):
    cart, notes = await validate_cart(ctx)
    if notes:
        await say(ctx, "\n".join(notes))
    if not cart:
        await go(ctx, "FOOD_MENU", cart={})
        return await send_menu(ctx)

    addr = await db.get_default_address(ctx.customer["id"])
    if not addr:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "Please share your delivery location first.")

    await go(ctx, "FOOD_CONFIRM", cart=cart)
    p = price_cart(cart)

    lines = ["🧾 *Order summary*", ""]
    for i in cart.values():
        lines.append(f"{i['qty']} × {i['name']}: {inr(i['price'] * i['qty'])}")
    lines += [
        "",
        f"Subtotal: {inr(p['subtotal'])}",
        f"Delivery fee: {inr(p['fee'])}",
        f"Tax ({settings.TAX_PERCENT:g}%): {inr(p['tax'])}",
        f"*Total: {inr(p['total'])}*",
        "",
        f"⏱ Preparation time: {p['prep']} min",
        f"📍 Delivering to: {addr['raw_text']}",
    ]
    await buttons(
        ctx, "\n".join(lines),
        [("ord_confirm", "Confirm & Pay"), ("ord_edit", "Edit cart"), ("ord_cancel", "Cancel")],
    )


async def on_food_confirm(ctx: Ctx, m: dict):
    bid = m["button_id"]

    if bid == "ord_confirm":
        return await place_order(ctx)

    if bid == "ord_edit":
        await go(ctx, "FOOD_CART")
        return await send_cart(ctx)

    if bid == "ord_cancel":
        await go(ctx, "READY", cart={})
        return await send_services(ctx, "Order cancelled. What would you like to do?")

    await handle_free_text(ctx, m)


async def place_order(ctx: Ctx):
    cart, notes = await validate_cart(ctx)
    if notes or not cart:
        # prices/availability changed since the summary was shown: show it again
        await say(ctx, "\n".join(notes) if notes else "Your cart is empty.")
        await go(ctx, "FOOD_CONFIRM", cart=cart)
        return await send_summary(ctx)

    addr = await db.get_default_address(ctx.customer["id"])
    if not addr:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "Please share your delivery location first.")

    order = await db.create_order(
        business_id=ctx.business["id"],
        branch_id=ctx.context["branch_id"],
        customer_id=ctx.customer["id"],
        address=addr,
        items=cart,
        totals=price_cart(cart),
    )
    await go(ctx, "AWAIT_PAYMENT", order_id=str(order["id"]), cart={})
    await send_payment_qr(ctx, order)


# =====================================================================
# PAYMENT
# =====================================================================
async def send_payment_qr(ctx: Ctx, order):
    png, caption = payments.build_payment_qr(order)
    try:
        media_id = await wa.upload_media(ctx.pnid, png)
        resp = await wa.send_image(ctx.pnid, ctx.to, media_id, caption)
        log.info("QR sent for order %s: %s", order["order_no"], resp)
        await _log_out(ctx, resp, "image", caption)
    except Exception:
        log.exception("Could not send QR image for order %s", order["order_no"])
        await say(ctx, caption + "\n\n(The QR image couldn't be loaded. You can pay manually "
                                 "using the UPI ID above.)")
    await send_pay_buttons(ctx)


async def send_pay_buttons(ctx: Ctx):
    await buttons(
        ctx,
        "After paying, tap *Check payment*. We'll also message you as soon as it's confirmed. ✅\n\n"
        "_If you've already paid, please don't cancel._",
        PAY_BUTTONS,
    )


def is_expired(order) -> bool:
    age = datetime.now(timezone.utc) - order["created_at"]
    return age.total_seconds() > settings.PAYMENT_WINDOW_MIN * 60


async def on_await_payment(ctx: Ctx, m: dict):
    order = await db.get_order(ctx.context.get("order_id"))
    if not order:
        await go(ctx, "READY", order_id=None, cart={})
        return await send_services(ctx, "What would you like to do?")

    # Already handled elsewhere (paid via admin, cancelled, expired)
    if order["status"] != "PENDING_PAYMENT":
        await go(ctx, "READY", order_id=None, cart={})
        delivery = await db.get_delivery(order["id"])
        return await say(ctx, orders.track_text(order, delivery))

    if is_expired(order):
        if await db.cancel_pending_order(order["id"], "EXPIRED"):
            await go(ctx, "READY", order_id=None, cart={})
            return await send_services(
                ctx,
                f"⌛ Order #{order['order_no']} expired because payment wasn't received "
                f"within {settings.PAYMENT_WINDOW_MIN} minutes.\n"
                "If you already paid, please contact us. Otherwise you can start a new order:",
            )

    bid = m["button_id"]

    if bid == "pay_check":
        await say(
            ctx,
            "⏳ We haven't received your payment yet. Confirmation can take a minute.\n"
            "If you've already paid, we'll message you as soon as it's confirmed.",
        )
        return await send_pay_buttons(ctx)

    if bid == "pay_resend":
        return await send_payment_qr(ctx, order)

    if bid == "pay_cancel":
        if await db.cancel_pending_order(order["id"], "CANCELLED"):
            await go(ctx, "READY", order_id=None, cart={})
            return await send_services(ctx, f"Order #{order['order_no']} cancelled. What would you like to do?")
        return await say(ctx, "Your payment just came through, so the order can't be cancelled here. ✅")

    await handle_free_text(ctx, m)


# =====================================================================
# TRACKING
# =====================================================================
async def send_tracking(ctx: Ctx, order_id: str | None = None):
    order = await db.get_order(order_id) if order_id else await db.get_latest_order(ctx.customer["id"])
    # ownership check: customers can only see their own orders
    if not order or str(order["customer_id"]) != str(ctx.customer["id"]):
        return await say(ctx, "You don't have any orders to track yet. 🍽️")
    delivery = await db.get_delivery(order["id"])
    await say(ctx, orders.track_text(order, delivery))
# =====================================================================
# HOTEL BOOKING: dates -> guests -> rooms -> room detail -> checkout
# =====================================================================
def _stay(ctx: Ctx) -> dict:
    return dict(ctx.context.get("stay") or {})


def _dates(stay: dict) -> tuple[date, date]:
    return date.fromisoformat(stay["check_in"]), date.fromisoformat(stay["check_out"])


async def start_hotel(ctx: Ctx, text: str | None = None):
    branch_id = ctx.context.get("branch_id") or await db.get_default_branch_id(ctx.customer["id"])
    if not branch_id:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "Please share your location first so I can find your branch.")

    branch = await db.get_branch(branch_id)
    if not await db.branch_has_rooms(branch_id):
        await go(ctx, "READY")
        return await send_services(
            ctx, f"Sorry, *{branch['name']}* has no rooms to book. 😔\nPlease choose another option:"
        )

    await go(ctx, "HOTEL_DATES", branch_id=str(branch_id), branch_name=branch["name"], stay={})
    if text:                                   # "I need a room from 12 Dec to 15 Dec"
        return await read_dates(ctx, text)
    await ask_dates(ctx)


async def ask_dates(ctx: Ctx, prefix: str = ""):
    stay = _stay(ctx)
    if stay.get("check_in"):
        return await say(
            ctx,
            f"{prefix}Check-in: *{fmt(date.fromisoformat(stay['check_in']))}* ✅\n"
            "How many nights, or what's your check-out date?",
        )

    if settings.HOTEL_FLOW_ID:
        return await send_hotel_flow(
            ctx,
            f"{prefix}🏨 Let's find you a room at *{ctx.context.get('branch_name')}*.\n\n"
            "Tap below to pick your check-in/check-out dates, guests, and beds "
            "(or just type your dates here).",
        )

    await say(
        ctx,
        f"{prefix}📅 Let's find you a room at *{ctx.context.get('branch_name')}*.\n\n"
        "What are your check-in and check-out dates?\n"
        "For example: _12 Dec to 15 Dec_ or _tomorrow for 2 nights_.",
    )


async def on_hotel_dates(ctx: Ctx, m: dict):
    if m.get("flow_data"):
        return await handle_hotel_flow(ctx, m["flow_data"])
    if m["kind"] == "text":
        return await read_dates(ctx, m["text"])
    await handle_free_text(ctx, m)


async def handle_hotel_flow(ctx: Ctx, data: dict):
    dates = data.get("stay_dates") or {}
    ci_str = dates.get("start-date") or dates.get("start_date")
    co_str = dates.get("end-date") or dates.get("end_date")

    try:
        ci = date.fromisoformat(ci_str)
        co = date.fromisoformat(co_str)
        guests = int(data.get("guests") or 0)
        beds = int(data.get("beds") or 0)
    except (TypeError, ValueError):
        return await ask_dates(ctx, "⚠️ I couldn't read those details. Please try again.\n\n")

    today = today_ist()
    if ci < today:
        return await ask_dates(ctx, "⚠️ Check-in can't be in the past.\n\n")
    if co <= ci:
        return await ask_dates(ctx, "⚠️ Check-out must be after check-in.\n\n")
    if (co - ci).days > MAX_NIGHTS:
        return await ask_dates(ctx, f"⚠️ We can book up to {MAX_NIGHTS} nights at a time.\n\n")
    if not 1 <= guests <= MAX_GUESTS or not 1 <= beds <= MAX_BEDS:
        return await ask_dates(ctx, "⚠️ Please pick a valid number of guests and beds.\n\n")

    stay = {
        "check_in": ci.isoformat(),
        "check_out": co.isoformat(),
        "guests": guests,
        "beds": beds,
    }
    await go(ctx, "HOTEL_ROOMS", stay=stay)
    await show_rooms(ctx)


async def read_dates(ctx: Ctx, text: str):
    stay = _stay(ctx)
    known = date.fromisoformat(stay["check_in"]) if stay.get("check_in") else None
    today = today_ist()

    p = await hotel_ai.parse_stay(text, today, known)
    if not p:
        return await say(ctx, "Sorry, I couldn't read those dates. 🙏\nPlease try again, e.g. _12 Dec to 15 Dec_.")

    ci = p["check_in"] or known
    co = p["check_out"]
    if ci and not co and p["nights"]:
        co = ci + timedelta(days=p["nights"])
    if p.get("guests") and 1 <= p["guests"] <= MAX_GUESTS:
        stay["guests"] = p["guests"]
    if p.get("beds") and 1 <= p["beds"] <= MAX_BEDS:
        stay["beds"] = p["beds"]

    if not ci:
        await go(ctx, ctx.state, stay=stay)
        return await ask_dates(ctx, "I couldn't find your check-in date. ")

    problem = None
    if ci < today:
        problem = "Check-in can't be in the past."
    elif co and co <= ci:
        problem = "Check-out must be after check-in."
    elif co and (co - ci).days > MAX_NIGHTS:
        problem = f"We can book up to {MAX_NIGHTS} nights at a time."
    if problem:
        stay.pop("check_in", None)
        stay.pop("check_out", None)
        await go(ctx, ctx.state, stay=stay)
        return await ask_dates(ctx, f"⚠️ {problem}\n\n")

    stay["check_in"] = ci.isoformat()
    if not co:                                  # only check-in so far
        await go(ctx, "HOTEL_DATES", stay=stay)
        return await ask_dates(ctx)

    stay["check_out"] = co.isoformat()
    await go(ctx, "HOTEL_DATES", stay=stay)
    await next_hotel_step(ctx)

async def ask_guests(ctx: Ctx):
    await buttons(
        ctx, "👥 How many guests will be staying?\nTap a button or type a number.",
        [("g_1", "1"), ("g_2", "2"), ("g_3", "3")],
    )


async def on_hotel_guests(ctx: Ctx, m: dict):
    n, bid = None, m["button_id"] or ""
    if bid.startswith("g_"):
        n = int(bid.removeprefix("g_"))
    elif m["kind"] == "text" and re.fullmatch(r"\d{1,2}", m["text"]):
        n = int(m["text"])
    if n is None:
        if m["kind"] == "text" and await apply_stay_update(ctx, m["text"]):
            return
        return await handle_free_text(ctx, m)
    if not 1 <= n <= MAX_GUESTS:
        await say(ctx, f"Please enter a number of guests between 1 and {MAX_GUESTS}.")
        return await ask_guests(ctx)

    stay = _stay(ctx)
    stay["guests"] = n
    await go(ctx, "HOTEL_ROOMS", stay=stay)
    await next_hotel_step(ctx)


async def available_rooms(ctx: Ctx, ignore_beds: bool = False):
    stay = _stay(ctx)
    ci, co = _dates(stay)
    rooms = await db.list_available_rooms(
        ctx.context["branch_id"], ci, co, stay["guests"], settings.PAYMENT_WINDOW_MIN,
        None if ignore_beds else stay.get("beds"),
    )
    return [r for r in rooms if r["rooms_left"] > 0]


async def restart_dates(ctx: Ctx):
    stay = _stay(ctx)
    keep = {k: stay[k] for k in ("guests", "beds") if stay.get(k)}
    await go(ctx, "HOTEL_DATES", stay=keep)
    await ask_dates(ctx)


async def show_rooms(ctx: Ctx):
    stay = _stay(ctx)
    ci, co = _dates(stay)
    guests, beds = stay["guests"], stay.get("beds")
    rooms = await available_rooms(ctx)
    await go(ctx, "HOTEL_ROOMS")

    if not rooms:
        return await buttons(
            ctx,
            f"😔 No rooms ({beds_label(beds)}) are available for {guests} guest(s) "
            f"from {fmt(ci)} to {fmt(co)}.",
            [("htl_other", "Change beds"), ("htl_dates", "Change dates"), ("htl_back", "Main menu")],
        )

    shown = rooms[:MAX_ROOM_CARDS]
    branch = await db.get_branch(ctx.context["branch_id"])
    await say(
        ctx,
        f"🏨 *Available rooms* at *{ctx.context.get('branch_name')}*\n"
        f"📅 {fmt(ci)} → {fmt(co)} ({nights_word((co - ci).days)})\n"
        f"👥 {guests} guest{'s' if guests != 1 else ''} • 🛏️ {beds_label(beds)}\n\n"
        "Prices include tax. 👇",
    )
    for r in shown:
        await post_room_card(ctx, r, room_caption(r, branch, ci, co, guests, price_stay(r, ci, co)))

    await buttons(
        ctx, "Would you like to change the number of beds?",
        [("htl_other", "Change beds"), ("htl_dates", "Change dates")],
    )


async def post_room_card(ctx: Ctx, room, caption: str):
    """Photo + details + one 'Select this room' button, as a single message."""
    photos = list(room["photo_urls"] or [])
    url = photos[0] if photos else None
    btn = f"room_{room['id']}"
    try:
        resp = await wa.send_room_card(ctx.pnid, ctx.to, caption, btn, "Select this room", url)
    except Exception:
        if not url:
            raise
        log.exception("Room photo failed: %s", url)       # bad link: send the card without the photo
        resp = await wa.send_room_card(ctx.pnid, ctx.to, caption, btn, "Select this room", None)
    await _log_out(ctx, resp, "button", caption)


async def on_hotel_rooms(ctx: Ctx, m: dict):
    bid = m["button_id"] or ""

    if bid == "htl_dates":
        return await restart_dates(ctx)

    if bid == "htl_other":                         # see other room types: ask for the beds again
        stay = _stay(ctx)
        stay.pop("beds", None)
        await go(ctx, "HOTEL_BEDS", stay=stay)
        return await ask_beds(ctx, "Sure! 😊 ")

    if bid == "htl_back":
        await go(ctx, "READY", stay={})
        return await send_services(ctx, "What would you like to do?")

    if bid.startswith("room_"):                    # the "Select this room" button on a card
        rid = bid.removeprefix("room_")
        room = next((r for r in await available_rooms(ctx, ignore_beds=True)
                     if str(r["id"]) == rid), None)
        if not room:
            await say(ctx, "Sorry, that room just became unavailable. 😔")
            return await show_rooms(ctx)
        stay = _stay(ctx)
        stay["room_id"] = rid
        await go(ctx, "HOTEL_CHECKOUT", stay=stay)
        return await send_checkout(ctx)

    if m["kind"] == "text" and await apply_stay_update(ctx, m["text"]):
        return
    await handle_free_text(ctx, m)


async def next_hotel_step(ctx: Ctx):
    """dates -> guests -> beds -> rooms, skipping whatever is already known."""
    stay = _stay(ctx)
    if not stay.get("guests"):
        await go(ctx, "HOTEL_GUESTS")
        return await ask_guests(ctx)
    if not stay.get("beds"):
        await go(ctx, "HOTEL_BEDS")
        return await ask_beds(ctx)
    await show_rooms(ctx)


async def ask_beds(ctx: Ctx, prefix: str = ""):
    await buttons(
        ctx, f"{prefix}🛏️ How many beds would you like in the room?\nTap a button or type a number.",
        [("b_1", "1 bed"), ("b_2", "2 beds"), ("b_3", "3 or more")],
    )


async def on_hotel_beds(ctx: Ctx, m: dict):
    n, bid = None, m["button_id"] or ""
    if bid.startswith("b_"):
        n = int(bid.removeprefix("b_"))
    elif m["kind"] == "text" and re.fullmatch(r"\d{1,2}", m["text"]):
        n = int(m["text"])
    if n is None:
        if m["kind"] == "text" and await apply_stay_update(ctx, m["text"]):
            return
        return await handle_free_text(ctx, m)
    if not 1 <= n <= MAX_BEDS:
        await say(ctx, f"Please enter a number of beds between 1 and {MAX_BEDS}.")
        return await ask_beds(ctx)

    stay = _stay(ctx)
    stay["beds"] = n
    await go(ctx, "HOTEL_ROOMS", stay=stay)
    await show_rooms(ctx)

async def send_checkout(ctx: Ctx):
    stay = _stay(ctx)
    ci, co = _dates(stay)
    room = next((r for r in await available_rooms(ctx)
                 if str(r["id"]) == stay.get("room_id")), None)
    if not room:                                # taken by someone else in the meantime
        await say(ctx, "Sorry, that room is no longer available for your dates. 😔")
        await go(ctx, "HOTEL_ROOMS")
        return await show_rooms(ctx)

    branch = await db.get_branch(ctx.context["branch_id"])
    p = price_stay(room, ci, co)
    await say(ctx, checkout_text(ctx.customer["name"], room, branch, ci, co, stay["guests"], p))
    await buttons(
        ctx, f"Total payable: *{inr(p['total'])}*\nWhat would you like to do?",
        [("htl_pay", "Confirm & Pay"), ("htl_change", "Change room"), ("htl_cancel", "Cancel booking")],
    )


async def on_hotel_checkout(ctx: Ctx, m: dict):
    bid = m["button_id"]

    if bid == "htl_pay":
        return await place_room_booking(ctx)

    if bid == "htl_change":
        await go(ctx, "HOTEL_ROOMS")
        return await show_rooms(ctx)

    if bid == "htl_cancel":
        await go(ctx, "READY", stay={})
        return await send_services(ctx, "Booking cancelled. What would you like to do?")

    if m["kind"] == "text" and await apply_stay_update(ctx, m["text"]):
        return
    await handle_free_text(ctx, m)
async def apply_stay_update(ctx: Ctx, text: str) -> bool:
    """Handles free-text edits like 'actually i want 2 beds' or 'make it 3 guests'."""
    stay = _stay(ctx)
    known = date.fromisoformat(stay["check_in"]) if stay.get("check_in") else None
    today = today_ist()

    p = await hotel_ai.parse_stay(text, today, known)
    if not p or not any(p.values()):
        return False

    # Update dates if any date/night field was mentioned
    if p["check_in"] or p["check_out"] or p["nights"]:
        ci = p["check_in"] or known
        co = p["check_out"]
        if ci and not co and p["nights"]:
            co = ci + timedelta(days=p["nights"])
        if ci and ci < today:
            await say(ctx, "⚠️ Check-in can't be in the past.")
            return True
        if ci and co and co <= ci:
            await say(ctx, "⚠️ Check-out must be after check-in.")
            return True
        if ci and co and (co - ci).days > MAX_NIGHTS:
            await say(ctx, f"⚠️ We can book up to {MAX_NIGHTS} nights at a time.")
            return True
        if ci:
            stay["check_in"] = ci.isoformat()
        if co:
            stay["check_out"] = co.isoformat()

    if p["guests"]:
        if not 1 <= p["guests"] <= MAX_GUESTS:
            await say(ctx, f"Please enter a number of guests between 1 and {MAX_GUESTS}.")
            return True
        stay["guests"] = p["guests"]

    if p["beds"]:
        if not 1 <= p["beds"] <= MAX_BEDS:
            await say(ctx, f"Please enter a number of beds between 1 and {MAX_BEDS}.")
            return True
        stay["beds"] = p["beds"]

    stay.pop("room_id", None)  # clear previously picked room if criteria changed
    await go(ctx, ctx.state, stay=stay)

    if not stay.get("check_in") or not stay.get("check_out"):
        await go(ctx, "HOTEL_DATES", stay=stay)
        await ask_dates(ctx)
    else:
        await next_hotel_step(ctx)
    return True
# =====================================================================
# HOTEL PAYMENT (UPI QR) + MY BOOKINGS
# =====================================================================
async def place_room_booking(ctx: Ctx):
    """Checkout -> hold the room -> send the UPI QR."""
    stay = _stay(ctx)

    # Customer tapped Confirm twice: reuse the booking they already hold
    if stay.get("booking_id"):
        b = await db.get_room_booking(stay["booking_id"])
        if b and b["status"] == "PENDING_PAYMENT" and not is_expired(b):
            await go(ctx, "HOTEL_PAY")
            return await send_booking_qr(ctx, b)

    ci, co = _dates(stay)
    room = next((r for r in await available_rooms(ctx, ignore_beds=True)
                 if str(r["id"]) == stay.get("room_id")), None)
    booking = None
    if room:
        booking = await db.create_room_booking(
            business_id=ctx.business["id"], branch_id=ctx.context["branch_id"],
            customer_id=ctx.customer["id"], room_type_id=room["id"],
            check_in=ci, check_out=co, guests=stay["guests"],
            totals=price_stay(room, ci, co), hold_minutes=settings.PAYMENT_WINDOW_MIN,
        )
    if not booking:                              # taken by someone else a moment ago
        await say(ctx, "Sorry, that room was just booked by someone else. 😔")
        await go(ctx, "HOTEL_ROOMS")
        return await show_rooms(ctx)

    stay["booking_id"] = str(booking["id"])
    await go(ctx, "HOTEL_PAY", stay=stay)
    await send_booking_qr(ctx, booking)


async def send_booking_qr(ctx: Ctx, booking):
    room = await db.get_room_type(booking["room_type_id"])
    title = f"{room['name']} • {fmt(booking['check_in'])} → {fmt(booking['check_out'])}"
    png, caption = payments.build_booking_qr(booking, title)
    try:
        media_id = await wa.upload_media(ctx.pnid, png)
        resp = await wa.send_image(ctx.pnid, ctx.to, media_id, caption)
        await _log_out(ctx, resp, "image", caption)
    except Exception:
        log.exception("Could not send QR image for booking %s", booking["booking_no"])
        await say(ctx, caption + "\n\n(The QR image couldn't be loaded. You can pay manually "
                                 "using the UPI ID above.)")
    await buttons(
        ctx,
        "After paying, tap *Check payment*. We'll also message you here as soon as it's confirmed. ✅\n\n"
        "_If you've already paid, please don't cancel._",
        ROOM_PAY_BUTTONS,
    )


async def on_hotel_pay(ctx: Ctx, m: dict):
    stay = _stay(ctx)
    b = await db.get_room_booking(stay["booking_id"]) if stay.get("booking_id") else None
    if not b:
        await go(ctx, "READY", stay={})
        return await send_services(ctx, "What would you like to do?")

    if b["status"] != "PENDING_PAYMENT":         # paid, cancelled or expired elsewhere
        await go(ctx, "READY", stay={})
        return await show_booking(ctx, b)

    if is_expired(b):
        if await db.cancel_pending_room_booking(b["id"], "EXPIRED"):
            await go(ctx, "READY", stay={})
            return await send_services(
                ctx,
                f"⌛ Booking #{b['booking_no']} expired because payment wasn't received within "
                f"{settings.PAYMENT_WINDOW_MIN} minutes.\n"
                "If you already paid, please contact us. Otherwise you can book again:",
            )

    bid = m["button_id"]

    if bid == "rpay_check":
        await say(ctx, "⏳ We haven't received your payment yet. Confirmation can take a minute.\n"
                       "If you've already paid, we'll message you as soon as it's confirmed.")
        return await buttons(ctx, "What would you like to do?", ROOM_PAY_BUTTONS)

    if bid == "rpay_resend":
        return await send_booking_qr(ctx, b)

    if bid == "rpay_cancel":
        if await db.cancel_pending_room_booking(b["id"], "CANCELLED"):
            await go(ctx, "READY", stay={})
            return await send_services(ctx, f"Booking #{b['booking_no']} cancelled. What would you like to do?")
        return await say(ctx, "Your payment just came through, so the booking can't be cancelled here. ✅")

    await handle_free_text(ctx, m)


async def show_booking(ctx: Ctx, b):
    if b["status"] == "CONFIRMED":
        return await say(ctx, await bookings.voucher_text(b))
    if b["status"] == "PENDING_PAYMENT" and not is_expired(b):
        return await say(ctx, f"⏳ Booking #{b['booking_no']} is waiting for payment ({inr(b['total'])}).\n"
                              "Please complete the payment, or book again from Hotel Booking.")
    labels = {"CANCELLED": "was cancelled", "EXPIRED": "expired", "PENDING_PAYMENT": "expired"}
    await say(ctx, f"Booking #{b['booking_no']} {labels.get(b['status'], 'is not active')}.")


def _ist(dt):
    return dt + timedelta(hours=5, minutes=30)


async def send_my_bookings(ctx: Ctx, booking_id: str | None = None):
    """Shows what the customer ordered or booked: food orders, rooms and halls."""
    if booking_id:                                  # a row was tapped: "od_…", "bk_…" or "ab_…"
        prefix, raw = booking_id[:3], booking_id[3:]
        getter = {"od_": db.get_order, "bk_": db.get_room_booking, "ab_": db.get_hall_booking}[prefix]
        b = await getter(raw)
        # ownership check: customers can only see their own records
        if not b or str(b["customer_id"]) != str(ctx.customer["id"]):
            return await say(ctx, "I couldn't find that.")
        return await show_record(ctx, prefix, b)

    hold = settings.PAYMENT_WINDOW_MIN
    rows = (list(await db.list_customer_orders(ctx.customer["id"], hold))
            + list(await db.list_customer_room_bookings(ctx.customer["id"], hold))
            + list(await db.list_customer_hall_bookings(ctx.customer["id"], hold)))
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    rows = rows[:10]                                # WhatsApp lists allow 10 rows

    if not rows:
        return await say(ctx, "You haven't ordered or booked anything yet. 🧾")

    prefixes = {"order": "od_", "room": "bk_", "hall": "ab_"}
    if len(rows) == 1:
        return await show_record(ctx, prefixes[rows[0]["kind"]], rows[0])

    ui = []
    for r in rows:
        placed = f"{_ist(r['created_at']):%d %b}"
        if r["kind"] == "order":
            title = f"🍽️ Order #{r['order_no']}"
            desc = f"{placed} • {inr(r['total'])} • {orders.STATUS_LABEL[r['status']]}"
        elif r["kind"] == "room":
            title = f"🛏️ #{r['booking_no']} {r['room_name']}"
            desc = f"{r['check_in']:%d %b} → {r['check_out']:%d %b} • " + (
                "Confirmed" if r["status"] == "CONFIRMED" else "Awaiting payment")
        else:
            title = f"🏛️ #{r['booking_no']} {r['hall_name']}"
            desc = f"{r['event_date']:%d %b} • {SLOTS[r['slot']][0]} • " + (
                "Confirmed" if r["status"] == "CONFIRMED" else "Awaiting payment")
        ui.append({"id": f"{prefixes[r['kind']]}{r['id']}", "title": title[:24], "description": desc[:72]})

    await send_list(ctx, "🧾 *Your orders & bookings*\nTap one to see the details.", "View list", ui)


async def show_record(ctx: Ctx, prefix: str, b):
    if prefix == "od_":
        return await show_order(ctx, b)
    if prefix == "bk_":
        return await show_booking(ctx, b)
    return await show_hall_booking(ctx, b)


async def show_order(ctx: Ctx, o):
    """Full details of a food order: items, charges, status, delivery address, tracking link."""
    items = await db.get_order_items(o["id"])
    lines = [f"🍽️ *Order #{o['order_no']}*", orders.STATUS_LABEL[o["status"]], ""]
    lines += [f"{i['qty']} × {i['name']}: {inr(i['unit_price'] * i['qty'])}" for i in items]
    lines += [
        "",
        f"Subtotal: {inr(o['subtotal'])}",
        f"Delivery fee: {inr(o['delivery_fee'])}",
        f"Tax: {inr(o['tax'])}",
        f"*Total: {inr(o['total'])}*",
        "",
        f"📍 Delivering to: {o['delivery_address']}",
        f"🕐 Ordered: {_ist(o['created_at']):%d %b %Y, %I:%M %p}",
    ]
    delivery = await db.get_delivery(o["id"])
    if delivery and o["status"] in ("PAID", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"):
        if o["status"] == "OUT_FOR_DELIVERY" and delivery["rider_name"]:
            lines.append(f"🛵 Delivery partner: {delivery['rider_name']}")
        lines.append(f"🔗 Live tracking: {orders.track_url(delivery['tracking_token'])}")
    elif o["status"] == "PENDING_PAYMENT":
        lines.append("⏳ Waiting for payment. Tracking starts once it's confirmed.")
    await say(ctx, "\n".join(lines))
# =====================================================================
# AUDITORIUM BOOKING: date -> slot -> headcount -> event -> halls -> checkout
# =====================================================================
def _aud(ctx: Ctx) -> dict:
    return dict(ctx.context.get("aud") or {})


async def start_auditorium(ctx: Ctx, text: str | None = None):
    branch_id = ctx.context.get("branch_id") or await db.get_default_branch_id(ctx.customer["id"])
    if not branch_id:
        await go(ctx, "ASK_LOCATION")
        return await ask_location(ctx, "Please share your location first so I can find your branch.")

    branch = await db.get_branch(branch_id)
    if not await db.branch_has_halls(branch_id):
        await go(ctx, "READY")
        return await send_services(
            ctx, f"Sorry, *{branch['name']}* has no halls to book. 😔\nPlease choose another option:"
        )

    await go(ctx, "AUD_DATE", branch_id=str(branch_id), branch_name=branch["name"], aud={})
    if text:                                        # "book the hall for a wedding on 20 Jan"
        return await read_aud_text(ctx, text)
    await ask_aud_date(ctx)


async def next_aud_step(ctx: Ctx):
    """date -> slot -> headcount -> event type (+ name for Other) -> halls, skipping what's known."""
    a = _aud(ctx)
    if not a.get("event_date"):
        await go(ctx, "AUD_DATE")
        return await ask_aud_date(ctx)
    if not a.get("slot"):
        await go(ctx, "AUD_SLOT")
        return await ask_slot(ctx)
    if not a.get("guests"):
        await go(ctx, "AUD_GUESTS")
        return await ask_headcount(ctx)
    if not a.get("event_type") or (a["event_type"] == "OTHER" and not a.get("event_name")):
        await go(ctx, "AUD_EVENT")
        return await ask_event(ctx)
    await show_halls(ctx)


# ---------- AUD_DATE ----------
async def ask_aud_date(ctx: Ctx, prefix: str = ""):
    await say(ctx, f"{prefix}🏛️ Let's book an auditorium at *{ctx.context.get('branch_name')}*.\n\n"
                   "📅 What's the event date?\nFor example: _20 Jan_ or _next Saturday_.")


async def on_aud_date(ctx: Ctx, m: dict):
    if m["kind"] == "text":
        return await read_aud_text(ctx, m["text"])
    await handle_free_text(ctx, m)


async def read_aud_text(ctx: Ctx, text: str):
    a = _aud(ctx)
    today = today_ist()
    p = await aud_ai.parse_event(text, today)
    if not p:
        return await say(ctx, "Sorry, I couldn't read that. 🙏\nPlease type the event date, e.g. _20 Jan_.")

    if p["event_date"]:
        a["event_date"] = p["event_date"].isoformat()
    for k in ("slot", "guests", "event_type", "event_name"):
        if p[k]:
            a[k] = p[k]

    if a.get("event_date") and date.fromisoformat(a["event_date"]) < today:
        a.pop("event_date")
        await go(ctx, "AUD_DATE", aud=a)
        return await ask_aud_date(ctx, "⚠️ The event date can't be in the past.\n\n")
    if not a.get("event_date"):
        await go(ctx, "AUD_DATE", aud=a)
        return await ask_aud_date(ctx, "I couldn't find a date in that. ")

    await go(ctx, "AUD_DATE", aud=a)
    await next_aud_step(ctx)


# ---------- AUD_SLOT ----------
async def ask_slot(ctx: Ctx):
    times = "\n".join(f"• {name}: {hours}" for name, hours in SLOTS.values())
    await buttons(
        ctx, f"🕑 Which time slot would you like?\n\n{times}",
        [("s_morning", "Morning"), ("s_evening", "Evening"), ("s_full", "Full Day")],
    )


async def on_aud_slot(ctx: Ctx, m: dict):
    slot = {"s_morning": "MORNING", "s_evening": "EVENING", "s_full": "FULL_DAY"}.get(m["button_id"])
    if not slot and m["kind"] == "text":
        t = m["text"].lower()
        slot = ("MORNING" if "morning" in t else "EVENING" if "evening" in t
                else "FULL_DAY" if ("full" in t or "whole" in t or "all day" in t) else None)
    if not slot:
        if m["kind"] == "text" and await apply_aud_update(ctx, m["text"]):
            return
        return await handle_free_text(ctx, m)


    a = _aud(ctx)
    a["slot"] = slot
    await go(ctx, "AUD_SLOT", aud=a)
    await next_aud_step(ctx)


# ---------- AUD_GUESTS ----------
async def ask_headcount(ctx: Ctx):
    await say(ctx, "👥 How many guests do you expect?\nType the headcount, e.g. _150_.")


async def on_aud_guests(ctx: Ctx, m: dict):
    mt = (re.fullmatch(r"(?:about |around |approx\.? )?(\d{1,4})(?: people| guests| persons| pax)?",
                       m["text"].lower().strip()) if m["kind"] == "text" else None)
    if not mt:
        if m["kind"] == "text" and await apply_aud_update(ctx, m["text"]):
            return
        return await handle_free_text(ctx, m)

    n = int(mt.group(1))
    if not 1 <= n <= MAX_HEADCOUNT:
        await say(ctx, f"Please enter a headcount between 1 and {MAX_HEADCOUNT}.")
        return await ask_headcount(ctx)

    a = _aud(ctx)
    a["guests"] = n
    await go(ctx, "AUD_GUESTS", aud=a)
    await next_aud_step(ctx)


# ---------- AUD_EVENT ----------
async def ask_event(ctx: Ctx):
    if _aud(ctx).get("event_type") == "OTHER":      # "Other" chosen: ask for the name
        return await say(ctx, "✍️ What's the name of your event? (for example _Birthday party_)")
    await buttons(
        ctx, "🎉 What type of event is it?",
        [("e_wedding", "Wedding/Function"), ("e_conf", "Conference/Seminar"), ("e_other", "Other")],
    )


async def on_aud_event(ctx: Ctx, m: dict):
    a = _aud(ctx)
    kinds = {"e_wedding": "WEDDING", "e_conf": "CONFERENCE", "e_other": "OTHER"}

    if m["button_id"] in kinds:
        a["event_type"] = kinds[m["button_id"]]
        a.pop("event_name", None)
    elif a.get("event_type") == "OTHER" and not a.get("event_name") and m["kind"] == "text":
        name = m["text"].strip()
        if not 2 <= len(name) <= 60:
            return await say(ctx, "Please type the event name (2 to 60 characters).")
        a["event_name"] = name
    else:
        if m["kind"] == "text" and await apply_aud_update(ctx, m["text"]):
            return
        return await handle_free_text(ctx, m)


    await go(ctx, "AUD_EVENT", aud=a)
    await next_aud_step(ctx)


# ---------- AUD_HALLS ----------
async def available_halls(ctx: Ctx):
    a = _aud(ctx)
    return await db.list_available_halls(
        ctx.context["branch_id"], date.fromisoformat(a["event_date"]), a["slot"],
        a["guests"], settings.PAYMENT_WINDOW_MIN,
    )


async def show_halls(ctx: Ctx):
    a = _aud(ctx)
    d = date.fromisoformat(a["event_date"])
    halls = await available_halls(ctx)
    await go(ctx, "AUD_HALLS")

    if not halls:
        return await buttons(
            ctx,
            f"😔 No hall is available for {a['guests']} guests on {fmt(d)} "
            f"({SLOTS[a['slot']][0]}).\nWould you like to change something?",
            AUD_CONTROLS,
        )

    branch = await db.get_branch(ctx.context["branch_id"])
    await say(
        ctx,
        f"🏛️ *Available halls* at *{ctx.context.get('branch_name')}*\n"
        f"📅 {fmt(d)} • 🕑 {SLOTS[a['slot']][0]}\n"
        f"👥 {a['guests']} guests • 🎉 {event_label(a)}\n\n"
        "Prices include tax. 👇",
    )
    for h in halls[:MAX_HALL_CARDS]:
        await post_hall_card(ctx, h, hall_caption(h, d, a["slot"], price_hall(h, a["slot"])))

    await buttons(ctx, "Would you like to change the date, time slot or headcount?", AUD_CONTROLS)


async def post_hall_card(ctx: Ctx, hall, caption: str):
    """Photo + details + one 'Select this hall' button, as a single message."""
    photos = list(hall["photo_urls"] or [])
    url = photos[0] if photos else None
    btn = f"hall_{hall['id']}"
    try:
        resp = await wa.send_room_card(ctx.pnid, ctx.to, caption, btn, "Select this hall", url)
    except Exception:
        if not url:
            raise
        log.exception("Hall photo failed: %s", url)
        resp = await wa.send_room_card(ctx.pnid, ctx.to, caption, btn, "Select this hall", None)
    await _log_out(ctx, resp, "button", caption)


async def on_aud_halls(ctx: Ctx, m: dict):
    bid = m["button_id"] or ""

    change = {"aud_date": "event_date", "aud_slot": "slot", "aud_guests": "guests"}.get(bid)
    if change:
        a = _aud(ctx)
        a.pop(change, None)
        a.pop("hall_id", None)
        await go(ctx, "AUD_HALLS", aud=a)
        return await next_aud_step(ctx)

    if bid.startswith("hall_"):
        hid = bid.removeprefix("hall_")
        hall = next((h for h in await available_halls(ctx) if str(h["id"]) == hid), None)
        if not hall:
            await say(ctx, "Sorry, that hall just became unavailable. 😔")
            return await show_halls(ctx)
        a = _aud(ctx)
        a["hall_id"] = hid
        await go(ctx, "AUD_CHECKOUT", aud=a)
        return await send_aud_checkout(ctx)

    if m["kind"] == "text" and await apply_aud_update(ctx, m["text"]):
        return
    await handle_free_text(ctx, m)



# ---------- AUD_CHECKOUT ----------
async def send_aud_checkout(ctx: Ctx):
    a = _aud(ctx)
    hall = next((h for h in await available_halls(ctx) if str(h["id"]) == a.get("hall_id")), None)
    if not hall:                                    # taken by someone else in the meantime
        await say(ctx, "Sorry, that hall is no longer available for your date. 😔")
        return await show_halls(ctx)

    branch = await db.get_branch(ctx.context["branch_id"])
    p = price_hall(hall, a["slot"])
    await say(ctx, aud_checkout_text(
        ctx.customer["name"], hall, branch, date.fromisoformat(a["event_date"]),
        a["slot"], a["guests"], event_label(a), p,
    ))
    await buttons(
        ctx, f"Total payable: *{inr(p['total'])}*\nWhat would you like to do?",
        [("aud_pay", "Confirm & Pay"), ("aud_change", "Change hall"), ("aud_cancel", "Cancel booking")],
    )


async def on_aud_checkout(ctx: Ctx, m: dict):
    bid = m["button_id"]

    if bid == "aud_pay":
        return await place_hall_booking(ctx)

    if bid == "aud_change":
        await go(ctx, "AUD_HALLS")
        return await show_halls(ctx)

    if bid == "aud_cancel":
        await go(ctx, "READY", aud={})
        return await send_services(ctx, "Booking cancelled. What would you like to do?")

    if m["kind"] == "text" and await apply_aud_update(ctx, m["text"]):
        return
    await handle_free_text(ctx, m)

async def apply_aud_update(ctx: Ctx, text: str) -> bool:
    """Handles free-text edits like 'actually change the number of people to 250'."""
    a = _aud(ctx)
    today = today_ist()

    p = await aud_ai.parse_event(text, today)
    if not p or not any(p.values()):
        return False

    updates = []
    criteria_changed = False

    if p["event_date"]:
        if p["event_date"] < today:
            await say(ctx, "⚠️ The event date can't be in the past.")
            return True
        a["event_date"] = p["event_date"].isoformat()
        updates.append(f"date to *{fmt(p['event_date'])}*")
        criteria_changed = True

    if p["slot"]:
        a["slot"] = p["slot"]
        updates.append(f"slot to *{SLOTS[p['slot']][0]}*")
        criteria_changed = True

    if p["guests"]:
        if not 1 <= p["guests"] <= MAX_HEADCOUNT:
            await say(ctx, f"Please enter a headcount between 1 and {MAX_HEADCOUNT}.")
            return True
        a["guests"] = p["guests"]
        updates.append(f"headcount to *{p['guests']}*")
        criteria_changed = True

    if p["event_type"]:
        if p["event_type"] != a.get("event_type"):
            a.pop("event_name", None)
        a["event_type"] = p["event_type"]
        if p["event_type"] == "OTHER" and p["event_name"]:
            a["event_name"] = p["event_name"]
        label = (
            event_label(a)
            if p["event_type"] != "OTHER" or a.get("event_name")
            else "Other"
        )
        updates.append(f"event to *{label}*")
    elif p["event_name"] and a.get("event_type") == "OTHER":
        a["event_name"] = p["event_name"]
        updates.append(f"event to *{p['event_name']}*")

    if not updates:
        return False

    if criteria_changed:
        a.pop("hall_id", None)  # re-check capacity/availability if date, slot, or guests changed

    await go(ctx, ctx.state, aud=a)
    await say(ctx, "Updated " + ", ".join(updates) + ". ✅")

    if (
        ctx.state == "AUD_CHECKOUT"
        and a.get("hall_id")
        and (a.get("event_type") != "OTHER" or a.get("event_name"))
    ):
        await send_aud_checkout(ctx)
    else:
        await next_aud_step(ctx)
    return True
# =====================================================================
# AUDITORIUM PAYMENT (UPI QR)
# =====================================================================
async def place_hall_booking(ctx: Ctx):
    """Checkout -> hold the hall -> send the UPI QR."""
    a = _aud(ctx)

    # Customer tapped Confirm twice: reuse the booking they already hold
    if a.get("booking_id"):
        b = await db.get_hall_booking(a["booking_id"])
        if b and b["status"] == "PENDING_PAYMENT" and not is_expired(b):
            await go(ctx, "AUD_PAY")
            return await send_hall_qr(ctx, b)

    hall = next((h for h in await available_halls(ctx) if str(h["id"]) == a.get("hall_id")), None)
    booking = None
    if hall:
        booking = await db.create_hall_booking(
            business_id=ctx.business["id"], branch_id=ctx.context["branch_id"],
            customer_id=ctx.customer["id"], auditorium_id=hall["id"],
            event_date=date.fromisoformat(a["event_date"]), slot=a["slot"], guests=a["guests"],
            event_type=a["event_type"], event_name=a.get("event_name"),
            totals=price_hall(hall, a["slot"]), hold_minutes=settings.PAYMENT_WINDOW_MIN,
        )
    if not booking:                              # taken by someone else a moment ago
        await say(ctx, "Sorry, that hall was just booked by someone else. 😔")
        await go(ctx, "AUD_HALLS")
        return await show_halls(ctx)

    a["booking_id"] = str(booking["id"])
    await go(ctx, "AUD_PAY", aud=a)
    await send_hall_qr(ctx, booking)


async def send_hall_qr(ctx: Ctx, booking):
    hall = await db.get_auditorium(booking["auditorium_id"])
    title = f"{hall['name']} • {fmt(booking['event_date'])} • {SLOTS[booking['slot']][0]}"
    png, caption = payments.build_hall_qr(booking, title)
    try:
        media_id = await wa.upload_media(ctx.pnid, png)
        resp = await wa.send_image(ctx.pnid, ctx.to, media_id, caption)
        await _log_out(ctx, resp, "image", caption)
    except Exception:
        log.exception("Could not send QR image for hall booking %s", booking["booking_no"])
        await say(ctx, caption + "\n\n(The QR image couldn't be loaded. You can pay manually "
                                 "using the UPI ID above.)")
    await buttons(
        ctx,
        "After paying, tap *Check payment*. We'll also message you here as soon as it's confirmed. ✅\n\n"
        "_If you've already paid, please don't cancel._",
        HALL_PAY_BUTTONS,
    )


async def on_aud_pay(ctx: Ctx, m: dict):
    a = _aud(ctx)
    b = await db.get_hall_booking(a["booking_id"]) if a.get("booking_id") else None
    if not b:
        await go(ctx, "READY", aud={})
        return await send_services(ctx, "What would you like to do?")

    if b["status"] != "PENDING_PAYMENT":         # paid, cancelled or expired elsewhere
        await go(ctx, "READY", aud={})
        return await show_hall_booking(ctx, b)

    if is_expired(b):
        if await db.cancel_pending_hall_booking(b["id"], "EXPIRED"):
            await go(ctx, "READY", aud={})
            return await send_services(
                ctx,
                f"⌛ Booking #{b['booking_no']} expired because payment wasn't received within "
                f"{settings.PAYMENT_WINDOW_MIN} minutes.\n"
                "If you already paid, please contact us. Otherwise you can book again:",
            )

    bid = m["button_id"]

    if bid == "apay_check":
        await say(ctx, "⏳ We haven't received your payment yet. Confirmation can take a minute.\n"
                       "If you've already paid, we'll message you as soon as it's confirmed.")
        return await buttons(ctx, "What would you like to do?", HALL_PAY_BUTTONS)

    if bid == "apay_resend":
        return await send_hall_qr(ctx, b)

    if bid == "apay_cancel":
        if await db.cancel_pending_hall_booking(b["id"], "CANCELLED"):
            await go(ctx, "READY", aud={})
            return await send_services(ctx, f"Booking #{b['booking_no']} cancelled. What would you like to do?")
        return await say(ctx, "Your payment just came through, so the booking can't be cancelled here. ✅")

    await handle_free_text(ctx, m)


async def show_hall_booking(ctx: Ctx, b):
    if b["status"] == "CONFIRMED":
        return await say(ctx, await bookings.hall_voucher_text(b))
    if b["status"] == "PENDING_PAYMENT" and not is_expired(b):
        return await say(ctx, f"⏳ Booking #{b['booking_no']} is waiting for payment ({inr(b['total'])}).\n"
                              "Please complete the payment, or book again from Auditorium Booking.")
    labels = {"CANCELLED": "was cancelled", "EXPIRED": "expired", "PENDING_PAYMENT": "expired"}
    await say(ctx, f"Booking #{b['booking_no']} {labels.get(b['status'], 'is not active')}.")