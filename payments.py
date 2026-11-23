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