import html

STEPS = [
    ("PAID", "Payment received"),
    ("PREPARING", "Being prepared"),
    ("OUT_FOR_DELIVERY", "Out for delivery"),
    ("DELIVERED", "Delivered"),
]
ORDER = [code for code, _ in STEPS]


def render_tracking(t) -> str:
    status = t["status"]
    idx = ORDER.index(status) if status in ORDER else -1

    steps = "".join(
        f'<li style="margin:10px 0;{"font-weight:600;" if i == idx else ""}">'
        f'{"✅" if i <= idx else "⚪"} {label}</li>'
        for i, (_, label) in enumerate(STEPS)
    )

    extra = ""
    if t["rider_name"] and status == "OUT_FOR_DELIVERY":
        extra += f"<p>🛵 Delivery partner: <b>{html.escape(t['rider_name'])}</b></p>"
    if status == "OUT_FOR_DELIVERY" and t["last_lat"] is not None:
        url = f"https://www.google.com/maps?q={t['last_lat']},{t['last_lng']}"
        when = t["location_updated_at"].strftime("%H:%M UTC")
        extra += (f'<p><a href="{url}">📍 View delivery partner on map</a>'
                  f"<br><small>Location updated at {when}</small></p>")
    if status == "PREPARING":
        extra += f"<p>⏱ Estimated preparation time: {t['prep_time_min']} min</p>"

    return f"""<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta http-equiv="refresh" content="20">
<title>Order #{t['order_no']}</title>
</head>
<body style="font-family:system-ui,sans-serif;max-width:420px;margin:24px auto;padding:0 16px;">
<h2>Order #{t['order_no']}</h2>
<ul style="list-style:none;padding:0;">{steps}</ul>
{extra}
<p><small>This page refreshes automatically.</small></p>
</body></html>"""