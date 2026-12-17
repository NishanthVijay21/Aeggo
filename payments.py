"""Payment QR. Plain UPI link -> QR image.
To move to a payment gateway later, replace build_payment_qr() with the gateway's
QR / payment-link API and have its webhook call orders.confirm_payment()."""
import io
from urllib.parse import quote, urlencode

import qrcode

from config import settings


def inr(x) -> str:
    x = float(x)
    return f"₹{int(x)}" if x == int(x) else f"₹{x:.2f}"


def upi_link(order) -> str:
    params = {
        "pa": settings.UPI_VPA,
        "pn": settings.UPI_PAYEE_NAME,
        "am": f"{float(order['total']):.2f}",
        "cu": "INR",
        "tn": f"Order {order['order_no']}",
        "tr": f"ORD{order['order_no']}",
    }
    return "upi://pay?" + urlencode(params, quote_via=quote)


def make_qr_png(data: str) -> bytes:
    img = qrcode.make(data, box_size=10, border=4)
    img = img.convert("RGB")          # WhatsApp rejects 1-bit PNGs
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_payment_qr(order) -> tuple[bytes, str]:
    """Returns (png_bytes, caption)."""
    png = make_qr_png(upi_link(order))
    caption = (
        f"🧾 *Order #{order['order_no']}*\n"
        f"Amount: *{inr(order['total'])}*\n"
        f"UPI ID: {settings.UPI_VPA}\n\n"
        "Scan this QR with any UPI app (GPay, PhonePe, Paytm) to pay.\n"
        f"Valid for {settings.PAYMENT_WINDOW_MIN} minutes."
    )
    return png, caption
def build_booking_qr(booking, title: str) -> tuple[bytes, str]:
    """UPI QR for a room booking. Returns (png_bytes, caption)."""
    params = {
        "pa": settings.UPI_VPA,
        "pn": settings.UPI_PAYEE_NAME,
        "am": f"{float(booking['total']):.2f}",
        "cu": "INR",
        "tn": f"Booking {booking['booking_no']}",
        "tr": f"BK{booking['booking_no']}",
    }
    png = make_qr_png("upi://pay?" + urlencode(params, quote_via=quote))
    caption = (
        f"🏨 *Room booking #{booking['booking_no']}*\n"
        f"{title}\n"
        f"Amount: *{inr(booking['total'])}*\n"
        f"UPI ID: {settings.UPI_VPA}\n\n"
        "Scan this QR with any UPI app (GPay, PhonePe, Paytm) to pay.\n"
        f"Your room is held for {settings.PAYMENT_WINDOW_MIN} minutes."
    )
    return png, caption
def build_hall_qr(booking, title: str) -> tuple[bytes, str]:
    """UPI QR for an auditorium booking. Returns (png_bytes, caption)."""
    params = {
        "pa": settings.UPI_VPA,
        "pn": settings.UPI_PAYEE_NAME,
        "am": f"{float(booking['total']):.2f}",
        "cu": "INR",
        "tn": f"Hall booking {booking['booking_no']}",
        "tr": f"AB{booking['booking_no']}",
    }
    png = make_qr_png("upi://pay?" + urlencode(params, quote_via=quote))
    caption = (
        f"🏛️ *Auditorium booking #{booking['booking_no']}*\n"
        f"{title}\n"
        f"Amount: *{inr(booking['total'])}*\n"
        f"UPI ID: {settings.UPI_VPA}\n\n"
        "Scan this QR with any UPI app (GPay, PhonePe, Paytm) to pay.\n"
        f"Your hall is held for {settings.PAYMENT_WINDOW_MIN} minutes."
    )
    return png, caption