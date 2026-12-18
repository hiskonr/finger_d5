import base64
import io
import json
import os
from datetime import datetime, timezone, timedelta
from functools import wraps

from dotenv import load_dotenv
from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from openpyxl import Workbook
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    UserVerificationRequirement,
)

from db import (
    get_connection,
    hash_password,
    haversine_distance_meters,
    init_db,
    verify_password,
)

load_dotenv()

CAIRO_TZ = timezone(timedelta(hours=2))


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")
    app.config["RP_ID"] = os.environ.get("RP_ID", "localhost")
    app.config["RP_NAME"] = os.environ.get("RP_NAME", "Dawam Attendance")
    app.config["ORIGIN"] = os.environ.get("ORIGIN", "http://localhost:5000")

    init_db()

    @app.before_request
    def load_logged_in_user():
        user_id = session.get("user_id")
        if user_id is None:
            g.user = None
            return
        conn = get_connection()
        try:
            g.user = conn.execute(
                """
                SELECT u.id, u.name, u.email, u.role, u.branch_id,
                       u.must_change_password, u.face_consent,
                       b.name AS branch_name, b.latitude AS branch_lat,
                       b.longitude AS branch_lon, b.radius_meters AS branch_radius
                FROM users u
                LEFT JOIN branches b ON u.branch_id = b.id
                WHERE u.id = ?
                """,
                (user_id,),
            ).fetchone()
        finally:
            conn.close()

    def login_required(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if g.user is None:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Authentication required"}), 401
                return redirect(url_for("login_page"))
            if (
                g.user["must_change_password"]
                and request.endpoint not in ("change_password_page", "api_change_password", "logout")
            ):
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Password change required"}), 403
                return redirect(url_for("change_password_page"))
            return f(*args, **kwargs)

        return decorated

    def admin_required(f):
        @wraps(f)
        @login_required
        def decorated(*args, **kwargs):
            if g.user["role"] != "ADMIN":
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Administrator privileges required"}), 403
                return redirect(url_for("employee_portal"))
            return f(*args, **kwargs)

        return decorated

    # ── Auth Pages & API ────────────────────────────────────────────────

    @app.route("/")
    def index():
        if g.user is None:
            return redirect(url_for("login_page"))
        if g.user["must_change_password"]:
            return redirect(url_for("change_password_page"))
        if g.user["role"] == "ADMIN":
            return redirect(url_for("admin_dashboard"))
        return redirect(url_for("employee_portal"))

    @app.route("/login", methods=["GET", "POST"])
    def login_page():
        if request.method == "GET":
            return render_template("login.html")

        data = request.get_json(silent=True) or request.form
        identifier = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""

        conn = get_connection()
        try:
            user = conn.execute(
                "SELECT * FROM users WHERE LOWER(email) = ? OR LOWER(name) = ?",
                (identifier, identifier),
            ).fetchone()
        finally:
            conn.close()

        if user is None or not verify_password(user["password_hash"], password):
            if request.is_json:
                return jsonify({"error": "بيانات الدخول غير صحيحة"}), 401
            return render_template("login.html", error="بيانات الدخول غير صحيحة"), 401

        session.clear()
        session["user_id"] = user["id"]

        if request.is_json:
            return jsonify(
                {
                    "ok": True,
                    "role": user["role"],
                    "must_change_password": bool(user["must_change_password"]),
                }
            )
        if user["must_change_password"]:
            return redirect(url_for("change_password_page"))
        return redirect(url_for("admin_dashboard" if user["role"] == "ADMIN" else "employee_portal"))

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        session.clear()
        return redirect(url_for("login_page"))

    @app.route("/change-password", methods=["GET"])
    @login_required
    def change_password_page():
        return render_template("change_password.html", forced=bool(g.user["must_change_password"]))

    @app.route("/api/change-password", methods=["POST"])
    @login_required
    def api_change_password():
        data = request.get_json(silent=True) or {}
        new_password = data.get("new_password") or ""
        if len(new_password) < 8:
            return jsonify({"error": "كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل"}), 400

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (hash_password(new_password), g.user["id"]),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True})

    # ── Admin Pages ─────────────────────────────────────────────────────

    @app.route("/admin")
    @admin_required
    def admin_dashboard():
        conn = get_connection()
        try:
            today_str = datetime.now(CAIRO_TZ).strftime("%Y-%m-%d")
            total_employees = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'EMPLOYEE'"
            ).fetchone()[0]
            present_today = conn.execute(
                "SELECT COUNT(DISTINCT user_id) FROM attendance_records WHERE date_str = ? AND check_in_at IS NOT NULL",
                (today_str,),
            ).fetchone()[0]
            late_today = conn.execute(
                "SELECT COUNT(*) FROM attendance_records WHERE date_str = ? AND status = 'متأخر'",
                (today_str,),
            ).fetchone()[0]
            recent_records = conn.execute(
                """
                SELECT a.*, u.name AS employee_name, b.name AS branch_name
                FROM attendance_records a
                JOIN users u ON a.user_id = u.id
                JOIN branches b ON a.branch_id = b.id
                ORDER BY a.id DESC LIMIT 10
                """
            ).fetchall()
            branches = conn.execute("SELECT * FROM branches ORDER BY id").fetchall()
            employees = conn.execute(
                """
                SELECT u.id, u.name, u.email, u.role, u.branch_id, u.face_consent, b.name AS branch_name
                FROM users u
                LEFT JOIN branches b ON u.branch_id = b.id
                WHERE u.role = 'EMPLOYEE'
                ORDER BY u.id
                """
            ).fetchall()
            bio_setting = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'biometric_enabled'"
            ).fetchone()
            biometric_enabled = bio_setting["value"] == "1" if bio_setting else True
            kpi_records = conn.execute(
                """
                SELECT k.*, u.name AS employee_name, a.check_in_at
                FROM kpi_records k
                JOIN users u ON k.user_id = u.id
                LEFT JOIN attendance_records a ON a.user_id = k.user_id AND a.date_str = k.date_str
                ORDER BY k.id DESC LIMIT 100
                """
            ).fetchall()
            stock_records = conn.execute(
                """
                SELECT s.*, u.name AS employee_name
                FROM stock_records s
                JOIN users u ON s.user_id = u.id
                ORDER BY s.id DESC LIMIT 100
                """
            ).fetchall()

            now_cairo = datetime.now(CAIRO_TZ)
            is_end_of_day = (now_cairo.hour == 23 and now_cairo.minute >= 59)
            missing_records = []
            if is_end_of_day:
                for emp in employees:
                    att_row = conn.execute(
                        "SELECT check_in_at, check_out_at FROM attendance_records WHERE user_id = ? AND date_str = ? ORDER BY id DESC LIMIT 1",
                        (emp["id"], today_str),
                    ).fetchone()
                    dep_row = conn.execute(
                        "SELECT id FROM shift_departures WHERE user_id = ? AND date_str = ? LIMIT 1",
                        (emp["id"], today_str),
                    ).fetchone()
                    kpi_row = conn.execute(
                        "SELECT id FROM kpi_records WHERE user_id = ? AND date_str = ? LIMIT 1",
                        (emp["id"], today_str),
                    ).fetchone()

                    m_in = not (att_row and att_row["check_in_at"])
                    m_out = not ((att_row and att_row["check_out_at"]) or dep_row)
                    m_kpi = not kpi_row
                    if m_in or m_out or m_kpi:
                        missing_records.append(
                            {
                                "date_str": today_str,
                                "name": emp["name"],
                                "email": emp["email"],
                                "missing_checkin": m_in,
                                "missing_checkout": m_out,
                                "missing_kpi": m_kpi,
                            }
                        )
        finally:
            conn.close()

        return render_template(
            "admin_dashboard.html",
            total_employees=total_employees,
            present_today=present_today,
            late_today=late_today,
            recent_records=recent_records,
            branches=branches,
            employees=employees,
            biometric_enabled=biometric_enabled,
            kpi_records=kpi_records,
            stock_records=stock_records,
            missing_records=missing_records,
        )

    # ── Admin API: Branches, Employees, Settings, Excel ─────────────────

    @app.route("/api/branches", methods=["GET"])
    @admin_required
    def api_list_branches():
        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM branches ORDER BY id").fetchall()
            return jsonify([dict(r) for r in rows])
        finally:
            conn.close()

    @app.route("/api/branches", methods=["POST"])
    @admin_required
    def api_create_branch():
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        try:
            lat = float(data["latitude"])
            lon = float(data["longitude"])
            radius = float(data.get("radius_meters", 100.0))
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "بيانات الموقع غير صالحة"}), 400

        if not name:
            return jsonify({"error": "اسم الفرع مطلوب"}), 400

        conn = get_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO branches (name, latitude, longitude, radius_meters, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, lat, lon, radius, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            return jsonify({"ok": True, "id": cur.lastrowid}), 201
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
        finally:
            conn.close()

    @app.route("/api/branches/<int:branch_id>", methods=["DELETE"])
    @admin_required
    def api_delete_branch(branch_id: int):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM branches WHERE id = ?", (branch_id,))
            conn.commit()
            return jsonify({"ok": True})
        finally:
            conn.close()

    @app.route("/api/employees", methods=["GET"])
    @admin_required
    def api_list_employees():
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT u.id, u.name, u.email, u.role, u.branch_id, u.face_consent, b.name AS branch_name
                FROM users u
                LEFT JOIN branches b ON u.branch_id = b.id
                WHERE u.role = 'EMPLOYEE'
                ORDER BY u.id
                """
            ).fetchall()
            return jsonify([dict(r) for r in rows])
        finally:
            conn.close()

    @app.route("/api/employees", methods=["POST"])
    @admin_required
    def api_create_employee():
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or "employee1234"
        branch_id = data.get("branch_id")
        if not name or not email:
            return jsonify({"error": "الاسم والبريد الإلكتروني مطلوبان"}), 400

        conn = get_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO users (name, email, password_hash, role, branch_id, must_change_password, created_at)
                VALUES (?, ?, ?, 'EMPLOYEE', ?, 0, ?)
                """,
                (name, email, hash_password(password), branch_id, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            return jsonify({"ok": True, "id": cur.lastrowid}), 201
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
        finally:
            conn.close()

    @app.route("/api/employees/<int:emp_id>", methods=["DELETE"])
    @admin_required
    def api_delete_employee(emp_id: int):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM users WHERE id = ? AND role = 'EMPLOYEE'", (emp_id,))
            conn.commit()
            return jsonify({"ok": True})
        finally:
            conn.close()

    @app.route("/api/settings/biometric", methods=["POST"])
    @admin_required
    def api_toggle_biometric():
        data = request.get_json(silent=True) or {}
        enabled = bool(data.get("enabled", True))
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('biometric_enabled', ?)",
                ("1" if enabled else "0",),
            )
            conn.commit()
            return jsonify({"ok": True, "biometric_enabled": enabled})
        finally:
            conn.close()

    @app.route("/api/reports/export", methods=["GET"])
    @admin_required
    def api_export_excel():
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT a.date_str, u.name AS employee_name, b.name AS branch_name,
                       a.check_in_at, a.check_out_at, a.check_in_distance,
                       a.check_out_distance, a.method, a.status
                FROM attendance_records a
                JOIN users u ON a.user_id = u.id
                JOIN branches b ON a.branch_id = b.id
                ORDER BY a.id DESC
                """
            ).fetchall()
        finally:
            conn.close()

        wb = Workbook()
        ws = wb.active
        ws.title = "سجل الحضور"
        ws.append(
            [
                "التاريخ",
                "الموظف",
                "الفرع",
                "وقت الحضور",
                "وقت الانصراف",
                "مسافة الحضور (متر)",
                "مسافة الانصراف (متر)",
                "الطريقة",
                "الحالة",
            ]
        )
        for r in rows:
            ws.append(
                [
                    r["date_str"],
                    r["employee_name"],
                    r["branch_name"],
                    r["check_in_at"] or "",
                    r["check_out_at"] or "",
                    round(r["check_in_distance"], 2) if r["check_in_distance"] is not None else "",
                    round(r["check_out_distance"], 2) if r["check_out_distance"] is not None else "",
                    r["method"],
                    r["status"],
                ]
            )

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name="dawam_attendance_report.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/api/kpi/export", methods=["GET"])
    @admin_required
    def api_export_kpi_excel():
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT k.date_str, u.name AS employee_name, k.shift, a.check_in_at,
                       k.customers_count, k.invoices_count, k.named_fofa_count, k.unnamed_count
                FROM kpi_records k
                JOIN users u ON k.user_id = u.id
                LEFT JOIN attendance_records a ON a.user_id = k.user_id AND a.date_str = k.date_str
                ORDER BY k.id DESC
                """
            ).fetchall()
        finally:
            conn.close()

        wb = Workbook()
        ws = wb.active
        ws.title = "KPI"
        ws.append(
            [
                "Date",
                "Employee Name",
                "Footfall",
                "Orders (FUFA Only)",
                "Shift",
                "Customer Data invoice (name - phone - email nit must)",
                "customer date without name",
            ]
        )
        for r in rows:
            ws.append(
                [
                    r["date_str"],
                    r["employee_name"],
                    r["customers_count"],
                    r["invoices_count"],
                    r["shift"],
                    r["named_fofa_count"],
                    r["unnamed_count"],
                ]
            )

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name="dawam_kpi_report.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/api/missing/export", methods=["GET"])
    @admin_required
    def api_export_missing_excel():
        today_str = datetime.now(CAIRO_TZ).strftime("%Y-%m-%d")
        conn = get_connection()
        try:
            employees = conn.execute(
                "SELECT id, name, email FROM users WHERE role = 'EMPLOYEE' ORDER BY id"
            ).fetchall()
            wb = Workbook()
            ws = wb.active
            ws.title = "عدم التسجيل"
            ws.append(["Date", "Employee Name", "Email", "Missing Check-In", "Missing Check-Out", "Missing KPI"])
            for emp in employees:
                att_row = conn.execute(
                    "SELECT check_in_at, check_out_at FROM attendance_records WHERE user_id = ? AND date_str = ? ORDER BY id DESC LIMIT 1",
                    (emp["id"], today_str),
                ).fetchone()
                dep_row = conn.execute(
                    "SELECT id FROM shift_departures WHERE user_id = ? AND date_str = ? LIMIT 1",
                    (emp["id"], today_str),
                ).fetchone()
                kpi_row = conn.execute(
                    "SELECT id FROM kpi_records WHERE user_id = ? AND date_str = ? LIMIT 1",
                    (emp["id"], today_str),
                ).fetchone()
                m_in = "نعم (لم يسجل)" if not (att_row and att_row["check_in_at"]) else "لا"
                m_out = "نعم (لم يسجل)" if not ((att_row and att_row["check_out_at"]) or dep_row) else "لا"
                m_kpi = "نعم (لم يسلم)" if not kpi_row else "لا"
                ws.append([today_str, emp["name"], emp["email"], m_in, m_out, m_kpi])
        finally:
            conn.close()

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name="nexora_missing_records.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ── Employee Portal & Settings ──────────────────────────────────────

    @app.route("/employee")
    @login_required
    def employee_portal():
        conn = get_connection()
        try:
            today_str = datetime.now(CAIRO_TZ).strftime("%Y-%m-%d")
            today_record = conn.execute(
                "SELECT * FROM attendance_records WHERE user_id = ? AND date_str = ? ORDER BY id DESC LIMIT 1",
                (g.user["id"], today_str),
            ).fetchone()
            has_webauthn = (
                conn.execute(
                    "SELECT COUNT(*) FROM webauthn_credentials WHERE user_id = ?",
                    (g.user["id"],),
                ).fetchone()[0]
                > 0
            )
            bio_setting = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'biometric_enabled'"
            ).fetchone()
            biometric_enabled = bio_setting["value"] == "1" if bio_setting else True
        finally:
            conn.close()

        return render_template(
            "employee_portal.html",
            user=g.user,
            today_record=today_record,
            has_webauthn=has_webauthn,
            biometric_enabled=biometric_enabled,
        )

    @app.route("/employee/settings")
    @login_required
    def employee_settings():
        conn = get_connection()
        try:
            has_webauthn = (
                conn.execute(
                    "SELECT COUNT(*) FROM webauthn_credentials WHERE user_id = ?",
                    (g.user["id"],),
                ).fetchone()[0]
                > 0
            )
        finally:
            conn.close()
        return render_template("employee_settings.html", user=g.user, has_webauthn=has_webauthn)

    @app.route("/employee/kpi")
    @login_required
    def employee_kpi_page():
        conn = get_connection()
        try:
            today_str = datetime.now(CAIRO_TZ).strftime("%Y-%m-%d")
            my_kpis = conn.execute(
                "SELECT * FROM kpi_records WHERE user_id = ? ORDER BY id DESC LIMIT 20",
                (g.user["id"],),
            ).fetchall()
            today_att = conn.execute(
                "SELECT shift FROM attendance_records WHERE user_id = ? AND date_str = ? ORDER BY id DESC LIMIT 1",
                (g.user["id"], today_str),
            ).fetchone()
        finally:
            conn.close()
        return render_template(
            "employee_kpi.html",
            user=g.user,
            my_kpis=my_kpis,
            default_shift=today_att["shift"] if today_att else "مور",
        )

    @app.route("/employee/stock")
    @login_required
    def employee_stock_page():
        return render_template("employee_stock.html", user=g.user)

    @app.route("/employee/departure")
    @login_required
    def employee_departure_page():
        return render_template("employee_departure.html", user=g.user)

    @app.route("/employee/notifications")
    @login_required
    def employee_notifications_page():
        conn = get_connection()
        try:
            notes = conn.execute(
                "SELECT * FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 50",
                (g.user["id"],),
            ).fetchall()
        finally:
            conn.close()
        return render_template("employee_notifications.html", user=g.user, notifications=notes)

    @app.route("/api/notifications", methods=["POST"])
    @admin_required
    def api_create_notification():
        data = request.get_json(silent=True) or {}
        try:
            user_id = int(data["user_id"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Invalid employee"}), 400
        amount = (data.get("amount") or "").strip()
        reason = (data.get("reason") or "").strip()
        if not reason:
            return jsonify({"error": "Reason is required"}), 400
        now_cairo = datetime.now(CAIRO_TZ).isoformat()
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO notifications (user_id, title, reason, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, "إشعار خصم / Deduction Notice", reason, amount, now_cairo),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True}), 201

    @app.route("/api/kpi", methods=["POST"])
    @login_required
    def api_submit_kpi():
        data = request.get_json(silent=True) or {}
        shift = data.get("shift", "مور")
        if shift not in ("مور", "بتوين", "نايت"):
            return jsonify({"error": "الشفت غير صالح"}), 400
        try:
            customers = int(data.get("customers_count", 0))
            invoices = int(data.get("invoices_count", 0))
            named_fofa = int(data.get("named_fofa_count", 0))
            unnamed = int(data.get("unnamed_count", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "الأرقام غير صالحة"}), 400

        now_cairo = datetime.now(CAIRO_TZ)
        today_str = now_cairo.strftime("%Y-%m-%d")
        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT id FROM kpi_records WHERE user_id = ? AND date_str = ? AND shift = ? ORDER BY id DESC LIMIT 1",
                (g.user["id"], today_str, shift),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE kpi_records
                    SET customers_count = ?, invoices_count = ?, named_fofa_count = ?, unnamed_count = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (customers, invoices, named_fofa, unnamed, now_cairo.isoformat(), existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO kpi_records
                    (user_id, date_str, shift, customers_count, invoices_count, named_fofa_count, unnamed_count, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (g.user["id"], today_str, shift, customers, invoices, named_fofa, unnamed, now_cairo.isoformat()),
                )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True}), 201

    @app.route("/api/stock", methods=["POST"])
    @login_required
    def api_submit_stock():
        data = request.get_json(silent=True) or {}
        shift = data.get("shift", "مور")
        if shift not in ("مور", "بتوين", "نايت"):
            return jsonify({"error": "الشفت غير صالح"}), 400
        notes = (data.get("notes") or "").strip()
        now_cairo = datetime.now(CAIRO_TZ)
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO stock_records (user_id, date_str, shift, notes, received_at) VALUES (?, ?, ?, ?, ?)",
                (g.user["id"], now_cairo.strftime("%Y-%m-%d"), shift, notes, now_cairo.isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True, "received_at": now_cairo.strftime("%H:%M:%S")}), 201

    @app.route("/api/departure", methods=["POST"])
    @login_required
    def api_submit_departure():
        data = request.get_json(silent=True) or {}
        shift = data.get("shift", "مور")
        if shift not in ("مور", "بتوين", "نايت"):
            return jsonify({"error": "الشفت غير صالح"}), 400
        now_cairo = datetime.now(CAIRO_TZ)
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO shift_departures (user_id, date_str, shift, departed_at) VALUES (?, ?, ?, ?)",
                (g.user["id"], now_cairo.strftime("%Y-%m-%d"), shift, now_cairo.isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True, "departed_at": now_cairo.strftime("%H:%M:%S"), "shift": shift}), 201

    @app.route("/api/employee/face-consent", methods=["POST"])
    @login_required
    def api_face_consent():
        data = request.get_json(silent=True) or {}
        consent = bool(data.get("consent", False))
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE users SET face_consent = ?, face_consent_at = ? WHERE id = ?",
                (1 if consent else 0, datetime.now(timezone.utc).isoformat() if consent else None, g.user["id"]),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True, "face_consent": consent})

    # ── WebAuthn Registration & Authentication ──────────────────────────

    @app.route("/api/webauthn/register/options", methods=["POST"])
    @login_required
    def api_webauthn_register_options():
        options = generate_registration_options(
            rp_id=app.config["RP_ID"],
            rp_name=app.config["RP_NAME"],
            user_id=str(g.user["id"]).encode("utf-8"),
            user_name=g.user["email"],
            user_display_name=g.user["name"],
            authenticator_selection=AuthenticatorSelectionCriteria(
                user_verification=UserVerificationRequirement.PREFERRED
            ),
        )
        session["webauthn_reg_challenge"] = base64.urlsafe_b64encode(options.challenge).decode("ascii")
        return app.response_class(
            response=options_to_json(options),
            status=200,
            mimetype="application/json",
        )

    @app.route("/api/webauthn/register/verify", methods=["POST"])
    @login_required
    def api_webauthn_register_verify():
        challenge_b64 = session.pop("webauthn_reg_challenge", None)
        if not challenge_b64:
            return jsonify({"error": "No registration challenge in session"}), 400
        challenge = base64.urlsafe_b64decode(challenge_b64)
        body = request.get_json(silent=True)
        if not body:
            return jsonify({"error": "Invalid JSON"}), 400

        try:
            verification = verify_registration_response(
                credential=body,
                expected_challenge=challenge,
                expected_origin=app.config["ORIGIN"],
                expected_rp_id=app.config["RP_ID"],
            )
        except Exception as exc:
            return jsonify({"error": f"WebAuthn registration failed: {exc}"}), 400

        cred_id_b64 = base64.urlsafe_b64encode(verification.credential_id).decode("ascii")
        pub_key_b64 = base64.urlsafe_b64encode(verification.credential_public_key).decode("ascii")

        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO webauthn_credentials (user_id, credential_id, public_key, sign_count, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    g.user["id"],
                    cred_id_b64,
                    pub_key_b64,
                    verification.sign_count,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True})

    @app.route("/api/webauthn/auth/options", methods=["POST"])
    @login_required
    def api_webauthn_auth_options():
        conn = get_connection()
        try:
            creds = conn.execute(
                "SELECT credential_id FROM webauthn_credentials WHERE user_id = ?",
                (g.user["id"],),
            ).fetchall()
        finally:
            conn.close()

        if not creds:
            return jsonify({"error": "لم يتم تسجيل بصمة الجهاز بعد"}), 400

        allow_credentials = [
            PublicKeyCredentialDescriptor(id=base64.urlsafe_b64decode(c["credential_id"]))
            for c in creds
        ]
        options = generate_authentication_options(
            rp_id=app.config["RP_ID"],
            allow_credentials=allow_credentials,
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        session["webauthn_auth_challenge"] = base64.urlsafe_b64encode(options.challenge).decode("ascii")
        return app.response_class(
            response=options_to_json(options),
            status=200,
            mimetype="application/json",
        )

    @app.route("/api/webauthn/auth/verify", methods=["POST"])
    @login_required
    def api_webauthn_auth_verify():
        challenge_b64 = session.pop("webauthn_auth_challenge", None)
        if not challenge_b64:
            return jsonify({"error": "No authentication challenge in session"}), 400
        challenge = base64.urlsafe_b64decode(challenge_b64)
        body = request.get_json(silent=True)
        if not body:
            return jsonify({"error": "Invalid JSON"}), 400

        cred_id = body.get("id", "")
        conn = get_connection()
        try:
            cred = conn.execute(
                "SELECT * FROM webauthn_credentials WHERE user_id = ? AND credential_id = ?",
                (g.user["id"], cred_id),
            ).fetchone()
            if not cred:
                return jsonify({"error": "بيانات البصمة غير مسجلة"}), 400

            verification = verify_authentication_response(
                credential=body,
                expected_challenge=challenge,
                expected_origin=app.config["ORIGIN"],
                expected_rp_id=app.config["RP_ID"],
                credential_public_key=base64.urlsafe_b64decode(cred["public_key"]),
                credential_current_sign_count=cred["sign_count"],
            )
            conn.execute(
                "UPDATE webauthn_credentials SET sign_count = ? WHERE id = ?",
                (verification.new_sign_count, cred["id"]),
            )
            conn.commit()
            session["webauthn_verified_at"] = datetime.now(timezone.utc).isoformat()
            return jsonify({"ok": True})
        except Exception as exc:
            return jsonify({"error": f"فشل التحقق من البصمة: {exc}"}), 400
        finally:
            conn.close()

    # ── Attendance & Departure (Server-Side GPS + WebAuthn) ─────────────

    def _validate_attendance_request(data):
        if g.user["branch_id"] is None:
            return None, (jsonify({"error": "الموظف غير معين على أي فرع"}), 400)

        try:
            lat = float(data["latitude"])
            lon = float(data["longitude"])
        except (KeyError, TypeError, ValueError):
            return None, (jsonify({"error": "إحداثيات الموقع الجغرافي مطلوبة"}), 400)

        conn = get_connection()
        try:
            bio_setting = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'biometric_enabled'"
            ).fetchone()
            biometric_enabled = bio_setting["value"] == "1" if bio_setting else True
        finally:
            conn.close()

        if biometric_enabled:
            verified_at = session.get("webauthn_verified_at")
            if not verified_at:
                return None, (jsonify({"error": "يجب التحقق ببصمة الجهاز (WebAuthn) أولاً"}), 403)
            verified_dt = datetime.fromisoformat(verified_at)
            if (datetime.now(timezone.utc) - verified_dt).total_seconds() > 120:
                return None, (jsonify({"error": "انتهت صلاحية التحقق بالبصمة، أعد المحاولة"}), 403)

        distance = haversine_distance_meters(
            lat, lon, g.user["branch_lat"], g.user["branch_lon"]
        )
        if distance > g.user["branch_radius"]:
            return None, (
                jsonify(
                    {
                        "error": f"أنت خارج نطاق فرع {g.user['branch_name']} ({distance:.1f} متر، المسموح {g.user['branch_radius']:.0f} متر)",
                        "distance_meters": round(distance, 2),
                        "allowed_radius": g.user["branch_radius"],
                    }
                ),
                400,
            )

        return {"lat": lat, "lon": lon, "distance": distance}, None

    @app.route("/api/attendance/check-in", methods=["POST"])
    @login_required
    def api_check_in():
        data = request.get_json(silent=True) or {}
        loc, err = _validate_attendance_request(data)
        if err:
            return err

        now_cairo = datetime.now(CAIRO_TZ)
        today_str = now_cairo.strftime("%Y-%m-%d")
        now_iso = now_cairo.isoformat()
        shift = data.get("shift", "Morning")
        if shift not in ("Morning", "Between", "Night", "مور", "بتوين", "نايت"):
            shift = "Morning"

        # Determine late status based on shift & day of week
        # Python weekday(): Mon=0..Wed=2, Thu=3, Fri=4, Sat=5, Sun=6
        hm = now_cairo.hour * 60 + now_cairo.minute
        is_weekend = now_cairo.weekday() in (3, 4)  # Thursday & Friday
        if shift in ("Morning", "مور"):
            cutoff = 10 * 60 + 15
        elif shift in ("Between", "بتوين"):
            cutoff = 12 * 60 + 15
        else:  # Night
            cutoff = (16 * 60 + 15) if is_weekend else (15 * 60 + 15)
        att_status = "متأخر" if hm > cutoff else "في الموعد"

        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT id FROM attendance_records WHERE user_id = ? AND date_str = ? AND check_in_at IS NOT NULL",
                (g.user["id"], today_str),
            ).fetchone()
            if existing:
                return jsonify({"error": "تم تسجيل الحضور مسبقاً اليوم"}), 400

            conn.execute(
                """
                INSERT INTO attendance_records
                (user_id, branch_id, date_str, check_in_at, check_in_lat, check_in_lon, check_in_distance, method, status, shift)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'WebAuthn', ?, ?)
                """,
                (
                    g.user["id"],
                    g.user["branch_id"],
                    today_str,
                    now_iso,
                    loc["lat"],
                    loc["lon"],
                    loc["distance"],
                    att_status,
                    shift,
                ),
            )
            conn.commit()
            session.pop("webauthn_verified_at", None)
        finally:
            conn.close()

        return jsonify(
            {
                "ok": True,
                "check_in_at": now_iso,
                "distance_meters": round(loc["distance"], 2),
            }
        )

    @app.route("/api/attendance/<int:record_id>/status", methods=["POST"])
    @admin_required
    def api_update_attendance_status(record_id: int):
        data = request.get_json(silent=True) or {}
        new_status = data.get("status", "")
        if new_status not in ("في الموعد", "مستأذن", "خصم", "متأخر"):
            return jsonify({"error": "حالة غير صالحة"}), 400
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE attendance_records SET status = ? WHERE id = ?",
                (new_status, record_id),
            )
            conn.commit()
        finally:
            conn.close()
        return jsonify({"ok": True, "status": new_status})

    @app.route("/api/attendance/check-out", methods=["POST"])
    @login_required
    def api_check_out():
        data = request.get_json(silent=True) or {}
        loc, err = _validate_attendance_request(data)
        if err:
            return err

        now_cairo = datetime.now(CAIRO_TZ)
        today_str = now_cairo.strftime("%Y-%m-%d")
        now_iso = now_cairo.isoformat()

        conn = get_connection()
        try:
            record = conn.execute(
                "SELECT * FROM attendance_records WHERE user_id = ? AND date_str = ? ORDER BY id DESC LIMIT 1",
                (g.user["id"], today_str),
            ).fetchone()
            if not record or not record["check_in_at"]:
                return jsonify({"error": "لم يتم تسجيل الحضور اليوم بعد"}), 400
            if record["check_out_at"]:
                return jsonify({"error": "تم تسجيل الانصراف مسبقاً اليوم"}), 400

            conn.execute(
                """
                UPDATE attendance_records
                SET check_out_at = ?, check_out_lat = ?, check_out_lon = ?, check_out_distance = ?
                WHERE id = ?
                """,
                (now_iso, loc["lat"], loc["lon"], loc["distance"], record["id"]),
            )
            conn.commit()
            session.pop("webauthn_verified_at", None)
        finally:
            conn.close()

        return jsonify(
            {
                "ok": True,
                "check_out_at": now_iso,
                "distance_meters": round(loc["distance"], 2),
            }
        )

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(host="0.0.0.0", port=5000, debug=True)
