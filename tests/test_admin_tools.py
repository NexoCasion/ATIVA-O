from __future__ import annotations

import sqlite3

from backend.app.routes import admin as admin_routes

MON_07 = "2026-12-07"


def test_backup_uses_sqlite_backup_and_is_listed(client, db, login, tmp_path, monkeypatch):
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(admin_routes, "BACKUP_DIR", backup_dir)
    db.insert(MON_07)

    response = client.post("/api/admin/backup", headers=login("admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["file_name"].startswith("activations-backup-")
    assert body["size_bytes"] > 0

    copy = sqlite3.connect(backup_dir / body["file_name"])
    assert copy.execute("SELECT COUNT(*) FROM activations").fetchone()[0] == 1
    copy.close()

    listed = client.get("/api/admin/backups", headers=login("admin"))
    assert listed.status_code == 200
    assert [item["file_name"] for item in listed.json()] == [body["file_name"]]
    assert client.get("/api/admin/backups", headers=login("oficina")).status_code == 403


def test_export_includes_pull_and_cascade_columns(client, db, login):
    db.set_limit(1)
    pulled = db.insert(MON_07)
    moved = db.insert("2026-12-08")
    client.post(f"/api/activations/{pulled}/pull", headers=login("oficina"))

    response = client.get("/api/export", headers=login("admin"))
    assert response.status_code == 200
    lines = response.text.strip().splitlines()
    header = lines[0].split(";")
    assert header[-4:] == ["Finalizado Em", "Extra", "Puxada De", "Adiantada De"]
    rows = {line.split(";")[0]: line.split(";") for line in lines[1:]}
    assert rows[str(pulled)][-3:] == ["Sim", MON_07, ""]
    assert rows[str(moved)][-3:] == ["Nao", "", "2026-12-08"]
