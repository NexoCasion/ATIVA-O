from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from ..auth import CurrentUser
from ..database import db_cursor
from ..schemas import SettingsResponse, SettingsUpdate
from ..security import iso_now
from .audit_service import log_event

DEFAULT_DAILY_ACTIVATION_LIMIT = 8
DEFAULT_ACTIVATION_TIME = "17:00"


def safe_int(value: str | int | None, default: int) -> int:
    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def get_daily_activation_limit(cursor: sqlite3.Cursor | None = None) -> int:
    if cursor is not None:
        row = cursor.execute(
            "SELECT value FROM system_settings WHERE key = 'daily_activation_limit'",
        ).fetchone()
        return safe_int(row["value"] if row else None, DEFAULT_DAILY_ACTIVATION_LIMIT)

    with db_cursor() as settings_cursor:
        row = settings_cursor.execute(
            "SELECT value FROM system_settings WHERE key = 'daily_activation_limit'",
        ).fetchone()
    return safe_int(row["value"] if row else None, DEFAULT_DAILY_ACTIVATION_LIMIT)


def _is_business_day(target_date: date) -> bool:
    return target_date.weekday() < 5


def _next_business_day(target_date: date) -> date:
    current = target_date + timedelta(days=1)
    while not _is_business_day(current):
        current += timedelta(days=1)
    return current


def _row_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _count_scheduled_activations(
    cursor: sqlite3.Cursor,
    target_date: date,
    *,
    exclude_activation_id: int | None = None,
) -> int:
    query = """
        SELECT COUNT(*) AS total
        FROM activations
        WHERE deleted_at IS NULL
          AND status <> 'Cancelado'
          AND activation_date = ?
    """
    params: list[Any] = [target_date.isoformat()]
    if exclude_activation_id is not None:
        query += " AND id <> ?"
        params.append(exclude_activation_id)

    row = cursor.execute(query, params).fetchone()
    return int(row["total"]) if row else 0


def _next_available_schedule_date(
    cursor: sqlite3.Cursor,
    source_date: date,
    daily_limit: int,
    *,
    activation_id: int,
) -> date:
    candidate = _next_business_day(source_date)
    while _count_scheduled_activations(
        cursor,
        candidate,
        exclude_activation_id=activation_id,
    ) >= daily_limit:
        candidate = _next_business_day(candidate)
    return candidate


def _overloaded_dates(cursor: sqlite3.Cursor, daily_limit: int) -> list[str]:
    today = date.today().isoformat()
    rows = cursor.execute(
        """
        SELECT activation_date, COUNT(*) AS total
        FROM activations
        WHERE deleted_at IS NULL
          AND status <> 'Cancelado'
          AND activation_date >= ?
        GROUP BY activation_date
        HAVING COUNT(*) > ?
        ORDER BY activation_date ASC
        """,
        (today, daily_limit),
    ).fetchall()
    return [row["activation_date"] for row in rows]


def _scheduled_rows_for_date(cursor: sqlite3.Cursor, activation_date: str) -> list[sqlite3.Row]:
    return cursor.execute(
        """
        SELECT *
        FROM activations
        WHERE deleted_at IS NULL
          AND status <> 'Cancelado'
          AND activation_date = ?
        ORDER BY created_at ASC, id ASC
        """,
        (activation_date,),
    ).fetchall()


def rebalance_activations_after_limit_change(
    cursor: sqlite3.Cursor,
    daily_limit: int,
    current_user: CurrentUser,
) -> int:
    moved_count = 0
    blocked_dates: set[str] = set()

    while True:
        overloaded_date = next(
            (date_value for date_value in _overloaded_dates(cursor, daily_limit) if date_value not in blocked_dates),
            None,
        )
        if overloaded_date is None:
            return moved_count

        rows = _scheduled_rows_for_date(cursor, overloaded_date)
        protected_rows = [row for row in rows if row["status"] != "Pendente"]
        pending_rows = [row for row in rows if row["status"] == "Pendente"]
        pending_slots_to_keep = max(0, daily_limit - len(protected_rows))
        rows_to_move = pending_rows[pending_slots_to_keep:]

        if not rows_to_move:
            blocked_dates.add(overloaded_date)
            continue

        source_date = date.fromisoformat(overloaded_date)
        for row in rows_to_move:
            destination_date = _next_available_schedule_date(
                cursor,
                source_date,
                daily_limit,
                activation_id=row["id"],
            )
            old_snapshot = _row_snapshot(row)
            now = iso_now()
            cursor.execute(
                """
                UPDATE activations
                SET activation_date = ?,
                    activation_time = ?,
                    updated_at = ?,
                    last_changed_by = ?
                WHERE id = ?
                """,
                (
                    destination_date.isoformat(),
                    DEFAULT_ACTIVATION_TIME,
                    now,
                    current_user.username,
                    row["id"],
                ),
            )
            updated = cursor.execute("SELECT * FROM activations WHERE id = ?", (row["id"],)).fetchone()
            log_event(
                cursor,
                entity_type="activation",
                entity_id=row["id"],
                action="activation_rescheduled_by_limit_change",
                performed_by_user_id=current_user.id,
                performed_by_login=current_user.username,
                seller_person_id=updated["seller_responsible_id"],
                mechanic_person_id=updated["mechanic_responsible_id"],
                motorcycle_status=updated["status"],
                old_value=old_snapshot,
                new_value=_row_snapshot(updated),
                details=(
                    "Ativação pendente reagendada automaticamente após alteração "
                    f"do limite diário para {daily_limit}."
                ),
            )
            moved_count += 1


def get_settings() -> SettingsResponse:
    with db_cursor() as cursor:
        rows = cursor.execute("SELECT key, value FROM system_settings").fetchall()
    data = {row["key"]: row["value"] for row in rows}
    return SettingsResponse(
        public_url=data.get("public_url", ""),
        company_name=data.get("company_name", "Oficina de Motos"),
        auto_refresh_seconds=safe_int(data.get("auto_refresh_seconds"), 15),
        daily_activation_limit=safe_int(data.get("daily_activation_limit"), DEFAULT_DAILY_ACTIVATION_LIMIT),
    )


def update_settings(payload: SettingsUpdate, current_user: CurrentUser) -> SettingsResponse:
    settings = payload.model_dump(exclude_none=True)
    now = iso_now()
    moved_count = 0
    with db_cursor(commit=True) as cursor:
        old_settings = get_settings().model_dump()
        for key, value in settings.items():
            cursor.execute(
                """
                INSERT INTO system_settings (key, value, updated_at, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (key, str(value), now, current_user.username),
            )
        if "daily_activation_limit" in settings:
            moved_count = rebalance_activations_after_limit_change(
                cursor,
                safe_int(settings["daily_activation_limit"], DEFAULT_DAILY_ACTIVATION_LIMIT),
                current_user,
            )
        log_event(
            cursor,
            entity_type="settings",
            action="settings_updated",
            performed_by_user_id=current_user.id,
            performed_by_login=current_user.username,
            old_value=old_settings,
            new_value={**settings, "schedule_adjusted_count": moved_count},
            details=(
                "Configurações do sistema alteradas. "
                f"{moved_count} ativações pendentes foram reagendadas automaticamente."
                if moved_count
                else "Configurações do sistema alteradas."
            ),
        )
    return get_settings().model_copy(update={"schedule_adjusted_count": moved_count})
