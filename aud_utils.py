"""Pure helpers for auditorium booking: slots, pricing, message text."""
from datetime import date

from config import settings
from hotel_utils import fmt
from payments import inr

# Placeholder timings: replace with the client's real slots
SLOTS = {
    "MORNING": ("Morning", "8:00 AM – 1:00 PM"),
    "EVENING": ("Evening", "4:00 PM – 10:00 PM"),
    "FULL_DAY": ("Full Day", "8:00 AM – 10:00 PM"),
}
PRICE_COL = {"MORNING": "morning_price", "EVENING": "evening_price", "FULL_DAY": "full_day_price"}
EVENT_LABELS = {"WEDDING": "Wedding/Function", "CONFERENCE": "Conference/Seminar"}


def slot_label(slot: str) -> str:
    name, hours = SLOTS[slot]
    return f"{name} ({hours})"


def event_label(a: dict) -> str:
    if a.get("event_type") == "OTHER":
        return a.get("event_name") or "Other"
    return EVENT_LABELS.get(a.get("event_type"), "Event")


def price_hall(hall, slot: str) -> dict:
    rent = round(float(hall[PRICE_COL[slot]]), 2)
    tax = round(rent * settings.AUDITORIUM_TAX_PERCENT / 100, 2)
    return {"rent": rent, "tax": tax, "total": round(rent + tax, 2)}


def hall_caption(hall, d: date, slot: str, p: dict) -> str:
    lines = [f"🏛️ *{hall['name']}*"]
    if hall["description"]:
        lines.append(hall["description"])
    lines += ["", f"👥 Capacity: up to {hall['capacity']} guests"]
    if hall["amenities"]:
        lines.append("✨ " + ", ".join(hall["amenities"]))
    lines += [
        "",
        f"📅 {fmt(d)}",
        f"🕑 {slot_label(slot)}",
        f"💰 Rent {inr(p['rent'])} • *Total {inr(p['total'])}* incl. tax",
    ]
    return "\n".join(lines)[:1024]


def checkout_text(name: str, hall, branch, d: date, slot: str, guests: int, label: str, p: dict) -> str:
    lines = [
        "🧾 *Auditorium booking summary*", "",
        f"👤 Booked by: {name}",
        f"🏨 {branch['name']}",
        f"🏛️ {hall['name']} (capacity up to {hall['capacity']})",
        f"📅 {fmt(d)}",
        f"🕑 {slot_label(slot)}",
        f"🎉 Event: {label}",
        f"👥 Expected headcount: {guests}",
        "", "*Price*",
        f"Hall rent ({SLOTS[slot][0]}): {inr(p['rent'])}",
        f"Tax ({settings.AUDITORIUM_TAX_PERCENT:g}%): {inr(p['tax'])}",
        f"*Total: {inr(p['total'])}*",
    ]
    if branch["auditorium_policy"]:
        lines += ["", "📋 " + branch["auditorium_policy"][:300]]
    return "\n".join(lines)