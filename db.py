
import json
import asyncpg
from config import settings
import secrets
pool: asyncpg.Pool | None = None


async def _init_conn(conn):
    # make jsonb columns come back as Python dicts
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


async def connect():
    global pool
    pool = await asyncpg.create_pool(
        settings.DATABASE_URL,
        init=_init_conn,
        statement_cache_size=0,  # required for Supabase pooler (pgbouncer)
        min_size=1,
        max_size=5,
    )


async def disconnect():
    if pool:
        await pool.close()


# ---------- businesses / branches ----------
async def get_business(phone_number_id: str):
    return await pool.fetchrow(
        "select * from businesses where wa_phone_number_id = $1 and is_active",
        phone_number_id,
    )


async def list_branches(business_id):
    return await pool.fetch(
        "select * from branches where business_id = $1 and is_active", business_id
    )


async def get_branch(branch_id):
    return await pool.fetchrow("select * from branches where id = $1", branch_id)


# ---------- customers ----------
async def get_or_create_customer(business_id, wa_phone: str):
    return await pool.fetchrow(
        """
        insert into customers (business_id, wa_phone)
        values ($1, $2)
        on conflict (business_id, wa_phone)
        do update set wa_phone = excluded.wa_phone
        returning *
        """,
        business_id, wa_phone,
    )


async def update_customer(customer_id, **fields):
    allowed = {"name", "preferred_language", "consent_given_at"}
    cols = [k for k in fields if k in allowed]
    if not cols:
        return
    sets = ", ".join(f"{c} = ${i + 2}" for i, c in enumerate(cols))
    await pool.execute(
        f"update customers set {sets} where id = $1",
        customer_id, *[fields[c] for c in cols],
    )


# ---------- addresses ----------
async def save_address(customer_id, raw_text, lat, lng, branch_id):
    return await pool.fetchrow(
        """
        insert into customer_addresses
            (customer_id, raw_text, latitude, longitude, branch_id)
        values ($1, $2, $3, $4, $5)
        returning *
        """,
        customer_id, raw_text, lat, lng, branch_id,
    )


async def confirm_address(address_id, customer_id):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "update customer_addresses set is_default = false where customer_id = $1",
                customer_id,
            )
            await conn.execute(
                "update customer_addresses set confirmed = true, is_default = true where id = $1",
                address_id,
            )


# ---------- conversations ----------
async def get_or_create_conversation(business_id, customer_id):
    row = await pool.fetchrow(
        """
        select * from conversations
        where business_id = $1 and customer_id = $2
        order by created_at desc limit 1
        """,
        business_id, customer_id,
    )
    if row:
        return row
    return await pool.fetchrow(
        """
        insert into conversations (business_id, customer_id)
        values ($1, $2) returning *
        """,
        business_id, customer_id,
    )


async def set_state(conversation_id, state: str, context: dict):
    await pool.execute(
        """
        update conversations
        set state = $2, context = $3, last_message_at = now()
        where id = $1
        """,
        conversation_id, state, context,
    )


# ---------- messages ----------
async def log_message(conversation_id, wa_message_id, direction, msg_type, body, payload) -> bool:
    """Returns False if this wa_message_id was already processed (duplicate webhook)."""
    row = await pool.fetchrow(
        """
        insert into messages
            (conversation_id, wa_message_id, direction, msg_type, body, payload)
        values ($1, $2, $3, $4, $5, $6)
        on conflict (wa_message_id) do nothing
        returning id
        """,
        conversation_id, wa_message_id, direction, msg_type, body, payload,
    )
    return row is not None

# ---------- menu ----------
async def list_menu_items(branch_id):
    # WhatsApp list messages allow max 10 rows
    return await pool.fetch(
        """
        select * from menu_items
        where branch_id = $1 and is_available
        order by sort_order, name
        limit 10
        """,
        branch_id,
    )


async def get_menu_item(item_id, branch_id):
    """Returns None if the item doesn't exist, belongs to another branch, or is unavailable."""
    return await pool.fetchrow(
        "select * from menu_items where id = $1 and branch_id = $2 and is_available",
        item_id, branch_id,
    )


async def get_default_branch_id(customer_id):
    return await pool.fetchval(
        """
        select branch_id from customer_addresses
        where customer_id = $1 and confirmed and branch_id is not null
        order by is_default desc, created_at desc
        limit 1
        """,
        customer_id,
    )
# ---------- menu / address helpers ----------
async def get_menu_items_by_ids(branch_id, item_ids: list[str]):
    if not item_ids:
        return []
    return await pool.fetch(
        """
        select * from menu_items
        where branch_id = $1 and is_available and id = any($2::uuid[])
        """,
        branch_id, item_ids,
    )


async def get_default_address(customer_id):
    return await pool.fetchrow(
        """
        select * from customer_addresses
        where customer_id = $1 and confirmed
        order by is_default desc, created_at desc
        limit 1
        """,
        customer_id,
    )


# ---------- orders ----------
async def create_order(*, business_id, branch_id, customer_id, address, items: dict, totals: dict):
    """items = the cart dict {menu_item_id: {name, price, qty, prep}}"""
    async with pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow(
                """
                insert into orders
                    (business_id, branch_id, customer_id, address_id,
                     delivery_address, delivery_lat, delivery_lng,
                     subtotal, delivery_fee, tax, total, prep_time_min)
                values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                returning *
                """,
                business_id, branch_id, customer_id, address["id"],
                address["raw_text"], address["latitude"], address["longitude"],
                totals["subtotal"], totals["fee"], totals["tax"], totals["total"], totals["prep"],
            )
            await conn.executemany(
                """
                insert into order_items
                    (order_id, menu_item_id, name, unit_price, qty, prep_time_min)
                values ($1,$2,$3,$4,$5,$6)
                """,
                [(order["id"], iid, i["name"], i["price"], i["qty"], i["prep"])
                 for iid, i in items.items()],
            )
            await conn.execute(
                "insert into payments (order_id, amount) values ($1, $2)",
                order["id"], totals["total"],
            )
            await conn.execute(
                "insert into order_events (order_id, status) values ($1, 'PENDING_PAYMENT')",
                order["id"],
            )
    return order


async def get_order(order_id):
    return await pool.fetchrow("select * from orders where id = $1", order_id)


async def get_order_by_no(order_no: int):
    return await pool.fetchrow("select * from orders where order_no = $1", order_no)


async def get_latest_order(customer_id):
    return await pool.fetchrow(
        "select * from orders where customer_id = $1 order by created_at desc limit 1",
        customer_id,
    )


async def get_delivery(order_id):
    return await pool.fetchrow("select * from deliveries where order_id = $1", order_id)


async def cancel_pending_order(order_id, new_status: str):
    """CANCELLED or EXPIRED. Returns None if the order is no longer pending (e.g. just paid)."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                update orders set status = $2, updated_at = now()
                where id = $1 and status = 'PENDING_PAYMENT' returning *
                """,
                order_id, new_status,
            )
            if row:
                await conn.execute(
                    "insert into order_events (order_id, status) values ($1, $2)",
                    order_id, new_status,
                )
            return row


async def mark_order_paid(order_id, provider_ref):
    """Atomic and idempotent. A late payment on an EXPIRED order is still accepted
    (the money has arrived). Returns None if the order can't move to PAID."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow(
                """
                update orders set status = 'PAID', updated_at = now()
                where id = $1 and status in ('PENDING_PAYMENT', 'EXPIRED')
                returning *
                """,
                order_id,
            )
            if not order:
                return None
            await conn.execute(
                """
                update payments set status = 'SUCCESS', provider_ref = $2, paid_at = now()
                where order_id = $1
                """,
                order_id, provider_ref,
            )
            await conn.execute(
                "insert into order_events (order_id, status, note) values ($1, 'PAID', $2)",
                order_id, provider_ref,
            )
            # the tracking link only exists once payment is confirmed
            await conn.execute(
                """
                insert into deliveries (order_id, tracking_token) values ($1, $2)
                on conflict (order_id) do nothing
                """,
                order_id, secrets.token_urlsafe(16),
            )
    return order


async def update_order_status(order_id, expected: str, new_status: str,
                              rider_name=None, rider_phone=None):
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                update orders set status = $3, updated_at = now()
                where id = $1 and status = $2 returning *
                """,
                order_id, expected, new_status,
            )
            if not row:
                return None
            await conn.execute(
                "insert into order_events (order_id, status) values ($1, $2)",
                order_id, new_status,
            )
            if new_status == "OUT_FOR_DELIVERY":
                await conn.execute(
                    """
                    update deliveries
                    set rider_name = $2, rider_phone = $3, picked_up_at = now()
                    where order_id = $1
                    """,
                    order_id, rider_name, rider_phone,
                )
            elif new_status == "DELIVERED":
                await conn.execute(
                    "update deliveries set delivered_at = now() where order_id = $1", order_id
                )
            return row


async def set_rider_location(order_id, lat: float, lng: float):
    return await pool.fetchrow(
        """
        update deliveries
        set last_lat = $2, last_lng = $3, location_updated_at = now()
        where order_id = $1 returning order_id
        """,
        order_id, lat, lng,
    )


async def get_tracking(token: str):
    return await pool.fetchrow(
        """
        select o.order_no, o.status, o.prep_time_min,
               d.rider_name, d.last_lat, d.last_lng, d.location_updated_at
        from deliveries d join orders o on o.id = d.order_id
        where d.tracking_token = $1
        """,
        token,
    )


async def get_order_contact(order_id):
    """Everything needed to message the customer about an order, outside the webhook."""
    return await pool.fetchrow(
        """
        select c.wa_phone, b.wa_phone_number_id,
               (select id from conversations
                where customer_id = o.customer_id
                order by created_at desc limit 1) as conversation_id
        from orders o
        join customers c on c.id = o.customer_id
        join businesses b on b.id = o.business_id
        where o.id = $1
        """,
        order_id,
    )


async def reset_conversation_after_payment(customer_id):
    """Moves a customer waiting on payment back to READY with an empty cart."""
    await pool.execute(
        """
        update conversations
        set state = 'READY',
            context = context || '{"cart": {}, "order_id": null}'::jsonb,
            last_message_at = now()
        where id = (select id from conversations
                    where customer_id = $1 order by created_at desc limit 1)
          and state = 'AWAIT_PAYMENT'
        """,
        customer_id,
    )
async def list_all_menu_items(branch_id):
    return await pool.fetch(
        "select * from menu_items where branch_id = $1 and is_available order by sort_order, name",
        branch_id,
    )
# ---------- hotel rooms ----------
async def branch_has_rooms(branch_id) -> bool:
    return bool(await pool.fetchval(
        "select exists(select 1 from room_types where branch_id = $1 and is_active)", branch_id
    ))


async def list_available_rooms(branch_id, check_in, check_out, guests: int,
                               hold_minutes: int, beds: int | None = None):
    """Room types with rooms_left = total_rooms minus the busiest night in the stay.
    Counts CONFIRMED bookings and unexpired PENDING_PAYMENT holds."""
    return await pool.fetch(
        """
        select rt.*,
               rt.total_rooms - coalesce((
                   select max(c.cnt) from (
                       select count(*) as cnt
                       from generate_series($2::date, $3::date - 1, interval '1 day') as g(night)
                       join room_bookings rb
                         on rb.room_type_id = rt.id
                        and rb.check_in <= g.night::date
                        and rb.check_out > g.night::date
                        and (rb.status = 'CONFIRMED'
                             or (rb.status = 'PENDING_PAYMENT'
                                 and rb.created_at > now() - make_interval(mins => $5)))
                       group by g.night
                   ) c
               ), 0) as rooms_left
        from room_types rt
        where rt.branch_id = $1 and rt.is_active and rt.max_guests >= $4
        and ($6::int is null or rt.bed_count = $6 or ($6::int >= 3 and rt.bed_count >= $6::int))
        order by rt.price_per_night, rt.name
        """,
        branch_id, check_in, check_out, guests, hold_minutes,beds
    )
# ---------- room bookings ----------
# Busiest night in a stay = how many rooms of this type are already taken.
# Counts CONFIRMED bookings and unexpired payment holds, optionally ignoring one booking.
_BUSIEST_SQL = """
    select coalesce(max(c.cnt), 0) from (
        select count(*) as cnt
        from generate_series($2::date, $3::date - 1, interval '1 day') as g(night)
        join room_bookings rb
          on rb.room_type_id = $1
         and rb.check_in <= g.night::date
         and rb.check_out > g.night::date
         and (rb.status = 'CONFIRMED'
              or (rb.status = 'PENDING_PAYMENT'
                  and rb.created_at > now() - make_interval(mins => $4::int)))
         and ($5::uuid is null or rb.id <> $5::uuid)
        group by g.night
    ) c
"""


async def create_room_booking(*, business_id, branch_id, customer_id, room_type_id,
                              check_in, check_out, guests: int, totals: dict, hold_minutes: int):
    """Creates a PENDING_PAYMENT booking (the hold). Returns None if the room was just taken.
    Locking the room type row makes two customers booking at once safe."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            rt = await conn.fetchrow(
                "select total_rooms from room_types where id = $1 for update", room_type_id
            )
            if not rt:
                return None
            busiest = await conn.fetchval(_BUSIEST_SQL, room_type_id, check_in, check_out,
                                          hold_minutes, None)
            if busiest >= rt["total_rooms"]:
                return None
            return await conn.fetchrow(
                """
                insert into room_bookings
                    (business_id, branch_id, customer_id, room_type_id,
                     check_in, check_out, guests, subtotal, tax, total)
                values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                returning *
                """,
                business_id, branch_id, customer_id, room_type_id, check_in, check_out,
                guests, totals["subtotal"], totals["tax"], totals["total"],
            )


async def mark_room_booking_paid(booking_id, provider_ref, hold_minutes: int):
    """Returns (booking, None) on success, or (None, reason):
    not_found | already_paid | cancelled | room_taken.
    Re-checks capacity, because a hold that lapsed may have been given to someone else."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            b = await conn.fetchrow("select * from room_bookings where id = $1 for update", booking_id)
            if not b:
                return None, "not_found"
            if b["status"] == "CONFIRMED":
                return None, "already_paid"
            if b["status"] == "CANCELLED":
                return None, "cancelled"
            rt = await conn.fetchrow(
                "select total_rooms from room_types where id = $1 for update", b["room_type_id"]
            )
            busiest = await conn.fetchval(_BUSIEST_SQL, b["room_type_id"], b["check_in"],
                                          b["check_out"], hold_minutes, b["id"])
            if busiest >= rt["total_rooms"]:
                return None, "room_taken"
            row = await conn.fetchrow(
                """
                update room_bookings
                set status = 'CONFIRMED', payment_ref = $2, paid_at = now(), updated_at = now()
                where id = $1 returning *
                """,
                booking_id, provider_ref,
            )
            return row, None


async def cancel_pending_room_booking(booking_id, new_status: str):
    """CANCELLED or EXPIRED. Returns None if it is no longer pending (e.g. just paid)."""
    return await pool.fetchrow(
        """
        update room_bookings set status = $2, updated_at = now()
        where id = $1 and status = 'PENDING_PAYMENT' returning *
        """,
        booking_id, new_status,
    )


async def get_room_booking(booking_id):
    return await pool.fetchrow("select * from room_bookings where id = $1", booking_id)


async def get_room_booking_by_no(booking_no: int):
    return await pool.fetchrow("select * from room_bookings where booking_no = $1", booking_no)


async def get_room_type(room_type_id):
    return await pool.fetchrow("select * from room_types where id = $1", room_type_id)


async def get_customer_by_id(customer_id):
    return await pool.fetchrow("select * from customers where id = $1", customer_id)


async def list_customer_room_bookings(customer_id, hold_minutes: int):
    """Confirmed bookings plus pending ones that are still inside the payment window."""
    return await pool.fetch(
        """
        select rb.*, rt.name as room_name, 'room' as kind
        from room_bookings rb join room_types rt on rt.id = rb.room_type_id
        where rb.customer_id = $1
          and (rb.status = 'CONFIRMED'
               or (rb.status = 'PENDING_PAYMENT'
                   and rb.created_at > now() - make_interval(mins => $2::int)))
        order by rb.created_at desc
        limit 10
        """,
        customer_id, hold_minutes,
    )


async def get_booking_contact(booking_id):
    """Everything needed to message the customer outside the webhook."""
    return await pool.fetchrow(
        """
        select c.wa_phone, b.wa_phone_number_id,
               (select id from conversations
                where customer_id = rb.customer_id
                order by created_at desc limit 1) as conversation_id
        from room_bookings rb
        join customers c on c.id = rb.customer_id
        join businesses b on b.id = rb.business_id
        where rb.id = $1
        """,
        booking_id,
    )


async def reset_conversation_after_room_payment(customer_id):
    """Moves a customer who was waiting on the QR back to READY."""
    await pool.execute(
        """
        update conversations
        set state = 'READY',
            context = context || '{"stay": {}}'::jsonb,
            last_message_at = now()
        where id = (select id from conversations
                    where customer_id = $1 order by created_at desc limit 1)
          and state = 'HOTEL_PAY'
        """,
        customer_id,
    )
# ---------- auditorium ----------
async def branch_has_halls(branch_id) -> bool:
    return bool(await pool.fetchval(
        "select exists(select 1 from auditoriums where branch_id = $1 and is_active)", branch_id
    ))


async def list_available_halls(branch_id, event_date, slot: str, guests: int, hold_minutes: int):
    """Halls that fit the headcount and have no conflicting booking.
    Morning conflicts with Morning and Full Day, Evening with Evening and Full Day,
    Full Day with everything. Counts CONFIRMED bookings and unexpired payment holds."""
    return await pool.fetch(
        """
        select a.* from auditoriums a
        where a.branch_id = $1 and a.is_active and a.capacity >= $4::int
          and not exists (
              select 1 from auditorium_bookings ab
              where ab.auditorium_id = a.id
                and ab.event_date = $2::date
                and (ab.slot = $3::text or ab.slot = 'FULL_DAY' or $3::text = 'FULL_DAY')
                and (ab.status = 'CONFIRMED'
                     or (ab.status = 'PENDING_PAYMENT'
                         and ab.created_at > now() - make_interval(mins => $5::int)))
          )
        order by a.capacity
        """,
        branch_id, event_date, slot, guests, hold_minutes,
    )
# ---------- auditorium bookings ----------
# How many active bookings clash with this hall/date/slot.
# Morning clashes with Morning + Full Day, Evening with Evening + Full Day, Full Day with all.
_HALL_CONFLICT_SQL = """
    select count(*) from auditorium_bookings ab
    where ab.auditorium_id = $1
      and ab.event_date = $2::date
      and (ab.slot = $3::text or ab.slot = 'FULL_DAY' or $3::text = 'FULL_DAY')
      and (ab.status = 'CONFIRMED'
           or (ab.status = 'PENDING_PAYMENT'
               and ab.created_at > now() - make_interval(mins => $4::int)))
      and ($5::uuid is null or ab.id <> $5::uuid)
"""


async def create_hall_booking(*, business_id, branch_id, customer_id, auditorium_id, event_date,
                              slot: str, guests: int, event_type: str, event_name,
                              totals: dict, hold_minutes: int):
    """Creates a PENDING_PAYMENT booking (the hold). Returns None if the hall was just taken.
    Locking the hall row makes two customers booking at once safe."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            hall = await conn.fetchrow(
                "select capacity from auditoriums where id = $1 for update", auditorium_id
            )
            if not hall or guests > hall["capacity"]:
                return None
            clashes = await conn.fetchval(_HALL_CONFLICT_SQL, auditorium_id, event_date,
                                          slot, hold_minutes, None)
            if clashes:
                return None
            return await conn.fetchrow(
                """
                insert into auditorium_bookings
                    (business_id, branch_id, customer_id, auditorium_id, event_date, slot,
                     guests, event_type, event_name, subtotal, tax, total)
                values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                returning *
                """,
                business_id, branch_id, customer_id, auditorium_id, event_date, slot,
                guests, event_type, event_name, totals["rent"], totals["tax"], totals["total"],
            )


async def mark_hall_booking_paid(booking_id, provider_ref, hold_minutes: int):
    """Returns (booking, None) on success, or (None, reason):
    not_found | already_paid | cancelled | hall_taken.
    Re-checks for clashes, because a hold that lapsed may have been given to someone else."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            b = await conn.fetchrow(
                "select * from auditorium_bookings where id = $1 for update", booking_id
            )
            if not b:
                return None, "not_found"
            if b["status"] == "CONFIRMED":
                return None, "already_paid"
            if b["status"] == "CANCELLED":
                return None, "cancelled"
            await conn.execute("select 1 from auditoriums where id = $1 for update", b["auditorium_id"])
            clashes = await conn.fetchval(_HALL_CONFLICT_SQL, b["auditorium_id"], b["event_date"],
                                          b["slot"], hold_minutes, b["id"])
            if clashes:
                return None, "hall_taken"
            row = await conn.fetchrow(
                """
                update auditorium_bookings
                set status = 'CONFIRMED', payment_ref = $2, paid_at = now(), updated_at = now()
                where id = $1 returning *
                """,
                booking_id, provider_ref,
            )
            return row, None


async def cancel_pending_hall_booking(booking_id, new_status: str):
    """CANCELLED or EXPIRED. Returns None if it is no longer pending (e.g. just paid)."""
    return await pool.fetchrow(
        """
        update auditorium_bookings set status = $2, updated_at = now()
        where id = $1 and status = 'PENDING_PAYMENT' returning *
        """,
        booking_id, new_status,
    )


async def get_hall_booking(booking_id):
    return await pool.fetchrow("select * from auditorium_bookings where id = $1", booking_id)


async def get_hall_booking_by_no(booking_no: int):
    return await pool.fetchrow("select * from auditorium_bookings where booking_no = $1", booking_no)


async def get_auditorium(auditorium_id):
    return await pool.fetchrow("select * from auditoriums where id = $1", auditorium_id)


async def list_customer_hall_bookings(customer_id, hold_minutes: int):
    """Confirmed bookings plus pending ones that are still inside the payment window."""
    return await pool.fetch(
        """
        select ab.*, a.name as hall_name, 'hall' as kind
        from auditorium_bookings ab join auditoriums a on a.id = ab.auditorium_id
        where ab.customer_id = $1
          and (ab.status = 'CONFIRMED'
               or (ab.status = 'PENDING_PAYMENT'
                   and ab.created_at > now() - make_interval(mins => $2::int)))
        order by ab.created_at desc
        limit 10
        """,
        customer_id, hold_minutes,
    )


async def get_hall_booking_contact(booking_id):
    return await pool.fetchrow(
        """
        select c.wa_phone, b.wa_phone_number_id,
               (select id from conversations
                where customer_id = ab.customer_id
                order by created_at desc limit 1) as conversation_id
        from auditorium_bookings ab
        join customers c on c.id = ab.customer_id
        join businesses b on b.id = ab.business_id
        where ab.id = $1
        """,
        booking_id,
    )


async def reset_conversation_after_hall_payment(customer_id):
    """Moves a customer who was waiting on the QR back to READY."""
    await pool.execute(
        """
        update conversations
        set state = 'READY',
            context = context || '{"aud": {}}'::jsonb,
            last_message_at = now()
        where id = (select id from conversations
                    where customer_id = $1 order by created_at desc limit 1)
          and state = 'AUD_PAY'
        """,
        customer_id,
    )
# ---------- food orders (customer history) ----------
async def list_customer_orders(customer_id, hold_minutes: int):
    """Paid/active orders plus pending ones still inside the payment window.
    Cancelled and expired orders are left out."""
    return await pool.fetch(
        """
        select o.*, 'order' as kind
        from orders o
        where o.customer_id = $1
          and (o.status not in ('PENDING_PAYMENT', 'CANCELLED', 'EXPIRED')
               or (o.status = 'PENDING_PAYMENT'
                   and o.created_at > now() - make_interval(mins => $2::int)))
        order by o.created_at desc
        limit 10
        """,
        customer_id, hold_minutes,
    )


async def get_order_items(order_id):
    return await pool.fetch(
        "select * from order_items where order_id = $1 order by name", order_id
    )