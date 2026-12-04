from __future__ import annotations

import itertools
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from backend.app import clock, database  # noqa: E402
from backend.app.main import app  # noqa: E402

# Sexta-feira, 04/12/2026, antes do corte das 10:30.
FIXED_NOW = datetime(2026, 12, 4, 9, 0)

PASSWORDS = {
    "admin": "admin123",
    "vendedor": "vendedor123",
    "oficina": "oficina123",
}


@pytest.fixture
def frozen_now(monkeypatch):
    holder = {"now": FIXED_NOW}
    monkeypatch.setattr(clock, "now", lambda: holder["now"])
    return holder


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "activations-test.db"
    monkeypatch.setattr(database, "DATABASE_PATH", path)
    database.init_db()
    return path


@pytest.fixture
def client(db_path, frozen_now):
    with TestClient(app) as test_client:
        yield test_client


class Db:
    """Acesso direto ao banco temporário para montar cenários e conferir resultados."""

    def __init__(self, path: Path):
        self.path = path
        self._sequence = itertools.count(1)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def set_limit(self, limit: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE system_settings SET value = ? WHERE key = 'daily_activation_limit'",
                (str(limit),),
            )

    def insert(
        self,
        activation_date: str,
        *,
        status: str = "Pendente",
        order_date: str | None = None,
        is_extra: int = 0,
    ) -> int:
        number = next(self._sequence)
        created_at = (datetime(2026, 11, 1, 8, 0) + timedelta(minutes=number)).isoformat(timespec="seconds")
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO activations (
                    motorcycle_model, chassis, order_date, seller, activation_date, activation_time,
                    client_name, client_cpf, notes, mechanic_notes, status, created_at, updated_at,
                    created_by, last_changed_by, is_extra
                )
                VALUES (?, ?, ?, 'VENDEDOR TESTE', ?, '17:00', ?, '12345678901', '', '', ?, ?, ?, 'teste', 'teste', ?)
                """,
                (
                    f"MOTO {number}",
                    f"TR{number:06d}",
                    order_date,
                    activation_date,
                    f"CLIENTE {number}",
                    status,
                    created_at,
                    created_at,
                    is_extra,
                ),
            )
            return int(cursor.lastrowid)

    def fill(self, activation_date: str, count: int, **kwargs) -> list[int]:
        return [self.insert(activation_date, **kwargs) for _ in range(count)]

    def row(self, activation_id: int) -> sqlite3.Row:
        with self.connect() as connection:
            return connection.execute("SELECT * FROM activations WHERE id = ?", (activation_id,)).fetchone()

    def occupied(self, activation_date: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM activations
                WHERE deleted_at IS NULL AND status <> 'Cancelado' AND is_extra = 0 AND activation_date = ?
                """,
                (activation_date,),
            ).fetchone()
        return int(row["total"])

    def audit(self, action: str) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM audit_logs WHERE action = ? ORDER BY id",
                (action,),
            ).fetchall()


@pytest.fixture
def db(db_path) -> Db:
    return Db(db_path)


@pytest.fixture
def login(client):
    cache: dict[str, dict[str, str]] = {}

    def _login(username: str) -> dict[str, str]:
        if username not in cache:
            response = client.post(
                "/api/auth/login",
                json={"username": username, "password": PASSWORDS[username]},
            )
            assert response.status_code == 200, response.text
            cache[username] = {"Authorization": f"Bearer {response.json()['token']}"}
        return cache[username]

    return _login


def iso(day: date) -> str:
    return day.isoformat()
