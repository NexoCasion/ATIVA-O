"""Fonte única da regra de vagas, dias úteis e cascata.

Antes, a contagem de vagas estava copiada em activation_service, settings_service
e no frontend. Agora tudo passa por aqui.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from .. import clock
from ..security import iso_now
from .audit_service import log_event

DEFAULT_DAILY_ACTIVATION_LIMIT = 8

# Uma ativação ocupa vaga se não foi excluída, não foi cancelada e não é extra.
# Extras (puxadas pela oficina ou devolvidas pelo gerente) ficam fora do limite.
OCCUPIES_SLOT_SQL = "deleted_at IS NULL AND status <> 'Cancelado' AND is_extra = 0"

# Só motos pendentes e que ocupam vaga descem na cascata.
MOVABLE_BY_CASCADE_SQL = "deleted_at IS NULL AND status = 'Pendente' AND is_extra = 0"

# Ordem da fila: dia mais próximo, depois created_at, depois id.
QUEUE_ORDER_SQL = "activation_date ASC, created_at ASC, id ASC"


# --- Configuração -----------------------------------------------------------


def safe_int(value: str | int | None, default: int) -> int:
    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def get_daily_activation_limit(cursor: sqlite3.Cursor) -> int:
    row = cursor.execute(
        "SELECT value FROM system_settings WHERE key = 'daily_activation_limit'",
    ).fetchone()
    return safe_int(row["value"] if row else None, DEFAULT_DAILY_ACTIVATION_LIMIT)


# --- Dias úteis -------------------------------------------------------------


def is_business_day(target_date: date) -> bool:
    return target_date.weekday() < 5


def first_business_day_on_or_after(target_date: date) -> date:
    current = target_date
    while not is_business_day(current):
        current += timedelta(days=1)
    return current


def next_business_day(target_date: date) -> date:
    return first_business_day_on_or_after(target_date + timedelta(days=1))


# --- Vagas ------------------------------------------------------------------


def count_occupied_slots(
    cursor: sqlite3.Cursor,
    day: date,
    *,
    exclude_activation_id: int | None = None,
) -> int:
    query = f"SELECT COUNT(*) AS total FROM activations WHERE {OCCUPIES_SLOT_SQL} AND activation_date = ?"
    params: list[Any] = [day.isoformat()]
    if exclude_activation_id is not None:
        query += " AND id <> ?"
        params.append(exclude_activation_id)
    row = cursor.execute(query, params).fetchone()
    return int(row["total"]) if row else 0


def capacity_for_range(cursor: sqlite3.Cursor, start: date, end: date) -> list[dict[str, Any]]:
    """Por dia (inclusive): limite, ocupadas, extras, disponíveis e se passou do limite."""
    limit = get_daily_activation_limit(cursor)
    rows = cursor.execute(
        """
        SELECT
            activation_date,
            SUM(CASE WHEN is_extra = 0 THEN 1 ELSE 0 END) AS occupied,
            SUM(CASE WHEN is_extra = 1 THEN 1 ELSE 0 END) AS extras
        FROM activations
        WHERE deleted_at IS NULL
          AND status <> 'Cancelado'
          AND activation_date BETWEEN ? AND ?
        GROUP BY activation_date
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    by_date = {row["activation_date"]: row for row in rows}

    result: list[dict[str, Any]] = []
    current = start
    while current <= end:
        row = by_date.get(current.isoformat())
        occupied = int(row["occupied"] or 0) if row else 0
        extras = int(row["extras"] or 0) if row else 0
        result.append(
            {
                "date": current,
                "limit": limit,
                "occupied": occupied,
                "extras": extras,
                "available": max(0, limit - occupied),
                "over_limit": occupied + extras > limit,
            }
        )
        current += timedelta(days=1)
    return result


# --- Cascata ----------------------------------------------------------------


def _next_cascade_candidate(cursor: sqlite3.Cursor, day: date) -> sqlite3.Row | None:
    """Próxima moto da fila que pode descer para `day` (respeita a data do pedido)."""
    return cursor.execute(
        f"""
        SELECT *
        FROM activations
        WHERE {MOVABLE_BY_CASCADE_SQL}
          AND activation_date > ?
          AND (order_date IS NULL OR order_date <= ?)
        ORDER BY {QUEUE_ORDER_SQL}
        LIMIT 1
        """,
        (day.isoformat(), day.isoformat()),
    ).fetchone()


def _has_movable_after(cursor: sqlite3.Cursor, day: date) -> bool:
    row = cursor.execute(
        f"SELECT 1 FROM activations WHERE {MOVABLE_BY_CASCADE_SQL} AND activation_date > ? LIMIT 1",
        (day.isoformat(),),
    ).fetchone()
    return row is not None


def cascade_fill(
    cursor: sqlite3.Cursor,
    from_date: date,
    reason: str,
    current_user: Any,
) -> list[int]:
    """Preenche vagas a partir de `from_date` com motos pendentes dos dias seguintes.

    Regras (DIAGNOSTICO.md, Prioridade 1, item 2):
    - nunca coloca moto em hoje: o primeiro dia possível é o próximo dia útil;
    - só move `Pendente` que ocupa vaga (extras não descem);
    - ordem da fila: dia, created_at, id;
    - pula fim de semana;
    - nunca coloca uma moto antes da sua order_date (pega a seguinte);
    - cada moto movida gera `activation_moved_up_by_cascade` no audit_logs.

    Deve ser chamada dentro da mesma transação da ação que abriu a vaga.
    Retorna os ids movidos, na ordem em que desceram.
    """
    today = clock.today()
    limit = get_daily_activation_limit(cursor)
    day = first_business_day_on_or_after(max(from_date, next_business_day(today)))
    moved: list[int] = []

    while _has_movable_after(cursor, day):
        free_slots = limit - count_occupied_slots(cursor, day)
        while free_slots > 0:
            candidate = _next_cascade_candidate(cursor, day)
            if candidate is None:
                break
            _move_up(cursor, candidate, day, reason, current_user)
            moved.append(int(candidate["id"]))
            free_slots -= 1
        day = next_business_day(day)

    return moved


def _move_up(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    new_day: date,
    reason: str,
    current_user: Any,
) -> None:
    old_day = date.fromisoformat(row["activation_date"])
    now = iso_now()
    cursor.execute(
        """
        UPDATE activations
        SET activation_date = ?,
            cascade_moved_from = COALESCE(cascade_moved_from, ?),
            cascade_moved_at = ?,
            updated_at = ?,
            last_changed_by = ?
        WHERE id = ?
        """,
        (
            new_day.isoformat(),
            old_day.isoformat(),
            now,
            now,
            current_user.username,
            row["id"],
        ),
    )
    log_event(
        cursor,
        entity_type="activation",
        entity_id=row["id"],
        action="activation_moved_up_by_cascade",
        performed_by_user_id=current_user.id,
        performed_by_login=current_user.username,
        seller_person_id=row["seller_responsible_id"],
        mechanic_person_id=row["mechanic_responsible_id"],
        motorcycle_status=row["status"],
        old_value={"activation_date": old_day.isoformat()},
        new_value={"activation_date": new_day.isoformat(), "reason": reason},
        details=(
            f"Adiantada de {old_day.strftime('%d/%m/%Y')} para {new_day.strftime('%d/%m/%Y')}. "
            f"Motivo: {reason}."
        ),
    )


def frees_future_slot(row: sqlite3.Row) -> bool:
    """A ativação ocupava vaga num dia futuro (então sair dela abre vaga para a cascata)."""
    return (
        row["deleted_at"] is None
        and row["status"] != "Cancelado"
        and not row["is_extra"]
        and date.fromisoformat(row["activation_date"]) > clock.today()
    )
