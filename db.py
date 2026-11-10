
import json
import asyncpg
from config import settings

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