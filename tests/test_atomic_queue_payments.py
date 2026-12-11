"""Money-path acceptance tests, shared by SQLite and opt-in PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest

from kryten_economy.database import EconomyDatabase


@pytest.fixture(params=["sqlite", "postgres"])
def payment_store(request):
    if request.param == "postgres":
        return request.getfixturevalue("pg_store")
    return request.getfixturevalue("database"), "test"


async def seed(store, channel):
    await store.get_or_create_account("Alice", channel)
    await store.credit("Alice", channel, 1000, "test")


async def pay(store, store_channel, request_id, **overrides):
    args = dict(
        username="Alice",
        channel=store_channel,
        request_id=request_id,
        tier="queue",
        duration_sec=120,
        expected_cost_z=100,
        policy=lambda _: (100, 10),
        cooldown_seconds=0,
    )
    args.update(overrides)
    return await store.atomic_queue_spend(**args)


async def test_concurrent_confirmation_charges_once(payment_store):
    db, channel = payment_store
    await seed(db, channel)
    request_id = str(uuid4())
    results = await asyncio.gather(*(pay(db, channel, request_id) for _ in range(12)))
    assert all(r["success"] for r in results)
    assert sum(not r.get("idempotent_replay", False) for r in results) == 1
    account = await db.get_account("Alice", channel)
    assert account["balance"] == 900
    assert account["lifetime_spent"] == 100
    assert await db.get_queues_today("Alice", channel) == 1
    transactions = await db.get_recent_transactions("Alice", channel)
    assert sum(t["type"] == "spend" for t in transactions) == 1


async def test_price_change_and_request_binding(payment_store):
    db, channel = payment_store
    await seed(db, channel)
    request_id = str(uuid4())
    result = await pay(db, channel, request_id, policy=lambda _: (110, 10))
    assert result["error_code"] == "price_changed"
    assert await db.get_balance("Alice", channel) == 1000
    assert await db.get_queue_spend_request(request_id) is None
    assert (await pay(db, channel, request_id))["success"]
    for overrides in [
        dict(username="Mallory"),
        dict(channel="elsewhere"),
        dict(tier="playnext"),
        dict(duration_sec=240),
        dict(expected_cost_z=99),
    ]:
        assert (await pay(db, channel, request_id, **overrides))[
            "error_code"
        ] == "request_id_conflict"
    assert await db.get_balance("Alice", channel) == 900


async def test_concurrent_distinct_requests_respect_daily_limit(payment_store):
    db, channel = payment_store
    await seed(db, channel)
    results = await asyncio.gather(
        *(pay(db, channel, str(uuid4()), policy=lambda _: (100, 1)) for _ in range(8))
    )
    assert sum(r["success"] for r in results) == 1
    assert all(
        r["success"] or r["error_code"] == "daily_limit_reached" for r in results
    )
    assert await db.get_balance("Alice", channel) == 900


async def test_concurrent_refund_restores_original_day_and_lifetime(payment_store):
    db, channel = payment_store
    await seed(db, channel)
    request_id = str(uuid4())
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    module = (
        "kryten_economy.db.database_pg"
        if type(db).__name__.endswith("Pg")
        else "kryten_economy.database"
    )
    with patch(f"{module}.datetime", wraps=datetime) as clock:
        clock.now.return_value = yesterday
        assert (await pay(db, channel, request_id))["success"]
    wrong = await db.atomic_queue_refund("Mallory", channel, request_id)
    assert wrong["error_code"] == "request_id_conflict"
    results = await asyncio.gather(
        *(db.atomic_queue_refund("Alice", channel, request_id) for _ in range(8))
    )
    assert all(r["success"] for r in results)
    assert sum(not r.get("idempotent_replay", False) for r in results) == 1
    account = await db.get_account("Alice", channel)
    assert account["balance"] == 1000
    assert account["lifetime_spent"] == 0
    assert (
        await db.get_or_create_daily_activity(
            "Alice", channel, yesterday.date().isoformat()
        )
    )["queues_used"] == 0
    assert (await pay(db, channel, request_id))["error_code"] == "already_refunded"


async def test_fault_rolls_back_debit_retry_record_and_counter(tmp_path):
    db = EconomyDatabase(str(tmp_path / "fault.sqlite"))
    await db.initialize()
    await seed(db, "test")
    con = db._get_connection()
    con.execute(
        "CREATE TRIGGER fail_payment BEFORE INSERT ON queue_spend_requests "
        "BEGIN SELECT RAISE(ABORT, 'injected crash'); END"
    )
    con.commit()
    con.close()
    with pytest.raises(Exception, match="injected crash"):
        await pay(db, "test", "lost")
    assert await db.get_balance("Alice", "test") == 1000
    assert await db.get_queue_spend_request("lost") is None
    assert await db.get_queues_today("Alice", "test") == 0
    assert not any(
        t["type"] == "spend" for t in await db.get_recent_transactions("Alice", "test")
    )
