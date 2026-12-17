"""Pure helpers for hotel booking: dates, pricing, message text."""
from datetime import date, datetime, timedelta, timezone

from config import settings
from payments import inr


def today_ist() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()


def fmt(d: date) -> str:
    return f"{d:%a, %d %b %Y}"


def nights_word(n: int) -> str:
    return f"{n} night{'s' if n != 1 else ''}"


def bed_text(room) -> str:
    return f"{room['bed_count']} × {room['bed_type']}"


def nightly_rates(room, check_in: date, check_out: date) -> list[tuple[date, float]]:
    rates, d = [], check_in
    while d < check_out:
        rate = float(room["price_per_night"])
        rates.append((d, rate))
        d += timedelta(days=1)
    return rates


def price_stay(room, check_in: date, check_out: date) -> dict:
    rates = nightly_rates(room, check_in, check_out)
    subtotal = round(sum(r for _, r in rates), 2)
    tax = round(subtotal * settings.HOTEL_TAX_PERCENT / 100, 2)
    return {"rates": rates, "nights": len(rates), "subtotal": subtotal,
            "tax": tax, "total": round(subtotal + tax, 2)}


def breakdown_lines(room, rates) -> list[str]:
    """One line per night, e.g. '• Tue, 15 Dec: ₹4500'."""
    lines = []
    for d, rate in rates:
        weekend = room["weekend_price"] is not None and d.weekday() in (4, 5)
        lines.append(f"• {d:%a, %d %b}: {inr(rate)}" + (" (weekend rate)" if weekend else ""))
    return lines


def room_caption(room, branch, ci: date, co: date, guests: int, p: dict) -> str:
    lo, hi = min(r for _, r in p["rates"]), max(r for _, r in p["rates"])
    per_night = f"{inr(lo)}/night" if lo == hi else f"{inr(lo)}–{inr(hi)}/night"
    lines = [f"🛏️ *{room['name']}*"]
    if room["description"]:
        lines.append(room["description"])
    lines += ["", f"🛌 {bed_text(room)}  •  👥 up to {room['max_guests']} guests"]
    if room["amenities"]:
        lines.append("✨ " + ", ".join(room["amenities"]))
    lines += [
        "",
        f"📅 {fmt(ci)} → {fmt(co)} ({nights_word(p['nights'])})",
        f"💰 {per_night} • *Total {inr(p['total'])}* incl. tax",
        f"🕑 Check-in {branch['check_in_time']} • Check-out {branch['check_out_time']}",
    ]
    return "\n".join(lines)[:1024]


def checkout_text(name: str, room, branch, ci: date, co: date, guests: int, p: dict) -> str:
    lines = [
        "🧾 *Booking summary*", "",
        f"👤 Guest: {name}",
        f"🏨 {branch['name']}",
        f"🛏️ {room['name']} ({bed_text(room)})",
        f"👥 {guests} guest{'s' if guests != 1 else ''}",
        f"📅 {fmt(ci)} → {fmt(co)} ({nights_word(p['nights'])})",
        f"🕑 Check-in {branch['check_in_time']} • Check-out {branch['check_out_time']}",
        "", "*Price*",
        f"{inr(p['rates'][0][1])} per night × {nights_word(p['nights'])} = {inr(p['subtotal'])}",
        "",
        f"Room charges: {inr(p['subtotal'])}",
        f"Tax ({settings.HOTEL_TAX_PERCENT:g}%): {inr(p['tax'])}",
        f"*Total: {inr(p['total'])}*",
    ]
    if branch["hotel_policy"]:
        lines += ["", "📋 " + branch["hotel_policy"][:200]]
    return "\n".join(lines)
def beds_label(n: int | None) -> str:
    if not n:
        return "any"
    return f"{n} bed" if n == 1 else (f"{n} beds" if n == 2 else f"{n}+ beds")