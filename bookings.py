"""Hotel room bookings: payment confirmation, confirmation message, notifications."""
import logging

import db
import whatsapp as wa
from config import settings
from hotel_utils import bed_text, fmt, nights_word
from payments import inr
from aud_utils import SLOTS, event_label, slot_label
log = logging.getLogger("wa-bot")


async def voucher_text(b) -> str:
    """The booking confirmation the customer can open at any time."""
    room = await db.get_room_type(b["room_type_id"])
    branch = await db.get_branch(b["branch_id"])
    cust = await db.get_customer_by_id(b["customer_id"])
    nights = (b["check_out"] - b["check_in"]).days
    lines = [
        "✅ *Booking confirmed*", "",
        f"🎫 Booking number: *#{b['booking_no']}*",
        f"👤 Guest: {cust['name']}",
        f"🏨 {branch['name']}",
        f"🛏️ {room['name']} ({bed_text(room)})",
        f"👥 {b['guests']} guest{'s' if b['guests'] != 1 else ''}",
        f"📅 Check-in: {fmt(b['check_in'])} from {branch['check_in_time']}",
        f"📅 Check-out: {fmt(b['check_out'])} by {branch['check_out_time']} ({nights_word(nights)})",
        f"💰 Paid: {inr(b['total'])} (incl. tax)",
    ]
    if b["payment_ref"]:
        lines.append(f"🧾 Payment ref: {b['payment_ref']}")
    lines += ["", "Please show this message at reception when you arrive."]
    return "\n".join(lines)


async def _notify(b, text: str):
    """Sends a WhatsApp message with a 'My bookings' button. Never raises.
    Free-form messages only work within 24h of the customer's last message."""
    try:
        c = await db.get_booking_contact(b["id"])
        resp = await wa.send_buttons(
            c["wa_phone_number_id"], c["wa_phone"], text, [("mybookings", "My bookings")]
        )
        wa_id = (resp.get("messages") or [{}])[0].get("id")
        await db.log_message(c["conversation_id"], wa_id, "out", "button", text, resp)
    except Exception:
        log.exception("Failed to notify customer for booking %s", b["id"])


async def confirm_room_payment(booking_no: int, provider_ref: str | None = None) -> bool:
    """Marks a booking as paid and sends the confirmation.
    Returns False if it was already confirmed (safe to call twice)."""
    b = await db.get_room_booking_by_no(booking_no)
    if not b:
        raise ValueError("Booking not found")

    row, reason = await db.mark_room_booking_paid(b["id"], provider_ref, settings.PAYMENT_WINDOW_MIN)
    if reason == "already_paid":
        return False
    if reason == "cancelled":
        raise ValueError("The customer cancelled this booking. A refund is needed.")
    if reason == "room_taken":
        raise ValueError("The payment hold expired and the room was given to someone else. "
                         "Refund the customer or offer another room.")
    if reason:
        raise ValueError("Could not confirm this booking")

    await db.reset_conversation_after_room_payment(row["customer_id"])
    await _notify(row, "🎉 *Payment received!*\n\n" + await voucher_text(row))
    return True
async def hall_voucher_text(b) -> str:
    """The auditorium booking confirmation the customer can open at any time."""
    hall = await db.get_auditorium(b["auditorium_id"])
    branch = await db.get_branch(b["branch_id"])
    cust = await db.get_customer_by_id(b["customer_id"])
    lines = [
        "✅ *Booking confirmed*", "",
        f"🎫 Booking number: *#{b['booking_no']}*",
        f"👤 Booked by: {cust['name']}",
        f"🏨 {branch['name']}",
        f"🏛️ {hall['name']} (capacity up to {hall['capacity']})",
        f"📅 {fmt(b['event_date'])}",
        f"🕑 {slot_label(b['slot'])}",
        f"🎉 Event: {event_label(dict(b))}",
        f"👥 Expected headcount: {b['guests']}",
        f"💰 Paid: {inr(b['total'])} (incl. tax)",
    ]
    if b["payment_ref"]:
        lines.append(f"🧾 Payment ref: {b['payment_ref']}")
    lines += ["", "Please show this message at the venue on the day of your event."]
    return "\n".join(lines)


async def _notify_hall(b, text: str):
    """Sends a WhatsApp message with a 'My bookings' button. Never raises."""
    try:
        c = await db.get_hall_booking_contact(b["id"])
        resp = await wa.send_buttons(
            c["wa_phone_number_id"], c["wa_phone"], text, [("mybookings", "My bookings")]
        )
        wa_id = (resp.get("messages") or [{}])[0].get("id")
        await db.log_message(c["conversation_id"], wa_id, "out", "button", text, resp)
    except Exception:
        log.exception("Failed to notify customer for hall booking %s", b["id"])


async def confirm_hall_payment(booking_no: int, provider_ref: str | None = None) -> bool:
    """Marks an auditorium booking as paid and sends the confirmation.
    Returns False if it was already confirmed (safe to call twice)."""
    b = await db.get_hall_booking_by_no(booking_no)
    if not b:
        raise ValueError("Booking not found")

    row, reason = await db.mark_hall_booking_paid(b["id"], provider_ref, settings.PAYMENT_WINDOW_MIN)
    if reason == "already_paid":
        return False
    if reason == "cancelled":
        raise ValueError("The customer cancelled this booking. A refund is needed.")
    if reason == "hall_taken":
        raise ValueError("The payment hold expired and the hall was given to someone else. "
                         "Refund the customer or offer another date.")
    if reason:
        raise ValueError("Could not confirm this booking")

    await db.reset_conversation_after_hall_payment(row["customer_id"])
    await _notify_hall(row, "🎉 *Payment received!*\n\n" + await hall_voucher_text(row))
    return True