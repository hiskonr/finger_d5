import math
import os
import sqlite3
from datetime import datetime, timezone
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

ph = PasswordHasher()

D5_BRANCH = {
    "name": "D5",
    "latitude": 29.9563286,
    "longitude": 31.450565,
    "radius_meters": 195.0,
}

INITIAL_EMPLOYEES = [
    {"name": "Hanafy", "email": "hanafy.fufa@gmail.com", "password": "hanaSy1935"},
    {"name": "Mohand", "email": "mohand.fufa@gmail.com", "password": "mohand0821"},
    {"name": "Hamo", "email": "hamo.fufa@gmail.com", "password": "hamo1722"},
]


def get_db_path() -> str:
    return os.environ.get("DATABASE_PATH", "dawam.db")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def hash_password(password: str) -> str:
    return ph.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return ph.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def haversine_distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the great-circle distance in meters between two GPS coordinates."""
    r = 6371000.0  # Earth radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return r * c


def init_db() -> None:
    """Initialize database schema and seed initial D5 branch, admin, and 3 employees."""
    conn = get_connection()
    try:
        cur = conn.cursor()

        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS branches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                radius_meters REAL NOT NULL DEFAULT 100.0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('ADMIN', 'EMPLOYEE')),
                branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL,
                must_change_password INTEGER NOT NULL DEFAULT 0,
                face_consent INTEGER NOT NULL DEFAULT 0,
                face_consent_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                credential_id TEXT NOT NULL UNIQUE,
                public_key TEXT NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS attendance_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                branch_id INTEGER NOT NULL REFERENCES branches(id) ON DELETE CASCADE,
                date_str TEXT NOT NULL,
                check_in_at TEXT,
                check_out_at TEXT,
                check_in_lat REAL,
                check_in_lon REAL,
                check_in_distance REAL,
                check_out_lat REAL,
                check_out_lon REAL,
                check_out_distance REAL,
                method TEXT NOT NULL DEFAULT 'WebAuthn',
                status TEXT NOT NULL DEFAULT 'في الموعد',
                shift TEXT NOT NULL DEFAULT 'مور'
            );

            CREATE TABLE IF NOT EXISTS kpi_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                date_str TEXT NOT NULL,
                shift TEXT NOT NULL CHECK(shift IN ('مور', 'بتوين', 'نايت')),
                customers_count INTEGER NOT NULL DEFAULT 0,
                invoices_count INTEGER NOT NULL DEFAULT 0,
                named_fofa_count INTEGER NOT NULL DEFAULT 0,
                unnamed_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS stock_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                date_str TEXT NOT NULL,
                shift TEXT NOT NULL CHECK(shift IN ('مور', 'بتوين', 'نايت')),
                notes TEXT NOT NULL DEFAULT '',
                received_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS shift_departures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                date_str TEXT NOT NULL,
                shift TEXT NOT NULL CHECK(shift IN ('مور', 'بتوين', 'نايت')),
                departed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                reason TEXT NOT NULL,
                amount TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        # Migrate existing attendance_records if shift column is missing
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(attendance_records)").fetchall()]
        if "shift" not in cols:
            cur.execute("ALTER TABLE attendance_records ADD COLUMN shift TEXT NOT NULL DEFAULT 'مور'")

        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. Seed system settings (biometric optional by default for instant check-in)
        cur.execute(
            "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('biometric_enabled', '0')"
        )

        # 2. Seed initial branch D5
        cur.execute("SELECT id FROM branches WHERE name = ?", (D5_BRANCH["name"],))
        branch_row = cur.fetchone()
        if branch_row is None:
            cur.execute(
                """
                INSERT INTO branches (name, latitude, longitude, radius_meters, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    D5_BRANCH["name"],
                    D5_BRANCH["latitude"],
                    D5_BRANCH["longitude"],
                    D5_BRANCH["radius_meters"],
                    now_iso,
                ),
            )
            d5_id = cur.lastrowid
        else:
            d5_id = branch_row["id"]
            cur.execute(
                "UPDATE branches SET latitude = ?, longitude = ?, radius_meters = ? WHERE id = ?",
                (D5_BRANCH["latitude"], D5_BRANCH["longitude"], D5_BRANCH["radius_meters"], d5_id),
            )

        # 3. Seed initial ADMIN account from environment variables (no duplicates)
        admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        admin_password = os.environ.get("ADMIN_INITIAL_PASSWORD", "")
        if admin_email and admin_password:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = ?", (admin_email,))
            if cur.fetchone() is None:
                cur.execute(
                    """
                    INSERT INTO users (name, email, password_hash, role, branch_id, must_change_password, created_at)
                    VALUES (?, ?, ?, 'ADMIN', NULL, 1, ?)
                    """,
                    ("مدير النظام", admin_email, hash_password(admin_password), now_iso),
                )

        # 4. Seed initial 3 employees assigned to D5
        for emp in INITIAL_EMPLOYEES:
            cur.execute(
                "SELECT id FROM users WHERE LOWER(name) = ? AND role = 'EMPLOYEE'",
                (emp["name"].lower(),),
            )
            existing_emp = cur.fetchone()
            pw_hash = hash_password(emp["password"])
            if existing_emp is None:
                cur.execute(
                    """
                    INSERT INTO users (name, email, password_hash, role, branch_id, must_change_password, created_at)
                    VALUES (?, ?, ?, 'EMPLOYEE', ?, 0, ?)
                    """,
                    (
                        emp["name"],
                        emp["email"].lower(),
                        pw_hash,
                        d5_id,
                        now_iso,
                    ),
                )
            else:
                cur.execute(
                    "UPDATE users SET email = ?, password_hash = ? WHERE id = ?",
                    (emp["email"].lower(), pw_hash, existing_emp["id"]),
                )

        conn.commit()
    finally:
        conn.close()
