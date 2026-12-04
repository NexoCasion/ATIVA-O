from __future__ import annotations

import threading
from datetime import date, datetime

from backend.app.auth import CurrentUser
from backend.app.schemas import ActivationCreate
from backend.app.services.activation_service import create_activation

TODAY = "2026-12-04"  # sexta
MON_07 = "2026-12-07"
TUE_08 = "2026-12-08"
WED_09 = "2026-12-09"


# --- Puxar + cascata ---------------------------------------------------------


def test_pull_moves_to_today_as_extra_and_cascades_down_the_queue(client, db, login):
    db.set_limit(8)
    day07 = db.fill(MON_07, 8)
    day08 = db.fill(TUE_08, 8)
    day09 = db.fill(WED_09, 8)

    response = client.post(f"/api/activations/{day07[0]}/pull", headers=login("oficina"))
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["activation_date"] == TODAY
    assert body["is_extra"] is True
    assert body["original_activation_date"] == MON_07
    assert body["pulled_at"] is not None

    # A mais antiga do 08 desce para o 07; a mais antiga do 09 desce para o 08; a vaga sobra no 09.
    assert db.row(day08[0])["activation_date"] == MON_07
    assert db.row(day09[0])["activation_date"] == TUE_08
    assert db.row(day08[1])["activation_date"] == TUE_08
    assert db.occupied(MON_07) == 8
    assert db.occupied(TUE_08) == 8
    assert db.occupied(WED_09) == 7
    assert db.occupied(TODAY) == 0  # extra não ocupa vaga

    cascade_logs = db.audit("activation_moved_up_by_cascade")
    assert [log["entity_id"] for log in cascade_logs] == [day08[0], day09[0]]
    assert "puxada para 04/12" in cascade_logs[0]["details"]
    assert db.row(day08[0])["cascade_moved_from"] == TUE_08
    assert len(db.audit("activation_pulled")) == 1


def test_pull_candidates_follow_queue_order_and_warn_about_open_today(client, db, login):
    db.set_limit(8)
    db.fill(TODAY, 2)
    later_day_created_first = db.insert(TUE_08)
    in_progress = db.insert(MON_07, status="Em andamento")
    earlier_day = db.insert(MON_07)
    same_day_second = db.insert(MON_07)

    response = client.get("/api/activations/pull-candidates?limit=10", headers=login("oficina"))
    assert response.status_code == 200, response.text
    data = response.json()

    assert data["open_today_count"] == 2
    ids = [item["id"] for item in data["candidates"]]
    assert ids == [earlier_day, same_day_second, later_day_created_first]
    assert in_progress not in ids


def test_pull_is_only_for_office_and_admin(client, db, login):
    target = db.insert(MON_07)
    response = client.post(f"/api/activations/{target}/pull", headers=login("vendedor"))
    assert response.status_code == 403
    response = client.post(f"/api/activations/{target}/pull", headers=login("admin"))
    assert response.status_code == 200


def test_pull_rejects_non_pending_or_not_future(client, db, login):
    in_progress = db.insert(MON_07, status="Em andamento")
    today_row = db.insert(TODAY)
    assert client.post(f"/api/activations/{in_progress}/pull", headers=login("oficina")).status_code == 400
    assert client.post(f"/api/activations/{today_row}/pull", headers=login("oficina")).status_code == 400


def test_cascade_never_puts_into_today_respects_order_date_and_keeps_in_progress(client, db, login):
    db.set_limit(2)
    # Hoje (sexta) tem vaga sobrando, mas a cascata nunca coloca moto em hoje.
    db.insert(TODAY)
    to_cancel = db.insert(MON_07)
    db.insert(MON_07)
    in_progress = db.insert(TUE_08, status="Em andamento")
    order_date_08 = db.insert(TUE_08, order_date=TUE_08)
    movable = db.insert(WED_09)

    response = client.post(f"/api/activations/{to_cancel}/cancel", headers=login("vendedor"))
    assert response.status_code == 200, response.text

    assert db.row(in_progress)["activation_date"] == TUE_08
    assert db.row(order_date_08)["activation_date"] == TUE_08
    assert db.row(movable)["activation_date"] == MON_07
    assert db.occupied(TODAY) == 1


def test_cascade_skips_weekend(client, db, login, frozen_now):
    frozen_now["now"] = datetime(2026, 12, 3, 9, 0)  # quinta
    db.set_limit(1)
    friday = db.insert("2026-12-04")
    monday = db.insert(MON_07)
    tuesday = db.insert(TUE_08)

    response = client.post(f"/api/activations/{friday}/cancel", headers=login("vendedor"))
    assert response.status_code == 200, response.text

    assert db.row(monday)["activation_date"] == "2026-12-04"
    assert db.row(tuesday)["activation_date"] == MON_07
    assert db.occupied("2026-12-03") == 0
    assert db.occupied("2026-12-05") == 0
    assert db.occupied("2026-12-06") == 0


def test_extra_does_not_reduce_today_slots_for_new_registrations(client, db, login):
    db.set_limit(1)
    future = db.insert(MON_07)
    assert client.post(f"/api/activations/{future}/pull", headers=login("oficina")).status_code == 200

    preview = client.get(f"/api/activations/schedule-preview?order_date={TODAY}", headers=login("vendedor"))
    assert preview.status_code == 200
    assert preview.json()["activation_date"] == TODAY


def test_delete_future_activation_triggers_cascade(client, db, login):
    db.set_limit(1)
    first = db.insert(MON_07)
    second = db.insert(TUE_08)
    response = client.delete(f"/api/activations/{first}", headers=login("admin"))
    assert response.status_code == 204
    assert db.row(second)["activation_date"] == MON_07


def test_increasing_limit_triggers_cascade(client, db, login):
    db.set_limit(2)
    db.fill(MON_07, 2)
    db.fill(TUE_08, 2)
    db.fill(WED_09, 2)
    payload = {
        "public_url": "http://localhost:1234",
        "company_name": "Oficina",
        "auto_refresh_seconds": 15,
        "daily_activation_limit": 3,
    }
    response = client.put("/api/admin/settings", json=payload, headers=login("admin"))
    assert response.status_code == 200, response.text
    # 07 recebe 1 do 08; o 08 então recebe 2 do 09.
    assert response.json()["schedule_adjusted_count"] == 3
    assert db.occupied(MON_07) == 3
    assert db.occupied(TUE_08) == 3
    assert db.occupied(WED_09) == 0


def test_decreasing_limit_still_reschedules(client, db, login):
    db.set_limit(3)
    rows = db.fill(MON_07, 3)
    payload = {
        "public_url": "http://localhost:1234",
        "company_name": "Oficina",
        "auto_refresh_seconds": 15,
        "daily_activation_limit": 2,
    }
    response = client.put("/api/admin/settings", json=payload, headers=login("admin"))
    assert response.status_code == 200, response.text
    assert db.occupied(MON_07) == 2
    assert db.row(rows[2])["activation_date"] == TUE_08


def test_capacity_endpoint_reports_extras_and_over_limit(client, db, login):
    db.set_limit(2)
    db.fill(MON_07, 2)
    db.insert(MON_07, is_extra=1)
    response = client.get(
        f"/api/activations/capacity?start_date={MON_07}&end_date={MON_07}",
        headers=login("vendedor"),
    )
    assert response.status_code == 200, response.text
    day = response.json()[0]
    assert day == {
        "date": MON_07,
        "limit": 2,
        "occupied": 2,
        "extras": 1,
        "available": 0,
        "over_limit": True,
    }


# --- Finalizar antes do dia ----------------------------------------------------


def _finish(client, login, activation_id, profile="oficina"):
    return client.patch(
        f"/api/activations/{activation_id}/status",
        json={"status": "Finalizado", "mechanic_responsible_name": "JOAO"},
        headers=login(profile),
    )


def test_finishing_before_scheduled_day_frees_slot_and_cascades(client, db, login):
    db.set_limit(2)
    day07 = db.fill(MON_07, 2)
    day08 = db.fill(TUE_08, 2)

    response = _finish(client, login, day07[0])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "Finalizado"
    assert body["activation_date"] == TODAY
    assert body["original_activation_date"] == MON_07
    assert body["is_extra"] is True

    assert db.row(day08[0])["activation_date"] == MON_07
    assert db.occupied(MON_07) == 2
    assert db.occupied(TUE_08) == 1
    logs = db.audit("activation_moved_up_by_cascade")
    assert [log["entity_id"] for log in logs] == [day08[0]]
    assert "finalizada em 04/12 (era 07/12)" in logs[0]["details"]


def test_finishing_in_progress_early_also_cascades(client, db, login):
    db.set_limit(1)
    started = db.insert(MON_07, status="Em andamento")
    waiting = db.insert(TUE_08)
    assert _finish(client, login, started).status_code == 200
    assert db.row(waiting)["activation_date"] == MON_07


def test_starting_before_scheduled_day_pulls_once(client, db, login):
    db.set_limit(1)
    target = db.insert(MON_07)
    first_waiting = db.insert(TUE_08)
    second_waiting = db.insert(WED_09)

    response = client.patch(
        f"/api/activations/{target}/status",
        json={"status": "Em andamento", "mechanic_responsible_name": "JOAO"},
        headers=login("oficina"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["activation_date"] == TODAY
    assert response.json()["original_activation_date"] == MON_07
    assert db.row(first_waiting)["activation_date"] == MON_07
    assert db.row(second_waiting)["activation_date"] == TUE_08
    assert "iniciada em 04/12 (era 07/12)" in db.audit("activation_moved_up_by_cascade")[0]["details"]

    # Finalizar depois não cascateia de novo: ela já está em hoje.
    assert _finish(client, login, target).status_code == 200
    assert len(db.audit("activation_moved_up_by_cascade")) == 2
    assert db.row(second_waiting)["activation_date"] == TUE_08


def test_finishing_on_scheduled_day_or_extra_does_not_cascade(client, db, login):
    db.set_limit(1)
    today_row = db.insert(TODAY)
    extra = db.insert(MON_07, is_extra=1)
    waiting = db.insert(TUE_08)
    assert _finish(client, login, today_row).status_code == 200
    assert _finish(client, login, extra).status_code == 200
    assert db.row(today_row)["activation_date"] == TODAY
    assert db.row(extra)["activation_date"] == MON_07
    assert db.row(waiting)["activation_date"] == TUE_08
    assert db.audit("activation_moved_up_by_cascade") == []


def test_admin_edit_to_finished_before_day_cascades(client, db, login):
    db.set_limit(1)
    target = db.insert(MON_07)
    waiting = db.insert(TUE_08)
    response = client.put(f"/api/activations/{target}", json={"status": "Finalizado"}, headers=login("admin"))
    assert response.status_code == 200, response.text
    assert db.row(target)["activation_date"] == TODAY
    assert db.row(waiting)["activation_date"] == MON_07


# --- Devolver ----------------------------------------------------------------


def _pull_scenario(client, db, login):
    db.set_limit(2)
    day07 = db.fill(MON_07, 2)
    day08 = db.fill(TUE_08, 2)
    response = client.post(f"/api/activations/{day07[0]}/pull", headers=login("oficina"))
    assert response.status_code == 200, response.text
    return day07[0], day08[0]


def test_only_admin_can_return(client, db, login):
    pulled, _ = _pull_scenario(client, db, login)
    for profile in ("oficina", "vendedor"):
        response = client.post(f"/api/activations/{pulled}/return", json={}, headers=login(profile))
        assert response.status_code == 403
    # Oficina só cria o pedido.
    response = client.post(
        f"/api/activations/{pulled}/return-request",
        json={"reason": "faltou peça"},
        headers=login("oficina"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDENTE"
    assert db.row(pulled)["activation_date"] == TODAY
    assert len(db.audit("return_requested")) == 1


def test_return_request_requires_reason(client, db, login):
    pulled, _ = _pull_scenario(client, db, login)
    response = client.post(
        f"/api/activations/{pulled}/return-request",
        json={"reason": "  "},
        headers=login("oficina"),
    )
    assert response.status_code == 422


def test_admin_approves_return_without_undoing_cascade(client, db, login):
    pulled, moved_down = _pull_scenario(client, db, login)
    assert db.row(moved_down)["activation_date"] == MON_07

    client.post(f"/api/activations/{pulled}/return-request", json={"reason": "faltou peça"}, headers=login("oficina"))
    pending = client.get("/api/admin/return-requests", headers=login("admin")).json()
    assert pending["pending_count"] == 1
    assert pending["pending"][0]["reason"] == "faltou peça"
    assert pending["pending"][0]["requested_by"] == "oficina"
    assert [row["id"] for row in pending["pulled_today_open"]] == [pulled]

    response = client.post(f"/api/activations/{pulled}/return", json={}, headers=login("admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["activation_date"] == MON_07
    assert body["is_extra"] is True

    # Cascata não é desfeita: a moto que desceu continua no 07, que fica acima do limite.
    assert db.row(moved_down)["activation_date"] == MON_07
    capacity = client.get(
        f"/api/activations/capacity?start_date={MON_07}&end_date={MON_07}", headers=login("admin")
    ).json()[0]
    assert capacity["occupied"] == 2 and capacity["extras"] == 1 and capacity["over_limit"] is True

    logs = db.audit("activation_returned")
    assert len(logs) == 1 and logs[0]["performed_by_login"] == "admin"
    after = client.get("/api/admin/return-requests", headers=login("admin")).json()
    assert after["pending_count"] == 0


def test_admin_can_return_directly_without_request(client, db, login):
    pulled, _ = _pull_scenario(client, db, login)
    response = client.post(f"/api/activations/{pulled}/return", json={}, headers=login("admin"))
    assert response.status_code == 200, response.text
    assert response.json()["activation_date"] == MON_07


def test_return_blocked_when_finished(client, db, login):
    pulled, _ = _pull_scenario(client, db, login)
    client.post(f"/api/activations/{pulled}/return-request", json={"reason": "faltou peça"}, headers=login("oficina"))
    finish = client.patch(
        f"/api/activations/{pulled}/status",
        json={"status": "Finalizado", "mechanic_responsible_name": "JOAO"},
        headers=login("oficina"),
    )
    assert finish.status_code == 200, finish.text

    response = client.post(f"/api/activations/{pulled}/return", json={}, headers=login("admin"))
    assert response.status_code == 400
    assert db.row(pulled)["activation_date"] == TODAY
    with db.connect() as connection:
        request_row = connection.execute("SELECT * FROM return_requests").fetchone()
    assert request_row["status"] == "RECUSADA"


def test_return_blocked_when_original_date_no_longer_future(client, db, login, frozen_now):
    pulled, _ = _pull_scenario(client, db, login)
    frozen_now["now"] = datetime(2026, 12, 7, 9, 0)
    response = client.post(f"/api/activations/{pulled}/return", json={}, headers=login("admin"))
    assert response.status_code == 400
    assert db.row(pulled)["activation_date"] == TODAY


def test_admin_rejects_return(client, db, login):
    pulled, _ = _pull_scenario(client, db, login)
    client.post(f"/api/activations/{pulled}/return-request", json={"reason": "faltou peça"}, headers=login("oficina"))
    assert client.post(
        f"/api/activations/{pulled}/return-reject", json={"reason": "dá tempo"}, headers=login("oficina")
    ).status_code == 403

    response = client.post(f"/api/activations/{pulled}/return-reject", json={"reason": "dá tempo"}, headers=login("admin"))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "RECUSADA"
    assert db.row(pulled)["activation_date"] == TODAY
    logs = db.audit("return_rejected")
    assert len(logs) == 1 and "dá tempo" in logs[0]["details"]


# --- Outros ------------------------------------------------------------------


def test_finished_at_is_set_and_cleared(client, db, login):
    target = db.insert(TODAY)
    headers = login("oficina")
    client.patch(
        f"/api/activations/{target}/status",
        json={"status": "Finalizado", "mechanic_responsible_name": "JOAO"},
        headers=headers,
    )
    assert db.row(target)["finished_at"] is not None
    client.patch(
        f"/api/activations/{target}/status",
        json={"status": "Pendente", "mechanic_responsible_name": "JOAO"},
        headers=headers,
    )
    assert db.row(target)["finished_at"] is None


def test_concurrent_registrations_do_not_exceed_limit(client, db):
    db.set_limit(1)
    user = CurrentUser(id=2, name="Vendedor", username="vendedor", profile="VENDEDOR", active=True, must_change_password=False)
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def register(index: int) -> None:
        payload = ActivationCreate(
            motorcycle_model="CG 160",
            chassis=f"AB{index:06d}",
            order_date=date(2026, 12, 4),
            seller_responsible_name="VENDEDOR TESTE",
            activation_date=date(2026, 12, 4),
            activation_time="17:00",
            client_name=f"CLIENTE {index}",
            client_cpf="12345678901",
        )
        try:
            barrier.wait()
            create_activation(payload, user)
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=register, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    with db.connect() as connection:
        rows = connection.execute(
            """
            SELECT activation_date, COUNT(*) AS total FROM activations
            WHERE deleted_at IS NULL AND status <> 'Cancelado' AND is_extra = 0
            GROUP BY activation_date
            """
        ).fetchall()
    assert len(rows) == 6
    assert all(row["total"] == 1 for row in rows)
