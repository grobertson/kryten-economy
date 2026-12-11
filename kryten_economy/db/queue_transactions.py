"""Queue payment rules executed entirely inside the owner's database transaction.

Both stores use this implementation so price, retry, counter and refund semantics
cannot drift. The adapter supplies an already locked transaction, never a pool.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

QueuePolicy = Callable[[dict[str, Any]], tuple[int, int]]


class QueueConnection(Protocol):
    async def row(self, sql: str, *args: Any) -> dict[str, Any] | None: ...

    async def execute(self, sql: str, *args: Any) -> None: ...


def failure(code: str) -> dict[str, Any]:
    return {"success": False, "error_code": code}


def _utc(value: Any) -> datetime:
    parsed = (
        value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    )
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


async def spend(
    con: QueueConnection,
    *,
    username: str,
    channel: str,
    request_id: str,
    tier: str,
    duration_sec: int,
    expected_cost_z: int | None,
    policy: QueuePolicy,
    cooldown_seconds: int,
    now: datetime,
    pg: bool,
) -> dict[str, Any]:
    existing = await con.row(
        "SELECT * FROM queue_spend_requests WHERE request_id = ?", request_id
    )
    if existing:
        if (existing["username"], existing["channel"], existing["tier"]) != (
            username,
            channel,
            tier,
        ):
            return failure("request_id_conflict")
        if expected_cost_z is not None:
            tx = await con.row(
                "SELECT metadata FROM transactions WHERE id = ?",
                existing["transaction_id"],
            )
            metadata = json.loads(tx["metadata"] or "{}") if tx else {}
            if (
                existing["cost_z"] != expected_cost_z
                or metadata.get("duration_sec") != duration_sec
            ):
                return failure("request_id_conflict")
        if existing["refunded"]:
            return failure("already_refunded")
        return {
            "success": True,
            "cost_z": existing["cost_z"],
            "tier": tier,
            "request_id": request_id,
            "idempotent_replay": True,
        }

    account = await con.row(
        "SELECT * FROM accounts WHERE username = ? AND channel = ?"
        + (" FOR UPDATE" if pg else ""),
        username,
        channel,
    )
    if not account:
        return failure("insufficient_balance")
    if account.get("economy_banned"):
        return failure("permission_denied")
    cost, max_queues = policy(account)
    if cost < 0:
        raise ValueError("queue cost must be nonnegative")
    if expected_cost_z is not None and cost != expected_cost_z:
        return failure("price_changed")
    day = now.date() if pg else now.date().isoformat()
    daily = await con.row(
        "SELECT queues_used FROM daily_activity WHERE username = ? AND channel = ? AND date = ?",
        username,
        channel,
        day,
    )
    if daily and daily["queues_used"] >= max_queues:
        return failure("daily_limit_reached")
    # Include legacy PM spends; refunded NATS spends no longer impose a cooldown.
    last = await con.row(
        "SELECT t.created_at FROM transactions t LEFT JOIN queue_spend_requests q "
        "ON t.trigger_id = 'spend.queue.' || q.request_id "
        "WHERE t.username = ? AND t.channel = ? AND t.type = 'spend' "
        "AND t.trigger_id LIKE 'spend.queue%' AND (q.refunded IS NULL OR q.refunded = ?) "
        "ORDER BY t.id DESC LIMIT 1",
        username,
        channel,
        False,
    )
    if last and (now - _utc(last["created_at"])).total_seconds() < cooldown_seconds:
        return failure("cooldown_active")
    if account["balance"] < cost:
        return failure("insufficient_balance")
    await con.execute(
        "UPDATE accounts SET balance = balance - ?, lifetime_spent = lifetime_spent + ? "
        "WHERE username = ? AND channel = ?",
        cost,
        cost,
        username,
        channel,
    )
    tx = await con.row(
        "INSERT INTO transactions (username, channel, amount, type, reason, trigger_id, metadata) "
        "VALUES (?, ?, ?, 'spend', 'Queue spend', ?, ?) RETURNING id",
        username,
        channel,
        -cost,
        f"spend.queue.{request_id}",
        json.dumps({"duration_sec": duration_sec}),
    )
    assert tx is not None
    await con.execute(
        "INSERT INTO queue_spend_requests "
        "(request_id, username, channel, cost_z, tier, transaction_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        request_id,
        username,
        channel,
        cost,
        tier,
        tx["id"],
        now if pg else now.isoformat(),
    )
    await con.execute(
        "INSERT INTO daily_activity (username, channel, date, queues_used) VALUES (?, ?, ?, 1) "
        "ON CONFLICT (username, channel, date) DO UPDATE SET queues_used = daily_activity.queues_used + 1",
        username,
        channel,
        day,
    )
    return {
        "success": True,
        "cost_z": cost,
        "tier": tier,
        "request_id": request_id,
        "new_balance": account["balance"] - cost,
    }


async def refund(
    con: QueueConnection, *, username: str, channel: str, request_id: str, pg: bool
) -> dict[str, Any]:
    row = await con.row(
        "SELECT * FROM queue_spend_requests WHERE request_id = ?", request_id
    )
    if not row:
        return {**failure("unknown_request_id"), "error": "unknown_request_id"}
    if (row["username"], row["channel"]) != (username, channel):
        return failure("request_id_conflict")
    if row["refunded"]:
        return {
            "success": True,
            "refunded": row["cost_z"],
            "request_id": request_id,
            "idempotent_replay": True,
        }
    account = await con.row(
        "SELECT balance FROM accounts WHERE username = ? AND channel = ?"
        + (" FOR UPDATE" if pg else ""),
        username,
        channel,
    )
    if not account:
        return failure("account_missing")
    cost = row["cost_z"]
    await con.execute(
        "UPDATE accounts SET balance = balance + ?, lifetime_spent = "
        "CASE WHEN lifetime_spent >= ? THEN lifetime_spent - ? ELSE 0 END "
        "WHERE username = ? AND channel = ?",
        cost,
        cost,
        cost,
        username,
        channel,
    )
    await con.execute(
        "INSERT INTO transactions (username, channel, amount, type, reason, trigger_id) "
        "VALUES (?, ?, ?, 'refund', 'Queue refund', ?)",
        username,
        channel,
        cost,
        f"refund.queue.{request_id}",
    )
    await con.execute(
        "UPDATE queue_spend_requests SET refunded = ?, refunded_at = CURRENT_TIMESTAMP "
        "WHERE request_id = ?",
        True,
        request_id,
    )
    day = _utc(row["created_at"]).astimezone(timezone.utc).date()
    await con.execute(
        "UPDATE daily_activity SET queues_used = CASE WHEN queues_used > 0 THEN queues_used - 1 ELSE 0 END "
        "WHERE username = ? AND channel = ? AND date = ?",
        username,
        channel,
        day if pg else day.isoformat(),
    )
    return {
        "success": True,
        "refunded": cost,
        "new_balance": account["balance"] + cost,
        "request_id": request_id,
    }


async def payment_status(
    con: QueueConnection, *, username: str, channel: str, request_id: str
) -> dict[str, Any]:
    row = await con.row(
        "SELECT * FROM queue_spend_requests WHERE request_id = ?", request_id
    )
    if row is None:
        return {"success": True, "status": "not_found"}
    if (row["username"], row["channel"]) != (username, channel):
        return failure("request_id_conflict")
    return {
        "success": True,
        "status": "refunded" if row["refunded"] else "charged",
        "request_id": request_id,
        "cost_z": row["cost_z"],
    }


class SqliteQueueConnection:
    """Synchronous SQLite adapter used exclusively on the store's executor thread."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    async def row(self, sql: str, *args: Any) -> dict[str, Any] | None:
        row = self.connection.execute(sql, args).fetchone()
        return dict(row) if row else None

    async def execute(self, sql: str, *args: Any) -> None:
        self.connection.execute(sql, args)


class PgQueueConnection:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @staticmethod
    def sql(sql: str) -> str:
        parts = sql.split("?")
        return "".join(
            part + (f"${i + 1}" if i < len(parts) - 1 else "")
            for i, part in enumerate(parts)
        )

    async def row(self, sql: str, *args: Any) -> dict[str, Any] | None:
        row = await self.connection.fetchrow(self.sql(sql), *args)
        return dict(row) if row else None

    async def execute(self, sql: str, *args: Any) -> None:
        await self.connection.execute(self.sql(sql), *args)
