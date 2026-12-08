"""Conversation flow.
Onboarding : ASK_LOCATION -> CONFIRM_LOCATION -> ASK_NAME -> READY
Food       : FOOD_MENU -> FOOD_QTY -> FOOD_CART -> FOOD_CONFIRM -> AWAIT_PAYMENT -> READY
After payment, status updates and notifications are driven by orders.py.
"""
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
import ai
import db
import geo
import orders
import payments
import whatsapp as wa
from config import settings
from payments import inr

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
        # Scenario B: a full request typed in one message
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
    if ctx.state.startswith("FOOD_") and (is_greeting(m) or bid.startswith("svc_")):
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
    await buttons(ctx, text, SERVICES)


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

    if m["button_id"] in ("svc_hotel", "svc_auditorium"):
        return await send_services(ctx, "That service is coming soon 🚧\nPlease choose another option:")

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

    if intent in ("hotel_booking", "auditorium_booking"):
        if not onboarded:
            return False
        await send_services(ctx, "That service is coming soon 🚧\nPlease choose another option:")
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