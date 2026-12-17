import os
import tempfile
from datetime import datetime, timezone
import pytest

from app import create_app
from db import D5_BRANCH, get_connection, init_db


@pytest.fixture
def client(monkeypatch):
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(db_fd)
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("ADMIN_EMAIL", "hanafyalhzyn@gmail.com")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "enginer.hanafy1234")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")

    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c

    if os.path.exists(db_path):
        os.remove(db_path)


def test_initial_seeding_and_no_duplicates(client):
    # Re-run init_db() to ensure no duplicate admin or employees
    init_db()
    conn = get_connection()
    try:
        branches = conn.execute("SELECT * FROM branches").fetchall()
        assert len(branches) == 1
        assert branches[0]["name"] == "D5"
        assert branches[0]["latitude"] == D5_BRANCH["latitude"]
        assert branches[0]["longitude"] == D5_BRANCH["longitude"]
        assert branches[0]["radius_meters"] == 300.0

        admins = conn.execute("SELECT * FROM users WHERE role = 'ADMIN'").fetchall()
        assert len(admins) == 1
        assert admins[0]["email"] == "hanafyalhzyn@gmail.com"
        assert admins[0]["password_hash"].startswith("$argon2id$")
        assert admins[0]["must_change_password"] == 1

        emps = conn.execute("SELECT * FROM users WHERE role = 'EMPLOYEE' ORDER BY id").fetchall()
        assert [e["name"] for e in emps] == ["Hanafy", "Mohand", "Hamo"]
        assert all(e["branch_id"] == branches[0]["id"] for e in emps)
    finally:
        conn.close()


def test_admin_login_and_forced_password_change(client):
    res = client.post(
        "/login",
        json={"email": "hanafyalhzyn@gmail.com", "password": "enginer.hanafy1234"},
    )
    assert res.status_code == 200
    assert res.get_json()["must_change_password"] is True

    # Blocked from admin API until password changed
    res = client.get("/api/branches")
    assert res.status_code == 403

    # Change password
    res = client.post("/api/change-password", json={"new_password": "NewStrongPassword123!"})
    assert res.status_code == 200

    # Now admin APIs work
    res = client.get("/api/branches")
    assert res.status_code == 200
    assert len(res.get_json()) == 1


def test_employee_permissions_and_gps_webauthn_attendance(client):
    # Login as Hanafy
    res = client.post("/login", json={"email": "hanafy.fufa@gmail.com", "password": "hanaSy1935"})
    assert res.status_code == 200
    assert res.get_json()["role"] == "EMPLOYEE"

    # Employee cannot access admin endpoints
    assert client.post("/api/branches", json={"name": "B2", "latitude": 30, "longitude": 31}).status_code == 403
    assert client.get("/api/reports/export").status_code == 403
    assert client.post("/api/settings/biometric", json={"enabled": False}).status_code == 403

    # WebAuthn registration options available
    reg_opt = client.post("/api/webauthn/register/options")
    assert reg_opt.status_code == 200
    assert "challenge" in reg_opt.get_json()

    # Attendance fails without WebAuthn verification
    res = client.post(
        "/api/attendance/check-in",
        json={"latitude": D5_BRANCH["latitude"], "longitude": D5_BRANCH["longitude"]},
    )
    assert res.status_code == 403

    # Simulate verified WebAuthn session
    with client.session_transaction() as sess:
        sess["webauthn_verified_at"] = datetime.now(timezone.utc).isoformat()

    # Outside 300m radius (~1km away) -> rejected
    res = client.post(
        "/api/attendance/check-in",
        json={"latitude": 29.9663286, "longitude": 31.450565},
    )
    assert res.status_code == 400
    assert res.get_json()["distance_meters"] > 300.0

    # Inside 100m radius (exact D5 coordinates) -> accepted
    res = client.post(
        "/api/attendance/check-in",
        json={"latitude": D5_BRANCH["latitude"], "longitude": D5_BRANCH["longitude"]},
    )
    assert res.status_code == 200
    assert res.get_json()["distance_meters"] < 1.0

    # Departure (check-out) with WebAuthn
    with client.session_transaction() as sess:
        sess["webauthn_verified_at"] = datetime.now(timezone.utc).isoformat()

    res = client.post(
        "/api/attendance/check-out",
        json={"latitude": D5_BRANCH["latitude"], "longitude": D5_BRANCH["longitude"]},
    )
    assert res.status_code == 200
    assert "check_out_at" in res.get_json()


def test_admin_excel_export_and_branch_management(client):
    client.post("/login", json={"email": "hanafyalhzyn@gmail.com", "password": "enginer.hanafy1234"})
    client.post("/api/change-password", json={"new_password": "NewStrongPassword123!"})

    # Export Excel
    res = client.get("/api/reports/export")
    assert res.status_code == 200
    assert "spreadsheetml" in res.content_type

    # Add and delete branch
    res = client.post(
        "/api/branches",
        json={"name": "Branch-2", "latitude": 30.05, "longitude": 31.23, "radius_meters": 150},
    )
    assert res.status_code == 201
    branch_id = res.get_json()["id"]
    assert client.delete(f"/api/branches/{branch_id}").status_code == 200
