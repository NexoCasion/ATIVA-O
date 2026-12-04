"""Puxar próxima ativação e devolver ao dia original (DIAGNOSTICO.md, Prioridade 1).

- Puxar (OFICINA, ADMIN): traz uma moto Pendente de um dia futuro para hoje como
  extra (não conta no limite) e roda a cascata a partir do dia original.
- Pedir devolução (OFICINA): cria uma solicitação pendente para o gerente.
- Devolver / recusar (somente ADMIN): a moto volta para a data original como extra,
  sem desfazer a cascata; ou continua hoje.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime

from fastapi import HTTPException

from .. import clock
from ..auth import CurrentUser
from ..database import db_cursor
from ..schemas import (
    ActivationResponse,
    PullCandidatesResponse,
    ReturnDecisionRequest,
    ReturnReasonRequest,
    ReturnRequestResponse,
    ReturnRequestsOverview,
)
from ..security import iso_now
from .activation_service import (
    activation_base_query,
    activation_snapshot,
    fetch_activation_or_404,
    row_to_activation,
)
from .audit_service import log_event
from .capacity_service import cascade_fill

SYSTEM_LOGIN = "sistema"


def _clock_iso() -> str:
    return clock.now().isoformat(timespec="seconds")


def _br(day: date) -> str:
    return day.strftime("%d/%m/%Y")


def _short_br(day: date) -> str:
    return day.strftime("%d/%m")


# --- Puxar ------------------------------------------------------------------


def list_pull_candidates(limit: int = 10) -> PullCandidatesResponse:
    today = clock.today().isoformat()
    limit = max(1, min(limit, 50))
    with db_cursor() as cursor:
        rows = cursor.execute(
            f"""
            {activation_base_query()}
              AND activations.status = 'Pendente'
              AND activations.activation_date > ?
            ORDER BY activations.activation_date ASC, activations.created_at ASC, activations.id ASC
            LIMIT ?
            """,
            (today, limit),
        ).fetchall()
        open_today = cursor.execute(
            """
            SELECT COUNT(*) AS total
            FROM activations
            WHERE deleted_at IS NULL
              AND activation_date = ?
              AND status IN ('Pendente', 'Em andamento')
            """,
            (today,),
        ).fetchone()
    return PullCandidatesResponse(
        open_today_count=int(open_today["total"]),
        candidates=[row_to_activation(row) for row in rows],
    )


def pull_activation(activation_id: int, current_user: CurrentUser) -> ActivationResponse:
    today = clock.today()
    with db_cursor(commit=True, immediate=True) as cursor:
        current = fetch_activation_or_404(cursor, activation_id)
        original_date = date.fromisoformat(current["activation_date"])
        if current["status"] != "Pendente":
            raise HTTPException(status_code=400, detail="Só é possível puxar motos com status Pendente.")
        if original_date <= today:
            raise HTTPException(status_code=400, detail="Só é possível puxar motos agendadas para dias futuros.")

        old_snapshot = activation_snapshot(current)
        now = iso_now()
        cursor.execute(
            """
            UPDATE activations
            SET activation_date = ?,
                original_activation_date = ?,
                pulled_at = ?,
                returned_at = NULL,
                is_extra = 1,
                updated_at = ?,
                last_changed_by = ?
            WHERE id = ?
            """,
            (today.isoformat(), original_date.isoformat(), _clock_iso(), now, current_user.username, activation_id),
        )
        updated = fetch_activation_or_404(cursor, activation_id)
        log_event(
            cursor,
            entity_type="activation",
            entity_id=activation_id,
            action="activation_pulled",
            performed_by_user_id=current_user.id,
            performed_by_login=current_user.username,
            seller_person_id=updated["seller_responsible_id"],
            mechanic_person_id=updated["mechanic_responsible_id"],
            motorcycle_status=updated["status"],
            old_value=old_snapshot,
            new_value=activation_snapshot(updated),
            details=f"Puxada de {_br(original_date)} para hoje ({_br(today)}) como extra.",
        )
        # Só abre vaga se ela ocupava vaga (uma moto já extra não libera nada).
        if not current["is_extra"]:
            cascade_fill(
                cursor,
                original_date,
                f"vaga liberada: ativação #{activation_id} puxada para {_short_br(today)}",
                current_user,
            )
        updated = fetch_activation_or_404(cursor, activation_id)
    return row_to_activation(updated)


# --- Devolver ---------------------------------------------------------------


def _return_block_reason(row: sqlite3.Row) -> str | None:
    if row["status"] == "Finalizado":
        return "a moto já foi finalizada"
    if row["status"] == "Cancelado":
        return "a ativação foi cancelada"
    original = date.fromisoformat(row["original_activation_date"])
    if original <= clock.today():
        return f"a data original ({_br(original)}) não é mais futura; a moto fica como atrasada"
    return None


def _require_pulled(row: sqlite3.Row) -> None:
    if not row["pulled_at"] or not row["original_activation_date"]:
        raise HTTPException(status_code=400, detail="Esta moto não foi puxada; não há data original para devolver.")


def _pending_request(cursor: sqlite3.Cursor, activation_id: int) -> sqlite3.Row | None:
    return cursor.execute(
        "SELECT * FROM return_requests WHERE activation_id = ? AND status = 'PENDENTE' ORDER BY id DESC LIMIT 1",
        (activation_id,),
    ).fetchone()


def _row_to_request(cursor: sqlite3.Cursor, row: sqlite3.Row, *, with_activation: bool = True) -> ReturnRequestResponse:
    activation = None
    if with_activation:
        activation_row = cursor.execute(
            f"{activation_base_query()} AND activations.id = ?",
            (row["activation_id"],),
        ).fetchone()
        activation = row_to_activation(activation_row) if activation_row else None
    return ReturnRequestResponse(
        id=row["id"],
        activation_id=row["activation_id"],
        requested_by=row["requested_by"],
        reason=row["reason"],
        status=row["status"],
        decided_by=row["decided_by"],
        decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
        decision_reason=row["decision_reason"],
        created_at=datetime.fromisoformat(row["created_at"]),
        activation=activation,
    )


def _log_rejection(
    cursor: sqlite3.Cursor,
    activation: sqlite3.Row,
    request_id: int,
    *,
    login: str,
    user_id: int | None,
    reason: str,
    automatic: bool,
) -> None:
    log_event(
        cursor,
        entity_type="activation",
        entity_id=activation["id"],
        action="return_rejected",
        performed_by_user_id=user_id,
        performed_by_login=login,
        seller_person_id=activation["seller_responsible_id"],
        mechanic_person_id=activation["mechanic_responsible_id"],
        motorcycle_status=activation["status"],
        new_value={"return_request_id": request_id, "reason": reason, "automatic": automatic},
        details=(
            f"Devolução recusada automaticamente: {reason}."
            if automatic
            else f"Devolução recusada por {login}. Motivo: {reason}."
        ),
    )


def _auto_reject(cursor: sqlite3.Cursor, activation: sqlite3.Row, request_id: int, reason: str) -> None:
    cursor.execute(
        """
        UPDATE return_requests
        SET status = 'RECUSADA', decided_by = ?, decided_at = ?, decision_reason = ?
        WHERE id = ?
        """,
        (SYSTEM_LOGIN, iso_now(), reason, request_id),
    )
    _log_rejection(cursor, activation, request_id, login=SYSTEM_LOGIN, user_id=None, reason=reason, automatic=True)


def request_return(
    activation_id: int,
    payload: ReturnReasonRequest,
    current_user: CurrentUser,
) -> ReturnRequestResponse:
    with db_cursor(commit=True, immediate=True) as cursor:
        activation = fetch_activation_or_404(cursor, activation_id)
        _require_pulled(activation)
        if _pending_request(cursor, activation_id) is not None:
            raise HTTPException(status_code=409, detail="Já existe um pedido de devolução pendente para esta moto.")

        cursor.execute(
            """
            INSERT INTO return_requests (activation_id, requested_by, reason, status, created_at)
            VALUES (?, ?, ?, 'PENDENTE', ?)
            """,
            (activation_id, current_user.username, payload.reason, iso_now()),
        )
        request_id = int(cursor.lastrowid)
        log_event(
            cursor,
            entity_type="activation",
            entity_id=activation_id,
            action="return_requested",
            performed_by_user_id=current_user.id,
            performed_by_login=current_user.username,
            seller_person_id=activation["seller_responsible_id"],
            mechanic_person_id=activation["mechanic_responsible_id"],
            motorcycle_status=activation["status"],
            new_value={"return_request_id": request_id, "reason": payload.reason},
            details=f"Oficina pediu devolução ao gerente. Motivo: {payload.reason}.",
        )

        block = _return_block_reason(activation)
        if block:
            _auto_reject(cursor, activation, request_id, block)

        row = cursor.execute("SELECT * FROM return_requests WHERE id = ?", (request_id,)).fetchone()
        return _row_to_request(cursor, row)


def approve_return(
    activation_id: int,
    payload: ReturnDecisionRequest,
    current_user: CurrentUser,
) -> ActivationResponse:
    blocked_message: str | None = None
    with db_cursor(commit=True, immediate=True) as cursor:
        current = fetch_activation_or_404(cursor, activation_id)
        _require_pulled(current)
        pending = _pending_request(cursor, activation_id)

        block = _return_block_reason(current)
        if block:
            if pending is not None:
                _auto_reject(cursor, current, int(pending["id"]), block)
            blocked_message = f"Não é possível devolver: {block}."
        else:
            original_date = date.fromisoformat(current["original_activation_date"])
            old_snapshot = activation_snapshot(current)
            now = iso_now()
            cursor.execute(
                """
                UPDATE activations
                SET activation_date = ?,
                    is_extra = 1,
                    pulled_at = NULL,
                    returned_at = ?,
                    updated_at = ?,
                    last_changed_by = ?
                WHERE id = ?
                """,
                (original_date.isoformat(), _clock_iso(), now, current_user.username, activation_id),
            )
            if pending is not None:
                cursor.execute(
                    """
                    UPDATE return_requests
                    SET status = 'APROVADA', decided_by = ?, decided_at = ?, decision_reason = ?
                    WHERE id = ?
                    """,
                    (current_user.username, now, payload.reason, pending["id"]),
                )
            updated = fetch_activation_or_404(cursor, activation_id)
            origin = (
                f"pedido de {pending['requested_by']} ({pending['reason']})"
                if pending is not None
                else "devolução direta do gerente"
            )
            log_event(
                cursor,
                entity_type="activation",
                entity_id=activation_id,
                action="activation_returned",
                performed_by_user_id=current_user.id,
                performed_by_login=current_user.username,
                seller_person_id=updated["seller_responsible_id"],
                mechanic_person_id=updated["mechanic_responsible_id"],
                motorcycle_status=updated["status"],
                old_value=old_snapshot,
                new_value={
                    **activation_snapshot(updated),
                    "return_request_id": pending["id"] if pending is not None else None,
                    "approved_by": current_user.username,
                },
                details=(
                    f"Devolvida para {_br(original_date)} como extra. Aprovado por {current_user.username}; "
                    f"{origin}. A cascata não foi desfeita."
                    + (f" Observação: {payload.reason}." if payload.reason else "")
                ),
            )

    if blocked_message:
        raise HTTPException(status_code=400, detail=blocked_message)
    return row_to_activation(updated)


def reject_return(
    activation_id: int,
    payload: ReturnReasonRequest,
    current_user: CurrentUser,
) -> ReturnRequestResponse:
    with db_cursor(commit=True, immediate=True) as cursor:
        activation = fetch_activation_or_404(cursor, activation_id)
        pending = _pending_request(cursor, activation_id)
        if pending is None:
            raise HTTPException(status_code=404, detail="Não há pedido de devolução pendente para esta moto.")
        cursor.execute(
            """
            UPDATE return_requests
            SET status = 'RECUSADA', decided_by = ?, decided_at = ?, decision_reason = ?
            WHERE id = ?
            """,
            (current_user.username, iso_now(), payload.reason, pending["id"]),
        )
        _log_rejection(
            cursor,
            activation,
            int(pending["id"]),
            login=current_user.username,
            user_id=current_user.id,
            reason=payload.reason,
            automatic=False,
        )
        row = cursor.execute("SELECT * FROM return_requests WHERE id = ?", (pending["id"],)).fetchone()
        return _row_to_request(cursor, row)


def return_requests_overview() -> ReturnRequestsOverview:
    today = clock.today().isoformat()
    with db_cursor() as cursor:
        pending_rows = cursor.execute(
            """
            SELECT return_requests.*
            FROM return_requests
            INNER JOIN activations ON activations.id = return_requests.activation_id
            WHERE return_requests.status = 'PENDENTE'
              AND activations.deleted_at IS NULL
            ORDER BY return_requests.created_at ASC, return_requests.id ASC
            """
        ).fetchall()
        pending = [_row_to_request(cursor, row) for row in pending_rows]
        pulled_rows = cursor.execute(
            f"""
            {activation_base_query()}
              AND activations.pulled_at IS NOT NULL
              AND DATE(activations.pulled_at) = ?
              AND activations.activation_date = ?
              AND activations.status NOT IN ('Finalizado', 'Cancelado')
            ORDER BY activations.pulled_at ASC, activations.id ASC
            """,
            (today, today),
        ).fetchall()
    return ReturnRequestsOverview(
        pending_count=len(pending),
        pending=pending,
        pulled_today_open=[row_to_activation(row) for row in pulled_rows],
    )
