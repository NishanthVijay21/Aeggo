"""Order lifecycle: payment confirmation, status changes, customer notifications.
Called by the admin API endpoints now, and by the web dashboard / payment webhook later."""
import logging

import db
import whatsapp as wa
from config import settings
from payments import inr

log = logging.getLogger("wa-bot")

STATUS_LABEL = {
    "PENDING_PAYMENT": "⏳ Waiting for payment",
    "PAID": "✅ Payment received",
    "PREPARING": "👨‍🍳 Being prepared",
    "OUT_FOR_DELIVERY": "🛵 Out for delivery",
    "DELIVERED": "🎉 Delivered",
    "CANCELLED": "❌ Cancelled",
    "EXPIRED": "⌛ Expired (payment not received)",
}

# allowed moves after payment
ALLOWED = {
    "PAID": {"PREPARING"},
    "PREPARING": {"OUT_FOR_DELIVERY"},
    "OUT_FOR_DELIVERY": {"DELIVERED"},
}


def track_url(token: str) -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/track/{token}"


def track_text(order, delivery) -> str:
    lines = [f"📦 *Order #{order['order_no']}*", STATUS_LABEL[order["status"]]]
    if order["status"] == "PENDING_PAYMENT":
        lines.append("Tracking starts as soon as your payment is confirmed.")
    elif delivery and order["status"] in ("PAID", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"):
        if order["status"] == "OUT_FOR_DELIVERY" and delivery["rider_name"]:
            lines.append(f"Delivery partner: {delivery['rider_name']}")
        lines.append(f"🔗 Live tracking: {track_url(delivery['tracking_token'])}")
    return "\n".join(lines)


async def _notify(order, text: str):
    """Sends a WhatsApp message with a 'Track order' button. Never raises.
    Note: free-form messages only work within 24h of the customer's last message;
    beyond that WhatsApp requires an approved template."""
    try:
        c = await db.get_order_contact(order["id"])
        if order["status"]=="DELIVERED":
            resp=await wa.send_text(c["wa_phone_number_id"],c["wa_phone"],text)
            msg_type="text"
        else:
            resp = await wa.send_buttons(
                c["wa_phone_number_id"], c["wa_phone"], text,
                [(f"track_{order['id']}", "Track order")],
            )
            msg_type="button"
        wa_id = (resp.get("messages") or [{}])[0].get("id")
        await db.log_message(c["conversation_id"], wa_id, "out", msg_type, text, resp)
    except Exception:
        log.exception("Failed to notify customer for order %s", order["id"])


# ---------- payment ----------
async def confirm_payment(order_no: int, provider_ref: str | None = None) -> bool:
    """Marks an order as paid, creates the tracking link, notifies the customer.
    Returns False if it was already confirmed (safe to call twice)."""
    order = await db.get_order_by_no(order_no)
    if not order:
        raise ValueError("Order not found")
    if order["status"] in ("PAID", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"):
        return False
    if order["status"] == "CANCELLED":
        raise ValueError("Order was cancelled by the customer. A refund is needed.")

    paid = await db.mark_order_paid(order["id"], provider_ref)
    if not paid:
        return False

    await db.reset_conversation_after_payment(paid["customer_id"])
    await _notify(
        paid,
        f"✅ *Payment received!*\n\nOrder #{paid['order_no']} is confirmed.\n"
        f"⏱ Estimated preparation time: *{paid['prep_time_min']} min*\n\n"
        "We'll keep you updated here. Tap below anytime to track your order.",
    )
    return True


# ---------- status updates ----------
def _status_message(order, delivery) -> str:
    no, status = order["order_no"], order["status"]
    if status == "PREPARING":
        return f"👨‍🍳 Order #{no} is now being prepared."
    if status == "OUT_FOR_DELIVERY":
        rider = f" with {delivery['rider_name']}" if delivery and delivery["rider_name"] else ""
        link = f"\n\n🔗 Live tracking: {track_url(delivery['tracking_token'])}" if delivery else ""
        return f"🛵 Order #{no} is out for delivery{rider}!{link}"
    if status == "DELIVERED":
        return f"🎉 Order #{no} has been delivered. Enjoy your meal! Thank you for ordering. 🙏"
    return f"Order #{no}: {STATUS_LABEL[status]}"


async def set_status(order_no: int, new_status: str, rider_name=None, rider_phone=None):
    new_status = new_status.upper()
    order = await db.get_order_by_no(order_no)
    if not order:
        raise ValueError("Order not found")
    if new_status not in ALLOWED.get(order["status"], set()):
        raise ValueError(f"Cannot move order from {order['status']} to {new_status}")
    if new_status == "OUT_FOR_DELIVERY" and not rider_name:
        raise ValueError("rider_name is required for OUT_FOR_DELIVERY")

    updated = await db.update_order_status(
        order["id"], order["status"], new_status, rider_name, rider_phone
    )
    if not updated:
        raise ValueError("Order status changed in the meantime, please retry")

    delivery = await db.get_delivery(order["id"])
    await _notify(updated, _status_message(updated, delivery))
    return updated


async def update_rider_location(order_no: int, lat: float, lng: float):
    order = await db.get_order_by_no(order_no)
    if not order:
        raise ValueError("Order not found")
    if order["status"] != "OUT_FOR_DELIVERY":
        raise ValueError("Location can only be updated while the order is out for delivery")
    await db.set_rider_location(order["id"], lat, lng)