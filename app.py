import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from flask import Flask, jsonify, render_template, request, send_from_directory, session
import requests
from requests.exceptions import RequestException
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
DATABASE = Path(
    os.getenv(
        "MEDIALERT_DATABASE",
        str(Path(__file__).parent / "instance" / "medialert.sqlite3"),
    )
).expanduser()
SECRET_KEY_FILE = DATABASE.parent / "flask_secret.key"


def _load_secret_key():
    configured = os.getenv("MEDIALERT_SECRET_KEY", "").strip()
    if configured:
        return configured
    SECRET_KEY_FILE.parent.mkdir(exist_ok=True)
    try:
        with SECRET_KEY_FILE.open("x", encoding="utf-8") as secret_file:
            secret_file.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    secret_key = SECRET_KEY_FILE.read_text(encoding="utf-8").strip()
    if len(secret_key) < 32:
        raise RuntimeError("The persisted Flask session key is invalid.")
    return secret_key


app.config.update(
    SECRET_KEY=_load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
)
APP_TIMEZONE = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
_OCR_LOCK = threading.Lock()
_YOLO_LOCK = threading.Lock()
_OCR_READER = None
_OCR_LANGUAGES = ()
_YOLO_MODEL = None
_YOLO_MODEL_PATH = None
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_STARTED = False
_LOCAL_ALARM_LOCK = threading.Lock()
_LOCAL_ALARM_LAST_AT = None
_LOCAL_ALARM_REPEAT_SECONDS = 30


@contextmanager
def connect_db():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        db = _PostgresConnection(database_url)
    else:
        DATABASE.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


class _HybridRow(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            key = tuple(self.keys())[key]
        return super().__getitem__(key)


class _PostgresCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def _row(self, row):
        if row is None:
            return None
        return _HybridRow(zip((column.name for column in self._cursor.description), row))

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self._cursor.fetchall()]


class _PostgresConnection:
    def __init__(self, database_url):
        import psycopg2

        try:
            self._connection = psycopg2.connect(database_url)
        except psycopg2.Error:
            raise psycopg2.OperationalError(
                "Could not connect to the configured PostgreSQL database."
            ) from None

    def execute(self, sql, params=()):
        query = sql
        ignore_conflicts = bool(re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", query, re.I))
        query = re.sub(
            r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", query, flags=re.I
        )
        query = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "SERIAL PRIMARY KEY",
            query,
            flags=re.I,
        )
        query = re.sub(r"\?", "%s", query)
        query = re.sub(r"\bIS\s+%s\b", "IS NOT DISTINCT FROM %s", query, flags=re.I)
        query = re.sub(
            r"\b([A-Za-z_][A-Za-z_0-9]*)\s+COLLATE\s+NOCASE\b",
            r"LOWER(\1)",
            query,
            flags=re.I,
        )
        if ignore_conflicts:
            query = query.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

        returning_id = bool(
            re.match(
                r"\s*INSERT\s+INTO\s+(?:users|medicines|prescriptions)\b",
                query,
                re.I,
            )
        )
        if returning_id:
            query = query.rstrip().rstrip(";") + " RETURNING id"

        cursor = self._connection.cursor()
        try:
            cursor.execute(query, params)
            lastrowid = cursor.fetchone()[0] if returning_id else None
        except Exception:
            cursor.close()
            raise
        return _PostgresCursor(cursor, lastrowid)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def _database_integrity_errors():
    if os.getenv("DATABASE_URL", "").strip():
        import psycopg2

        return sqlite3.IntegrityError, psycopg2.IntegrityError
    return (sqlite3.IntegrityError,)


def _register_postgres_error_handler():
    if os.getenv("DATABASE_URL", "").strip():
        import psycopg2

        app.register_error_handler(psycopg2.Error, handle_database_error)


def _table_columns(db, table_name):
    if os.getenv("DATABASE_URL", "").strip():
        rows = db.execute(
            """SELECT column_name AS name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=?""",
            (table_name,),
        ).fetchall()
    else:
        rows = db.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def init_db():
    with connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_key TEXT NOT NULL UNIQUE,
                pin_hash TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS prescriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'local',
                created_at TEXT NOT NULL,
                verified_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'local',
                endpoint TEXT NOT NULL UNIQUE,
                subscription_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS medicines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'local',
                prescription_id INTEGER REFERENCES prescriptions(id),
                name TEXT NOT NULL,
                dosage TEXT NOT NULL,
                frequency TEXT NOT NULL,
                duration TEXT NOT NULL DEFAULT '',
                instructions TEXT NOT NULL DEFAULT '',
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL DEFAULT '',
                schedule_type TEXT NOT NULL,
                reminder_times TEXT NOT NULL,
                dose_details TEXT NOT NULL DEFAULT '[]',
                weekdays TEXT NOT NULL DEFAULT '[]',
                custom_dates TEXT NOT NULL DEFAULT '[]',
                verification_status TEXT NOT NULL DEFAULT 'Needs verification',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS doses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                medicine_id INTEGER NOT NULL REFERENCES medicines(id) ON DELETE CASCADE,
                dose_date TEXT NOT NULL,
                dose_time TEXT NOT NULL,
                time_of_day TEXT NOT NULL DEFAULT '',
                meal_relation TEXT NOT NULL DEFAULT '',
                medicine_name TEXT NOT NULL DEFAULT '',
                medicine_dosage TEXT NOT NULL DEFAULT '',
                medicine_instructions TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'taken', 'skipped', 'missed')),
                snoozed_until TEXT NOT NULL DEFAULT '',
                actual_taken_at TEXT NOT NULL DEFAULT '',
                notification_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(notification_status IN ('pending', 'sent', 'unavailable')),
                updated_at TEXT NOT NULL,
                UNIQUE(medicine_id, dose_date, dose_time)
            );
            CREATE TABLE IF NOT EXISTS notification_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dose_id INTEGER NOT NULL REFERENCES doses(id) ON DELETE CASCADE,
                scheduled_for TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'sending', 'sent', 'failed')),
                created_at TEXT NOT NULL,
                sent_at TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                UNIQUE(dose_id, scheduled_for)
            );
            CREATE TABLE IF NOT EXISTS reminder_settings (
                user_id TEXT PRIMARY KEY,
                repeat_interval_minutes INTEGER NOT NULL DEFAULT 5,
                snooze_minutes INTEGER NOT NULL DEFAULT 5,
                max_repeats INTEGER NOT NULL DEFAULT 6,
                quiet_hours_start TEXT NOT NULL DEFAULT '',
                quiet_hours_end TEXT NOT NULL DEFAULT '',
                sound_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            """
        )
        medicine_columns = _table_columns(db, "medicines")
        medicine_migrations = {
            "user_id": "TEXT NOT NULL DEFAULT 'local'",
            "prescription_id": "INTEGER REFERENCES prescriptions(id)",
            "verification_status": "TEXT NOT NULL DEFAULT 'Verified'",
            "dose_details": "TEXT NOT NULL DEFAULT '[]'",
        }
        for column, definition in medicine_migrations.items():
            if column not in medicine_columns:
                db.execute(f"ALTER TABLE medicines ADD COLUMN {column} {definition}")
        dose_columns = _table_columns(db, "doses")
        dose_migrations = {
            "medicine_name": "TEXT NOT NULL DEFAULT ''",
            "medicine_dosage": "TEXT NOT NULL DEFAULT ''",
            "medicine_instructions": "TEXT NOT NULL DEFAULT ''",
            "snoozed_until": "TEXT NOT NULL DEFAULT ''",
            "actual_taken_at": "TEXT NOT NULL DEFAULT ''",
            "notification_status": "TEXT NOT NULL DEFAULT 'pending'",
            "time_of_day": "TEXT NOT NULL DEFAULT ''",
            "meal_relation": "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in dose_migrations.items():
            if column not in dose_columns:
                db.execute(f"ALTER TABLE doses ADD COLUMN {column} {definition}")
        db.execute(
            """UPDATE doses SET
                medicine_name = COALESCE(NULLIF(medicine_name, ''), (
                    SELECT name FROM medicines WHERE medicines.id = doses.medicine_id
                )),
                medicine_dosage = COALESCE(NULLIF(medicine_dosage, ''), (
                    SELECT dosage FROM medicines WHERE medicines.id = doses.medicine_id
                )),
                medicine_instructions = COALESCE(NULLIF(medicine_instructions, ''), (
                    SELECT instructions FROM medicines WHERE medicines.id = doses.medicine_id
                ))
                WHERE medicine_name = '' OR medicine_dosage = '' OR medicine_instructions = ''"""
        )


def local_now():
    return datetime.now(APP_TIMEZONE)


def current_user_id():
    user_id = session.get("user_id")
    return str(user_id) if user_id is not None else ""


def _default_reminder_settings():
    return {
        "repeat_interval_minutes": 5,
        "snooze_minutes": 5,
        "max_repeats": 6,
        "quiet_hours_start": "",
        "quiet_hours_end": "",
        "sound_enabled": True,
    }


def _get_reminder_settings(user_id, db):
    row = db.execute(
        "SELECT * FROM reminder_settings WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not row:
        return _default_reminder_settings()
    return {
        "repeat_interval_minutes": int(row["repeat_interval_minutes"]),
        "snooze_minutes": int(row["snooze_minutes"]),
        "max_repeats": int(row["max_repeats"]),
        "quiet_hours_start": row["quiet_hours_start"] or "",
        "quiet_hours_end": row["quiet_hours_end"] or "",
        "sound_enabled": bool(row["sound_enabled"]),
        "updated_at": row["updated_at"],
    }


def _next_reminder_for_medicine(medicine, now=None):
    if medicine.get("verification_status") != "Verified":
        return None
    times = sorted(medicine.get("reminder_times") or [])
    if not times:
        return None
    now = now or local_now()
    today = now.date()
    now_hhmm = now.strftime("%H:%M")
    for offset in range(0, 15):
        candidate_date = today + timedelta(days=offset)
        if not schedule_applies(medicine, candidate_date):
            continue
        for dose_time in times:
            if offset == 0 and dose_time < now_hhmm:
                continue
            detail = next(
                (item for item in (medicine.get("dose_details") or []) if item.get("time") == dose_time),
                {},
            )
            return {
                "dose_date": candidate_date.isoformat(),
                "dose_time": dose_time,
                "time_of_day": detail.get("time_of_day", ""),
                "meal_relation": detail.get("meal_relation", ""),
            }
    return None


def _parse_iso_timestamp(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=APP_TIMEZONE)
    return parsed.astimezone(APP_TIMEZONE).isoformat(timespec="seconds")


def _adherence_window_summary(db, user_id, start_date_iso, end_date_iso):
    row = db.execute(
        """SELECT
            COALESCE(SUM(CASE WHEN status='taken' THEN 1 ELSE 0 END), 0) AS taken,
            COALESCE(SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END), 0) AS skipped,
            COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END), 0) AS pending,
            COALESCE(SUM(CASE WHEN status='missed' THEN 1 ELSE 0 END), 0) AS missed,
            COUNT(*) AS total
        FROM doses
        WHERE dose_date >= ? AND dose_date <= ?
            AND medicine_id IN (SELECT id FROM medicines WHERE user_id=?)""",
        (start_date_iso, end_date_iso, user_id),
    ).fetchone()
    taken = int(row["taken"] or 0)
    skipped = int(row["skipped"] or 0)
    pending = int(row["pending"] or 0)
    missed = int(row["missed"] or 0)
    total = int(row["total"] or 0)
    rate_percent = round((taken / total) * 100) if total > 0 else 0
    return {
        "taken": taken,
        "skipped": skipped,
        "pending": pending,
        "missed": missed,
        "total": total,
        "rate_percent": rate_percent,
    }


def _materialize_daily_doses(target_date, now):
    with connect_db() as db:
        medicines = [
            medicine_dict(row)
            for row in db.execute(
                "SELECT * FROM medicines WHERE verification_status='Verified'"
            ).fetchall()
        ]
        by_id = {medicine["id"]: medicine for medicine in medicines}
        pending_rows = db.execute(
            """SELECT id, medicine_id, dose_time FROM doses
            WHERE dose_date=? AND status='pending'""",
            (target_date.isoformat(),),
        ).fetchall()
        for pending in pending_rows:
            medicine = by_id.get(pending["medicine_id"])
            if (
                not medicine
                or not schedule_applies(medicine, target_date)
                or pending["dose_time"] not in medicine["reminder_times"]
            ):
                db.execute("DELETE FROM doses WHERE id=?", (pending["id"],))
        for medicine in medicines:
            if not schedule_applies(medicine, target_date):
                continue
            for dose_time in medicine["reminder_times"]:
                dose_detail = next(
                    (
                        item for item in medicine["dose_details"]
                        if item["time"] == dose_time
                    ),
                    {},
                )
                db.execute(
                    """INSERT OR IGNORE INTO doses
                    (medicine_id, dose_date, dose_time, time_of_day, meal_relation,
                     medicine_name, medicine_dosage, medicine_instructions, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                    (
                        medicine["id"], target_date.isoformat(), dose_time,
                        dose_detail.get("time_of_day", ""),
                        dose_detail.get("meal_relation", ""),
                        medicine["name"], medicine["dosage"], medicine["instructions"],
                        now.isoformat(timespec="seconds"),
                    ),
                )
                db.execute(
                    """UPDATE doses SET time_of_day=?, meal_relation=?,
                    medicine_name=?, medicine_dosage=?, medicine_instructions=?
                    WHERE medicine_id=? AND dose_date=? AND dose_time=? AND status='pending'""",
                    (
                        dose_detail.get("time_of_day", ""),
                        dose_detail.get("meal_relation", ""),
                        medicine["name"], medicine["dosage"], medicine["instructions"],
                        medicine["id"], target_date.isoformat(), dose_time,
                    ),
                )


def _is_windows():
    return os.name == "nt"


def _play_local_alarm():
    if not _is_windows():
        return
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except (ImportError, OSError, RuntimeError):
        app.logger.exception("Windows audible reminder alarm failed")


def process_local_alarms(now=None):
    global _LOCAL_ALARM_LAST_AT
    if not _is_windows():
        return

    now = now or local_now()
    now_iso = now.isoformat(timespec="seconds")
    today_iso = now.date().isoformat()
    with connect_db() as db:
        due_dose = db.execute(
            """SELECT doses.id
            FROM doses JOIN medicines ON medicines.id=doses.medicine_id
            WHERE doses.status='pending' AND medicines.verification_status='Verified'
                AND substr(COALESCE(NULLIF(doses.snoozed_until, ''),
                    doses.dose_date || 'T' || doses.dose_time), 1, 10)=?
                AND COALESCE(NULLIF(doses.snoozed_until, ''),
                    doses.dose_date || 'T' || doses.dose_time || ':00+05:30') <= ?
            LIMIT 1""",
            (today_iso, now_iso),
        ).fetchone()

    with _LOCAL_ALARM_LOCK:
        if not due_dose:
            _LOCAL_ALARM_LAST_AT = None
            return
        if (
            _LOCAL_ALARM_LAST_AT is not None
            and (now - _LOCAL_ALARM_LAST_AT).total_seconds() < _LOCAL_ALARM_REPEAT_SECONDS
        ):
            return
        _LOCAL_ALARM_LAST_AT = now

    _play_local_alarm()


def process_due_notifications(now=None):
    now = now or local_now()
    _materialize_daily_doses(now.date(), now)
    vapid_public_key = os.getenv("MEDIALERT_VAPID_PUBLIC_KEY", "").strip()
    vapid_private_key = os.getenv("MEDIALERT_VAPID_PRIVATE_KEY", "").strip()
    vapid_subject = os.getenv("MEDIALERT_VAPID_SUBJECT", "").strip()
    if not (vapid_public_key and vapid_private_key and vapid_subject):
        return

    with connect_db() as db:
        subscriptions_by_user = {}
        for subscription in db.execute(
            "SELECT user_id, endpoint, subscription_json FROM push_subscriptions"
        ).fetchall():
            subscriptions_by_user.setdefault(subscription["user_id"], []).append(
                subscription
            )
        due_doses = db.execute(
            """SELECT doses.id, doses.medicine_name, doses.medicine_dosage,
                doses.time_of_day, doses.meal_relation, medicines.user_id,
                doses.dose_date, doses.dose_time, doses.snoozed_until,
                COALESCE(NULLIF(doses.snoozed_until, ''),
                    doses.dose_date || 'T' || doses.dose_time || ':00+05:30') AS scheduled_for
            FROM doses JOIN medicines ON medicines.id=doses.medicine_id
            WHERE doses.status='pending' AND medicines.verification_status='Verified'
                AND substr(COALESCE(NULLIF(doses.snoozed_until, ''),
                    doses.dose_date || 'T' || doses.dose_time), 1, 10)=?
                AND scheduled_for <= ?
            ORDER BY doses.dose_time""",
            (
                now.date().isoformat(),
                now.isoformat(timespec="seconds"),
            ),
        ).fetchall()
        pending_events = []
        for dose in due_doses:
            subscriptions = subscriptions_by_user.get(dose["user_id"], [])
            if not subscriptions:
                continue
            cursor = db.execute(
                """INSERT OR IGNORE INTO notification_events
                (dose_id, scheduled_for, status, created_at)
                VALUES (?, ?, 'pending', ?)""",
                (dose["id"], dose["scheduled_for"], now.isoformat(timespec="seconds")),
            )
            if cursor.rowcount:
                pending_events.append((dict(dose), subscriptions))
        for dose, subscriptions in pending_events:
            claim = db.execute(
                """UPDATE notification_events SET status='sending'
                WHERE dose_id=? AND scheduled_for=? AND status='pending'""",
                (dose["id"], dose["scheduled_for"]),
            )
            if not claim.rowcount:
                continue
            db.commit()
            sent_to_any = False
            failures = []
            try:
                from pywebpush import WebPushException, webpush
            except ImportError:
                app.logger.exception("pywebpush is required for scheduled notifications")
                failures.append("pywebpush is not installed")
            else:
                payload = json.dumps({
                    "dose_id": dose["id"],
                    "title": f"Medicine reminder: {dose['medicine_name']}",
                    "body": " · ".join(
                        item for item in (
                            dose["medicine_dosage"],
                            dose["time_of_day"].capitalize() if dose["time_of_day"] else "",
                            {
                                "before_food": "Before food",
                                "after_food": "After food",
                                "with_food": "With food",
                            }.get(dose["meal_relation"], ""),
                            f"Scheduled for {dose['dose_time']}",
                        ) if item
                    ),
                })
                for subscription in subscriptions:
                    try:
                        webpush(
                            subscription_info=json.loads(subscription["subscription_json"]),
                            data=payload,
                            vapid_private_key=vapid_private_key,
                            vapid_claims={"sub": vapid_subject},
                            ttl=3600,
                        )
                        sent_to_any = True
                    except WebPushException as exc:
                        app.logger.warning("Web push delivery failed: %s", exc)
                        failures.append(str(exc))
                        response = getattr(exc, "response", None)
                        if response is not None and response.status_code in (404, 410):
                            db.execute(
                                "DELETE FROM push_subscriptions WHERE endpoint=?",
                                (subscription["endpoint"],),
                            )
                    except (RequestException, ValueError, TypeError) as exc:
                        app.logger.exception("Push notification delivery failed")
                        failures.append(str(exc))
            event_status = "sent" if sent_to_any else "failed"
            sent_at = now.isoformat(timespec="seconds") if sent_to_any else ""
            db.execute(
                """UPDATE notification_events SET status=?, sent_at=?, error=?
                WHERE dose_id=? AND scheduled_for=? AND status='sending'""",
                (
                    event_status, sent_at, "; ".join(failures)[:1000],
                    dose["id"], dose["scheduled_for"],
                ),
            )
            db.execute(
                "UPDATE doses SET notification_status=? WHERE id=?",
                ("sent" if sent_to_any else "unavailable", dose["id"]),
            )


def _notification_scheduler():
    while True:
        now = local_now()
        try:
            process_due_notifications(now)
        except Exception:
            app.logger.exception("Background notification scheduler failed")
        try:
            process_local_alarms(now)
        except Exception:
            app.logger.exception("Local audible reminder alarm failed")
        threading.Event().wait(5)


@app.before_request
def start_notification_scheduler():
    global _SCHEDULER_STARTED
    if app.testing or _SCHEDULER_STARTED:
        return
    with _SCHEDULER_LOCK:
        if not _SCHEDULER_STARTED:
            thread = threading.Thread(
                target=_notification_scheduler,
                name="medialert-notification-scheduler",
                daemon=True,
            )
            thread.start()
            _SCHEDULER_STARTED = True


def error(message, status=400):
    return jsonify({"error": message}), status


@app.before_request
def require_authenticated_user():
    public_endpoints = {
        "static",
        "home",
        "offline",
        "service_worker",
        "auth_status",
        "register_account",
        "login_account",
        "logout_account",
        "cron_check_reminders",
    }
    if request.endpoint is None or request.endpoint in public_endpoints:
        return None
    if session.get("user_id") is None:
        return error("Sign in to access your medicine records.", 401)


@app.errorhandler(sqlite3.Error)
def handle_database_error(exc):
    del exc
    app.logger.error("Database operation failed.")
    return error("A database error prevented this operation. Please try again.", 500)


def parse_medicine_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("Provide medicine details.")
    if payload.get("confirmed") is not True or payload.get("verified") is not True:
        raise ValueError("Please verify the prescription details and confirm before saving.")

    name = str(payload.get("name", "")).strip()
    dosage = str(payload.get("dosage", "")).strip()
    frequency = str(payload.get("frequency", "")).strip()
    if not name:
        raise ValueError("Medicine name is required.")

    start_date = str(payload.get("start_date") or local_now().date().isoformat())
    end_date = str(payload.get("end_date") or "")
    duration = str(payload.get("duration", "")).strip()[:120]
    if duration and not end_date and not re.fullmatch(
        r"(?:for\s+|x\s*|×\s*)?\d+\s*(?:days?|weeks?)", duration, re.IGNORECASE
    ):
        raise ValueError(
            "Enter a reviewed end date when the duration is not a clear number of days or weeks."
        )
    try:
        start = date.fromisoformat(start_date)
        if end_date and date.fromisoformat(end_date) < start:
            raise ValueError("End date cannot be before start date.")
    except ValueError as exc:
        raise ValueError("Enter valid start and end dates.") from exc

    schedule_type = str(payload.get("schedule_type", "daily"))
    if schedule_type not in ("daily", "weekly", "custom"):
        raise ValueError("Choose a daily, weekly, or custom schedule.")
    times = payload.get("reminder_times", [])
    if not isinstance(times, list):
        raise ValueError("Reminder times must be provided as a list.")
    normalized_times = sorted(set(str(item) for item in times))
    for item in normalized_times:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", item):
            raise ValueError("Reminder times must use HH:MM format.")

    provided_dose_details = payload.get("dose_details")
    if provided_dose_details is None:
        dose_details = [
            {"time": item, "time_of_day": "", "meal_relation": ""}
            for item in normalized_times
        ]
    else:
        if not isinstance(provided_dose_details, list):
            raise ValueError("Choose a time-of-day and food instruction for each reminder.")
        allowed_slots = {"morning", "afternoon", "night"}
        allowed_meal_relations = {
            "before_food", "after_food", "with_food", "not_specified",
        }
        details_by_time = {}
        for detail in provided_dose_details:
            if not isinstance(detail, dict):
                raise ValueError("Reminder details are invalid.")
            reminder_time = str(detail.get("time", ""))
            time_of_day = str(detail.get("time_of_day", ""))
            meal_relation = str(detail.get("meal_relation", ""))
            if reminder_time not in normalized_times:
                raise ValueError("Reminder details must match the selected reminder times.")
            if reminder_time in details_by_time:
                raise ValueError("Each reminder time can only have one set of instructions.")
            if time_of_day not in allowed_slots:
                raise ValueError("Choose morning, afternoon, or night for each reminder.")
            if meal_relation not in allowed_meal_relations:
                raise ValueError("Choose a food instruction or mark it not specified.")
            details_by_time[reminder_time] = {
                "time": reminder_time,
                "time_of_day": time_of_day,
                "meal_relation": meal_relation,
            }
        if set(details_by_time) != set(normalized_times):
            raise ValueError("Choose a time-of-day and food instruction for each reminder.")
        dose_details = [
            details_by_time[item] for item in normalized_times
        ]

    weekdays = payload.get("weekdays", [])
    custom_dates = payload.get("custom_dates", [])
    if schedule_type == "weekly":
        if not isinstance(weekdays, list) or not weekdays or any(
            str(day) not in ("0", "1", "2", "3", "4", "5", "6") for day in weekdays
        ):
            raise ValueError("Select one or more weekdays for a weekly reminder.")
        weekdays = sorted(set(int(day) for day in weekdays))
    else:
        weekdays = []
    if schedule_type == "custom":
        if not isinstance(custom_dates, list) or not custom_dates:
            raise ValueError("Add at least one date for a custom reminder.")
        try:
            custom_dates = sorted(set(date.fromisoformat(str(item)).isoformat() for item in custom_dates))
        except ValueError as exc:
            raise ValueError("Enter valid custom reminder dates.") from exc
    else:
        custom_dates = []

    prescription_id = payload.get("prescription_id")
    if prescription_id not in (None, ""):
        try:
            prescription_id = int(prescription_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Choose a valid scanned prescription.") from exc
        if prescription_id < 1:
            raise ValueError("Choose a valid scanned prescription.")
    else:
        prescription_id = None

    return {
        "name": name[:120],
        "dosage": dosage[:120],
        "frequency": frequency[:120],
        "duration": duration,
        "instructions": str(payload.get("instructions", "")).strip()[:500],
        "start_date": start.isoformat(),
        "end_date": end_date,
        "schedule_type": schedule_type,
        "reminder_times": normalized_times,
        "dose_details": dose_details,
        "weekdays": weekdays,
        "custom_dates": custom_dates,
        "prescription_id": prescription_id,
        "verification_status": "Verified",
    }


def medicine_dict(row):
    item = dict(row)
    for field in ("reminder_times", "dose_details", "weekdays", "custom_dates"):
        item[field] = json.loads(item[field])
    return item


def schedule_applies(medicine, target_date):
    start_date = date.fromisoformat(medicine["start_date"])
    if target_date < start_date:
        return False
    if medicine["end_date"] and target_date > date.fromisoformat(medicine["end_date"]):
        return False
    duration = re.fullmatch(
        r"\s*(?:for\s+|x\s*|×\s*)?(\d+)\s*(days?|weeks?)\s*",
        medicine.get("duration", ""),
        re.IGNORECASE,
    )
    if duration:
        period_days = int(duration.group(1)) * (
            7 if duration.group(2).casefold().startswith("week") else 1
        )
        if target_date >= start_date + timedelta(days=period_days):
            return False
    if medicine["schedule_type"] == "weekly":
        return target_date.weekday() in medicine["weekdays"]
    if medicine["schedule_type"] == "custom":
        return target_date.isoformat() in medicine["custom_dates"]
    return True


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/offline")
def offline():
    return render_template("offline.html")


@app.get("/service-worker.js")
def service_worker():
    response = app.make_response(send_from_directory("static", "service-worker.js"))
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/api/auth/status")
def auth_status():
    with connect_db() as db:
        needs_setup = db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    user_id = session.get("user_id")
    if user_id is None:
        return jsonify({"authenticated": False, "needs_setup": needs_setup})
    return jsonify({
        "authenticated": True,
        "needs_setup": False,
        "user": {"id": user_id, "name": session.get("user_name", "")},
    })


@app.post("/api/auth/register")
def register_account():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error("Provide a user name and PIN.")
    name = str(payload.get("name", "")).strip()
    pin = str(payload.get("pin", ""))
    if not name or len(name) > 80 or re.search(r"[\x00-\x1f\x7f]", name):
        return error("Enter a name between 1 and 80 characters.")
    if not re.fullmatch(r"[0-9]{4,8}", pin):
        return error("Choose a PIN containing 4 to 8 digits.")

    try:
        with connect_db() as db:
            existing_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            cursor = db.execute(
                """INSERT INTO users (name, name_key, pin_hash, created_at)
                VALUES (?, ?, ?, ?)""",
                (
                    name,
                    name.casefold(),
                    generate_password_hash(pin),
                    local_now().isoformat(timespec="seconds"),
                ),
            )
            user_id = cursor.lastrowid
            if existing_users == 0:
                for table in ("prescriptions", "medicines", "push_subscriptions"):
                    db.execute(
                        f"UPDATE {table} SET user_id=? WHERE user_id='local'",
                        (str(user_id),),
                    )
    except _database_integrity_errors():
        return error("That user name is already registered.", 409)

    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    session["user_name"] = name
    return jsonify({"authenticated": True, "user": {"id": user_id, "name": name}}), 201


@app.post("/api/auth/login")
def login_account():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error("Enter your user name and PIN.", 401)
    name = str(payload.get("name", "")).strip()
    pin = str(payload.get("pin", ""))
    if not name or not re.fullmatch(r"[0-9]{4,8}", pin):
        return error("Name or PIN is incorrect.", 401)

    now = local_now()
    with connect_db() as db:
        user = db.execute(
            """SELECT id, name, pin_hash, failed_attempts, locked_until
            FROM users WHERE name_key=?""",
            (name.casefold(),),
        ).fetchone()
        if not user:
            return error("Name or PIN is incorrect.", 401)
        if user["locked_until"]:
            locked_until = datetime.fromisoformat(user["locked_until"])
            if now < locked_until:
                return error("Name or PIN is incorrect. Try again later.", 429)
        if not check_password_hash(user["pin_hash"], pin):
            failures = user["failed_attempts"] + 1
            locked_until = (
                (now + timedelta(minutes=5)).isoformat(timespec="seconds")
                if failures >= 5 else ""
            )
            db.execute(
                "UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
                (0 if locked_until else failures, locked_until, user["id"]),
            )
            return error("Name or PIN is incorrect.", 401)
        db.execute(
            "UPDATE users SET failed_attempts=0, locked_until='' WHERE id=?",
            (user["id"],),
        )

    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["user_name"] = user["name"]
    return jsonify({
        "authenticated": True,
        "user": {"id": user["id"], "name": user["name"]},
    })


@app.post("/api/auth/logout")
def logout_account():
    payload = request.get_json(silent=True)
    endpoint = str(payload.get("endpoint", "")).strip() if isinstance(payload, dict) else ""
    user_id = current_user_id()
    if endpoint and user_id:
        with connect_db() as db:
            db.execute(
                "DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?",
                (endpoint, user_id),
            )
    session.clear()
    return jsonify({"authenticated": False})


@app.get("/api/push/config")
def push_config():
    public_key = os.getenv("MEDIALERT_VAPID_PUBLIC_KEY", "").strip()
    configured = bool(
        public_key
        and os.getenv("MEDIALERT_VAPID_PRIVATE_KEY", "").strip()
        and os.getenv("MEDIALERT_VAPID_SUBJECT", "").strip()
    )
    return jsonify({
        "enabled": configured,
        "public_key": public_key if configured else "",
    })


@app.post("/api/push/subscriptions")
def save_push_subscription():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error("Provide a browser push subscription.")
    endpoint = str(payload.get("endpoint", "")).strip()
    parsed_endpoint = urlparse(endpoint)
    keys = payload.get("keys")
    if (
        parsed_endpoint.scheme != "https"
        or not parsed_endpoint.hostname
        or parsed_endpoint.username
        or not isinstance(keys, dict)
        or not keys.get("p256dh")
        or not keys.get("auth")
    ):
        return error("The browser push subscription is invalid.")
    if len(endpoint) > 2048:
        return error("The browser push endpoint is too long.")
    user_id = current_user_id()
    with connect_db() as db:
        db.execute(
            """INSERT INTO push_subscriptions
            (user_id, endpoint, subscription_json, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,
                subscription_json=excluded.subscription_json""",
            (
                user_id, endpoint, json.dumps(payload),
                local_now().isoformat(timespec="seconds"),
            ),
        )
    return jsonify({"subscribed": True})


@app.delete("/api/push/subscriptions")
def delete_push_subscription():
    payload = request.get_json(silent=True)
    endpoint = str(payload.get("endpoint", "")).strip() if isinstance(payload, dict) else ""
    if not endpoint:
        return error("Provide the browser push endpoint.")
    user_id = current_user_id()
    with connect_db() as db:
        db.execute(
            "DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?",
            (endpoint, user_id),
        )
    return jsonify({"subscribed": False})


@app.route("/api/cron/check-reminders", methods=["GET", "POST"])
def cron_check_reminders():
    expected = os.getenv("CRON_SECRET", "").strip()
    if not expected:
        return error("CRON_SECRET is not configured.", 503)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    else:
        token = request.args.get("token", "").strip()
    if not token or not hmac.compare_digest(token, expected):
        return error("Unauthorized.", 401)
    process_due_notifications()
    return jsonify({"ok": True})


@app.get("/api/medicines")
def get_medicines():
    user_id = current_user_id()
    now = local_now()
    with connect_db() as db:
        rows = db.execute(
            "SELECT * FROM medicines WHERE user_id=? ORDER BY name COLLATE NOCASE",
            (user_id,),
        ).fetchall()
    result = []
    for row in rows:
        item = medicine_dict(row)
        item["next_reminder"] = _next_reminder_for_medicine(item, now)
        result.append(item)
    return jsonify(result)


@app.get("/api/prescriptions")
def get_prescriptions():
    user_id = current_user_id()
    with connect_db() as db:
        rows = db.execute(
            """SELECT prescriptions.id, prescriptions.created_at, prescriptions.verified_at,
                COUNT(medicines.id) AS medicine_count
            FROM prescriptions LEFT JOIN medicines
                ON medicines.prescription_id = prescriptions.id AND medicines.user_id=?
            WHERE prescriptions.user_id=?
            GROUP BY prescriptions.id ORDER BY prescriptions.created_at DESC""",
            (user_id, user_id),
        ).fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/medicines")
def add_medicine():
    try:
        item = parse_medicine_payload(request.get_json(silent=True))
    except ValueError as exc:
        return error(str(exc))
    user_id = current_user_id()
    with connect_db() as db:
        if item["prescription_id"] is not None:
            prescription = db.execute(
                "SELECT id FROM prescriptions WHERE id=? AND user_id=?",
                (item["prescription_id"], user_id),
            ).fetchone()
            if not prescription:
                return error("Scanned prescription not found.", 404)
        duplicate = db.execute(
            """SELECT id FROM medicines
            WHERE user_id=? AND prescription_id IS ? AND lower(name)=lower(?)""",
            (user_id, item["prescription_id"], item["name"]),
        ).fetchone()
        if duplicate:
            return error("This medicine is already saved for this prescription.", 409)
        cursor = db.execute(
            """INSERT INTO medicines
            (user_id, prescription_id, name, dosage, frequency, duration, instructions,
             start_date, end_date, schedule_type, reminder_times, dose_details, weekdays,
             custom_dates, verification_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, item["prescription_id"], item["name"], item["dosage"], item["frequency"],
                item["duration"], item["instructions"], item["start_date"], item["end_date"],
                item["schedule_type"], json.dumps(item["reminder_times"]),
                json.dumps(item["dose_details"]),
                json.dumps(item["weekdays"]), json.dumps(item["custom_dates"]),
                item["verification_status"], local_now().isoformat(timespec="seconds"),
            ),
        )
        if item["prescription_id"] is not None:
            db.execute(
                "UPDATE prescriptions SET verified_at=? WHERE id=? AND user_id=?",
                (local_now().isoformat(timespec="seconds"), item["prescription_id"], user_id),
            )
        row = db.execute(
            "SELECT * FROM medicines WHERE id=? AND user_id=?",
            (cursor.lastrowid, user_id),
        ).fetchone()
    return jsonify(medicine_dict(row)), 201


@app.put("/api/medicines/<int:medicine_id>")
def update_medicine(medicine_id):
    try:
        item = parse_medicine_payload(request.get_json(silent=True))
    except ValueError as exc:
        return error(str(exc))
    user_id = current_user_id()
    with connect_db() as db:
        exists = db.execute(
            "SELECT id FROM medicines WHERE id=? AND user_id=?",
            (medicine_id, user_id),
        ).fetchone()
        if not exists:
            return error("Medicine not found.", 404)
        if item["prescription_id"] is not None and not db.execute(
            "SELECT id FROM prescriptions WHERE id=? AND user_id=?",
            (item["prescription_id"], user_id),
        ).fetchone():
            return error("Scanned prescription not found.", 404)
        duplicate = db.execute(
            """SELECT id FROM medicines
            WHERE id != ? AND user_id=? AND prescription_id IS ? AND lower(name)=lower(?)""",
            (medicine_id, user_id, item["prescription_id"], item["name"]),
        ).fetchone()
        if duplicate:
            return error("This medicine is already saved for this prescription.", 409)
        db.execute(
            """UPDATE medicines SET prescription_id=?, name=?, dosage=?, frequency=?, duration=?,
            instructions=?, verification_status=?,
            start_date=?, end_date=?, schedule_type=?, reminder_times=?, dose_details=?,
            weekdays=?, custom_dates=? WHERE id=? AND user_id=?""",
            (
                item["prescription_id"], item["name"], item["dosage"], item["frequency"],
                item["duration"], item["instructions"], item["verification_status"],
                item["start_date"], item["end_date"], item["schedule_type"],
                json.dumps(item["reminder_times"]), json.dumps(item["dose_details"]),
                json.dumps(item["weekdays"]), json.dumps(item["custom_dates"]),
                medicine_id, user_id,
            ),
        )
        if item["prescription_id"] is not None:
            db.execute(
                "UPDATE prescriptions SET verified_at=? WHERE id=? AND user_id=?",
                (local_now().isoformat(timespec="seconds"), item["prescription_id"], user_id),
            )
        row = db.execute(
            "SELECT * FROM medicines WHERE id=? AND user_id=?",
            (medicine_id, user_id),
        ).fetchone()
    return jsonify(medicine_dict(row))


@app.delete("/api/medicines/<int:medicine_id>")
def delete_medicine(medicine_id):
    user_id = current_user_id()
    with connect_db() as db:
        if not os.getenv("DATABASE_URL", "").strip():
            db.execute("PRAGMA foreign_keys = ON")
        cursor = db.execute(
            "DELETE FROM medicines WHERE id=? AND user_id=?",
            (medicine_id, user_id),
        )
        if cursor.rowcount == 0:
            return error("Medicine not found.", 404)
    return jsonify({"deleted": True})


@app.get("/api/reminders")
def get_reminders():
    today = local_now().date()
    user_id = current_user_id()
    requested_date = request.args.get("date", today.isoformat())
    try:
        target_date = date.fromisoformat(requested_date)
    except ValueError:
        return error("Enter a valid date.")
    now = local_now()
    with connect_db() as db:
        medicines = [
            medicine_dict(row)
            for row in db.execute(
                """SELECT * FROM medicines
                WHERE user_id=? AND verification_status='Verified'""",
                (user_id,),
            ).fetchall()
        ]
        by_id = {medicine["id"]: medicine for medicine in medicines}
        if target_date >= today:
            pending_rows = db.execute(
                """SELECT doses.id, doses.medicine_id, doses.dose_time
                FROM doses JOIN medicines ON medicines.id=doses.medicine_id
                WHERE doses.dose_date=? AND doses.status='pending' AND medicines.user_id=?""",
                (target_date.isoformat(), user_id),
            ).fetchall()
            for pending in pending_rows:
                medicine = by_id.get(pending["medicine_id"])
                if (
                    not medicine
                    or not schedule_applies(medicine, target_date)
                    or pending["dose_time"] not in medicine["reminder_times"]
                ):
                    db.execute("DELETE FROM doses WHERE id=?", (pending["id"],))
        for medicine in medicines:
            if not schedule_applies(medicine, target_date):
                continue
            for dose_time in medicine["reminder_times"]:
                dose_detail = next(
                    (
                        item for item in medicine["dose_details"]
                        if item["time"] == dose_time
                    ),
                    {},
                )
                db.execute(
                    """INSERT OR IGNORE INTO doses
                    (medicine_id, dose_date, dose_time, time_of_day, meal_relation,
                     medicine_name, medicine_dosage, medicine_instructions, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                    (
                        medicine["id"], target_date.isoformat(), dose_time,
                        dose_detail.get("time_of_day", ""),
                        dose_detail.get("meal_relation", ""),
                        medicine["name"], medicine["dosage"], medicine["instructions"],
                        now.isoformat(timespec="seconds"),
                    ),
                )
                db.execute(
                    """UPDATE doses SET time_of_day=?, meal_relation=?,
                    medicine_name=?, medicine_dosage=?, medicine_instructions=?
                    WHERE medicine_id=? AND dose_date=? AND dose_time=? AND status='pending'""",
                    (
                        dose_detail.get("time_of_day", ""),
                        dose_detail.get("meal_relation", ""),
                        medicine["name"], medicine["dosage"], medicine["instructions"],
                        medicine["id"], target_date.isoformat(), dose_time,
                    ),
                )
        rows = db.execute(
            """SELECT doses.*,
                COALESCE(NULLIF(doses.medicine_name, ''), medicines.name) AS name,
                COALESCE(NULLIF(doses.medicine_dosage, ''), medicines.dosage) AS dosage,
                COALESCE(NULLIF(doses.medicine_instructions, ''), medicines.instructions) AS instructions
            FROM doses JOIN medicines ON medicines.id=doses.medicine_id
            WHERE medicines.user_id=? AND
                (doses.dose_date=? OR substr(doses.snoozed_until, 1, 10)=?)
            ORDER BY COALESCE(NULLIF(doses.snoozed_until, ''), doses.dose_date || 'T' || doses.dose_time)""",
            (user_id, target_date.isoformat(), target_date.isoformat()),
        ).fetchall()
    return jsonify([dict(row) for row in rows])


@app.patch("/api/doses/<int:dose_id>")
def update_dose(dose_id):
    payload = request.get_json(silent=True) or {}
    status = payload.get("status")
    if status not in ("taken", "skipped", "pending"):
        return error("Choose Taken, Skipped, or Pending.")
    now_iso = local_now().isoformat(timespec="seconds")
    if status == "taken":
        supplied_taken_at = _parse_iso_timestamp(payload.get("taken_at"))
        actual_taken_at = supplied_taken_at or now_iso
    else:
        actual_taken_at = ""
    user_id = current_user_id()
    with connect_db() as db:
        cursor = db.execute(
            """UPDATE doses SET status=?, snoozed_until='', actual_taken_at=?, updated_at=?
            WHERE id=? AND medicine_id IN (SELECT id FROM medicines WHERE user_id=?)""",
            (status, actual_taken_at, now_iso, dose_id, user_id),
        )
        if cursor.rowcount == 0:
            return error("Reminder not found.", 404)
        row = db.execute(
            """SELECT * FROM doses WHERE id=? AND medicine_id IN
            (SELECT id FROM medicines WHERE user_id=?)""",
            (dose_id, user_id),
        ).fetchone()
    return jsonify(dict(row))


@app.post("/api/doses/<int:dose_id>/snooze")
def snooze_dose(dose_id):
    payload = request.get_json(silent=True) or {}
    try:
        minutes = int(payload.get("minutes", 5))
    except (TypeError, ValueError):
        return error("Snooze duration must be between 5 and 60 minutes.")
    if not 5 <= minutes <= 60:
        return error("Snooze duration must be between 5 and 60 minutes.")
    now = local_now()
    snoozed_until = (now + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    user_id = current_user_id()
    with connect_db() as db:
        cursor = db.execute(
            """UPDATE doses SET snoozed_until=?, notification_status='pending',
            updated_at=? WHERE id=? AND status='pending' AND medicine_id IN
            (SELECT id FROM medicines WHERE user_id=?)""",
            (snoozed_until, now.isoformat(timespec="seconds"), dose_id, user_id),
        )
        if cursor.rowcount == 0:
            return error("Pending reminder not found.", 404)
        row = db.execute(
            """SELECT * FROM doses WHERE id=? AND medicine_id IN
            (SELECT id FROM medicines WHERE user_id=?)""",
            (dose_id, user_id),
        ).fetchone()
    return jsonify(dict(row))


@app.get("/api/reminder-settings")
def get_reminder_settings_route():
    user_id = current_user_id()
    with connect_db() as db:
        return jsonify(_get_reminder_settings(user_id, db))


@app.put("/api/reminder-settings")
def update_reminder_settings_route():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error("Provide reminder settings.")
    try:
        repeat_interval = int(payload.get("repeat_interval_minutes", 5))
        snooze_minutes = int(payload.get("snooze_minutes", 5))
        max_repeats = int(payload.get("max_repeats", 6))
    except (TypeError, ValueError):
        return error("Reminder interval, snooze duration, and repeat limit must be numbers.")
    if not 1 <= repeat_interval <= 60:
        return error("Repeat interval must be between 1 and 60 minutes.")
    if not 5 <= snooze_minutes <= 60:
        return error("Snooze duration must be between 5 and 60 minutes.")
    if not 1 <= max_repeats <= 24:
        return error("Maximum repeated alerts must be between 1 and 24.")
    quiet_start = str(payload.get("quiet_hours_start", "")).strip()
    quiet_end = str(payload.get("quiet_hours_end", "")).strip()
    hhmm_re = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    if (quiet_start and not hhmm_re.fullmatch(quiet_start)) or (
        quiet_end and not hhmm_re.fullmatch(quiet_end)
    ):
        return error("Quiet hours must use HH:MM 24-hour format.")
    if bool(quiet_start) != bool(quiet_end):
        return error("Set both quiet hours start and end times, or leave both blank.")
    sound_enabled = 1 if payload.get("sound_enabled", True) else 0
    now_iso = local_now().isoformat(timespec="seconds")
    user_id = current_user_id()
    with connect_db() as db:
        db.execute(
            """INSERT INTO reminder_settings
            (user_id, repeat_interval_minutes, snooze_minutes, max_repeats,
             quiet_hours_start, quiet_hours_end, sound_enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                repeat_interval_minutes=excluded.repeat_interval_minutes,
                snooze_minutes=excluded.snooze_minutes,
                max_repeats=excluded.max_repeats,
                quiet_hours_start=excluded.quiet_hours_start,
                quiet_hours_end=excluded.quiet_hours_end,
                sound_enabled=excluded.sound_enabled,
                updated_at=excluded.updated_at""",
            (
                user_id, repeat_interval, snooze_minutes, max_repeats,
                quiet_start, quiet_end, sound_enabled, now_iso,
            ),
        )
        return jsonify(_get_reminder_settings(user_id, db))


@app.get("/api/adherence")
def get_adherence():
    today = local_now().date()
    week_start = (today - timedelta(days=today.weekday())).isoformat()
    month_start = (today - timedelta(days=29)).isoformat()
    today_iso = today.isoformat()
    user_id = current_user_id()
    with connect_db() as db:
        recent_taken = [
            dict(row)
            for row in db.execute(
                """SELECT doses.id, doses.dose_date, doses.dose_time,
                    doses.actual_taken_at, doses.status,
                    COALESCE(NULLIF(doses.medicine_name, ''), medicines.name) AS name,
                    COALESCE(NULLIF(doses.medicine_dosage, ''), medicines.dosage) AS dosage
                FROM doses JOIN medicines ON medicines.id=doses.medicine_id
                WHERE medicines.user_id=? AND doses.status='taken'
                ORDER BY COALESCE(NULLIF(doses.actual_taken_at, ''), doses.updated_at) DESC
                LIMIT 20""",
                (user_id,),
            ).fetchall()
        ]
        return jsonify({
            "today": _adherence_window_summary(db, user_id, today_iso, today_iso),
            "week": _adherence_window_summary(db, user_id, week_start, today_iso),
            "month": _adherence_window_summary(db, user_id, month_start, today_iso),
            "recent_taken": recent_taken,
        })


@app.get("/api/sync/reminders")
def sync_reminders():
    user_id = current_user_id()
    try:
        days = int(request.args.get("days", 7))
    except (TypeError, ValueError):
        days = 7
    days = max(1, min(30, days))
    now = local_now()
    today = now.date()
    end_date = today + timedelta(days=days - 1)
    for offset in range(days):
        _materialize_daily_doses(today + timedelta(days=offset), now)
    with connect_db() as db:
        settings = _get_reminder_settings(user_id, db)
        medicines = []
        for row in db.execute(
            """SELECT * FROM medicines
            WHERE user_id=? AND verification_status='Verified'
            ORDER BY name COLLATE NOCASE""",
            (user_id,),
        ).fetchall():
            item = medicine_dict(row)
            item["next_reminder"] = _next_reminder_for_medicine(item, now)
            medicines.append(item)
        doses = [
            dict(row)
            for row in db.execute(
                """SELECT doses.*,
                    COALESCE(NULLIF(doses.medicine_name, ''), medicines.name) AS name,
                    COALESCE(NULLIF(doses.medicine_dosage, ''), medicines.dosage) AS dosage,
                    COALESCE(NULLIF(doses.medicine_instructions, ''), medicines.instructions) AS instructions
                FROM doses JOIN medicines ON medicines.id=doses.medicine_id
                WHERE medicines.user_id=?
                    AND ((doses.dose_date >= ? AND doses.dose_date <= ?)
                         OR (doses.snoozed_until != '' AND substr(doses.snoozed_until, 1, 10) >= ?))
                ORDER BY doses.dose_date, doses.dose_time""",
                (user_id, today.isoformat(), end_date.isoformat(), today.isoformat()),
            ).fetchall()
        ]
    return jsonify({
        "server_time": now.isoformat(timespec="seconds"),
        "timezone": str(APP_TIMEZONE),
        "settings": settings,
        "medicines": medicines,
        "doses": doses,
    })


@app.post("/api/sync/dose-events")
def sync_dose_events():
    payload = request.get_json(silent=True)
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return error("Provide a list of dose events to synchronize.")
    user_id = current_user_id()
    now = local_now()
    now_iso = now.isoformat(timespec="seconds")
    applied = []
    rejected = []
    with connect_db() as db:
        for entry in events:
            if not isinstance(entry, dict):
                rejected.append({"reason": "Invalid event format."})
                continue
            try:
                dose_id = int(entry.get("dose_id"))
            except (TypeError, ValueError):
                rejected.append({"reason": "Invalid dose_id."})
                continue
            action = str(entry.get("action", "")).strip().lower()
            occurred_at = _parse_iso_timestamp(entry.get("occurred_at")) or now_iso
            row = db.execute(
                """SELECT doses.id, doses.status FROM doses
                JOIN medicines ON medicines.id=doses.medicine_id
                WHERE doses.id=? AND medicines.user_id=?""",
                (dose_id, user_id),
            ).fetchone()
            if not row:
                rejected.append({"dose_id": dose_id, "reason": "Reminder not found."})
                continue
            if action == "taken":
                db.execute(
                    """UPDATE doses SET status='taken', snoozed_until='',
                    actual_taken_at=?, updated_at=? WHERE id=?""",
                    (occurred_at, now_iso, dose_id),
                )
                applied.append({"dose_id": dose_id, "status": "taken", "actual_taken_at": occurred_at})
            elif action == "skipped":
                db.execute(
                    """UPDATE doses SET status='skipped', snoozed_until='',
                    actual_taken_at='', updated_at=? WHERE id=?""",
                    (now_iso, dose_id),
                )
                applied.append({"dose_id": dose_id, "status": "skipped"})
            elif action == "snooze":
                if row["status"] != "pending":
                    rejected.append({"dose_id": dose_id, "reason": "Only pending doses can be snoozed."})
                    continue
                supplied_until = _parse_iso_timestamp(entry.get("snoozed_until"))
                if not supplied_until:
                    try:
                        minutes = int(entry.get("snooze_minutes", 5))
                    except (TypeError, ValueError):
                        minutes = 5
                    minutes = max(5, min(60, minutes))
                    supplied_until = (now + timedelta(minutes=minutes)).isoformat(timespec="seconds")
                db.execute(
                    """UPDATE doses SET snoozed_until=?, notification_status='pending',
                    updated_at=? WHERE id=?""",
                    (supplied_until, now_iso, dose_id),
                )
                applied.append({"dose_id": dose_id, "status": "pending", "snoozed_until": supplied_until})
            elif action == "pending":
                db.execute(
                    """UPDATE doses SET status='pending', snoozed_until='',
                    actual_taken_at='', updated_at=? WHERE id=?""",
                    (now_iso, dose_id),
                )
                applied.append({"dose_id": dose_id, "status": "pending"})
            else:
                rejected.append({"dose_id": dose_id, "reason": f"Unsupported action: {action}"})
    return jsonify({
        "applied": applied,
        "rejected": rejected,
        "server_time": now_iso,
    })


@app.get("/api/history")
def get_history():
    today = local_now().date()
    week_start = date.fromordinal(today.toordinal() - today.weekday()).isoformat()
    user_id = current_user_id()
    with connect_db() as db:
        rows = db.execute(
            """SELECT doses.*,
                COALESCE(NULLIF(doses.medicine_name, ''), medicines.name) AS name,
                COALESCE(NULLIF(doses.medicine_dosage, ''), medicines.dosage) AS dosage
            FROM doses JOIN medicines ON medicines.id=doses.medicine_id
            WHERE medicines.user_id=?
            ORDER BY doses.dose_date DESC, doses.dose_time DESC LIMIT 300""",
            (user_id,),
        ).fetchall()
        totals = db.execute(
            """SELECT
            SUM(CASE WHEN status='taken' THEN 1 ELSE 0 END) AS taken,
            SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) AS skipped,
            SUM(CASE WHEN status IN ('pending','missed') THEN 1 ELSE 0 END) AS pending
            FROM doses WHERE dose_date >= ? AND dose_date <= ?
                AND medicine_id IN (SELECT id FROM medicines WHERE user_id=?)""",
            (week_start, today.isoformat(), user_id),
        ).fetchone()
    return jsonify({"entries": [dict(row) for row in rows], "week": dict(totals)})


class ScannerSetupError(Exception):
    pass


class EasyOCRUnavailableError(ScannerSetupError):
    pass


def _get_easyocr_reader():
    global _OCR_READER, _OCR_LANGUAGES
    try:
        import easyocr  # type: ignore[reportMissingImports]
    except ImportError as exc:
        raise EasyOCRUnavailableError(
            "EasyOCR is not installed. Install the OCR extras with "
            "'pip install -r requirements-ocr.txt'."
        ) from exc

    languages = tuple(
        item.strip()
        for item in os.getenv("MEDIALERT_OCR_LANGUAGES", "en").split(",")
        if item.strip()
    )
    if not languages:
        raise ScannerSetupError("Set MEDIALERT_OCR_LANGUAGES to at least one EasyOCR language code.")
    with _OCR_LOCK:
        if _OCR_READER is None or _OCR_LANGUAGES != languages:
            try:
                _OCR_READER = easyocr.Reader(list(languages), gpu=False, verbose=False)
                _OCR_LANGUAGES = languages
            except Exception as exc:
                raise ScannerSetupError(
                    "EasyOCR could not initialize. Check the selected language and model download access."
                ) from exc
        return _OCR_READER


def _read_easyocr_lines(image, reader, variant):
    try:
        import numpy as np  # type: ignore[reportMissingImports]

        options = {
            "detail": 1,
            "paragraph": False,
            "decoder": "beamsearch",
            "min_size": 8,
            "contrast_ths": 0.08,
            "adjust_contrast": 0.7,
            "text_threshold": 0.6,
            "low_text": 0.3,
            "mag_ratio": 1.3,
        }
        if variant == "prescription-body":
            options.update({
                "decoder": "greedy",
                "min_size": 5,
                "contrast_ths": 0.05,
                "text_threshold": 0.35,
                "low_text": 0.2,
                "mag_ratio": 1.5,
            })
        if variant == "original":
            if image.width > image.height:
                options["rotation_info"] = [90, 180, 270]
        with _OCR_LOCK:
            results = reader.readtext(np.asarray(image), **options)
    except Exception as exc:
        raise ScannerSetupError("EasyOCR could not read this image.") from exc
    lines = []
    for result in results:
        if len(result) < 3 or not str(result[1]).strip():
            continue
        try:
            box = result[0]
            position = round(
                sum(float(point[1]) for point in box)
                / (len(box) * image.height),
                6,
            )
        except (IndexError, TypeError, ValueError, ZeroDivisionError):
            position = None
        lines.append({
            "text": str(result[1]).strip(),
            "confidence": round(float(result[2]), 3),
            "variant": variant,
            "position": position,
        })
    return lines


def _preprocess_ocr_images(image):
    try:
        import cv2  # type: ignore[reportMissingImports]
        import numpy as np  # type: ignore[reportMissingImports]
        from PIL import Image
    except ImportError as exc:
        raise ScannerSetupError(
            "OpenCV is required for prescription image enhancement. Install the OCR extras."
        ) from exc

    gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    binary = cv2.threshold(
        gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU
    )[1]
    foreground_ratio = cv2.countNonZero(binary) / binary.size
    if 0.002 < foreground_ratio < 0.55:
        coordinates = cv2.findNonZero(binary)
        if coordinates is not None:
            angle = cv2.minAreaRect(coordinates)[-1]
            angle = -(90 + angle) if angle < -45 else -angle
            if 0.15 < abs(angle) <= 12:
                center = (gray.shape[1] / 2, gray.shape[0] / 2)
                matrix = cv2.getRotationMatrix2D(center, angle, 1)
                gray = cv2.warpAffine(
                    gray,
                    matrix,
                    (gray.shape[1], gray.shape[0]),
                    flags=cv2.INTER_CUBIC,
                    borderMode=cv2.BORDER_CONSTANT,
                    borderValue=255,
                )

    contrast = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    denoised = cv2.medianBlur(contrast, 3) if min(contrast.shape) >= 3 else contrast
    blurred = cv2.GaussianBlur(denoised, (0, 0), 1.0)
    sharpened = cv2.addWeighted(denoised, 1.5, blurred, -0.5, 0)
    block_size = min(31, min(sharpened.shape))
    if block_size % 2 == 0:
        block_size -= 1
    thresholded = (
        cv2.adaptiveThreshold(
            sharpened,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            block_size,
            9,
        )
        if block_size >= 3 else sharpened
    )

    def to_rgb_pil(gray_image):
        if max(gray_image.shape) < 1400:
            gray_image = cv2.resize(
                gray_image,
                None,
                fx=2,
                fy=2,
                interpolation=cv2.INTER_CUBIC,
            )
        return Image.fromarray(cv2.cvtColor(gray_image, cv2.COLOR_GRAY2RGB))

    return to_rgb_pil(sharpened), to_rgb_pil(thresholded)


def _read_easyocr_variants(image, reader):
    enhanced, thresholded = _preprocess_ocr_images(image)
    return (
        _read_easyocr_lines(image, reader, "original")
        + _read_easyocr_lines(enhanced, reader, "opencv-enhanced")
        + _read_easyocr_lines(thresholded, reader, "adaptive-threshold")
    )


def _compress_ocr_space_image(image):
    from PIL import Image

    for max_dimension in (2000, 1600, 1200, 900, 700):
        resized = image.copy()
        resized.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        for quality in (85, 75, 65, 55):
            output = io.BytesIO()
            resized.save(output, format="JPEG", quality=quality, optimize=True)
            if output.tell() <= 1_000_000:
                return output.getvalue()
    raise ScannerSetupError(
        "This image is too large for cloud scanning. Choose a smaller image or add the medicine manually."
    )


def _read_ocr_space_lines(image):
    api_key = os.getenv("OCR_API_KEY", "").strip()
    if not api_key:
        raise ScannerSetupError(
            "Prescription scanning is unavailable because EasyOCR is not installed and cloud OCR is not configured. You can add the medicine manually."
        )

    image_data = _compress_ocr_space_image(image)
    try:
        response = requests.post(
            "https://api.ocr.space/parse/image",
            files={"file": ("prescription.jpg", image_data, "image/jpeg")},
            data={"language": "eng", "OCREngine": "2"},
            headers={"apikey": api_key},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.Timeout as exc:
        raise ScannerSetupError(
            "Cloud OCR timed out. Please try again or add the medicine manually."
        ) from exc
    except (RequestException, ValueError) as exc:
        raise ScannerSetupError(
            "Cloud OCR is temporarily unavailable. Please try again or add the medicine manually."
        ) from exc

    if not isinstance(payload, dict):
        raise ScannerSetupError(
            "Cloud OCR returned an invalid response. Please try again or add the medicine manually."
        )
    parsed_results = payload.get("ParsedResults")
    if (
        str(payload.get("IsErroredOnProcessing", "false")).casefold() == "true"
        or not isinstance(parsed_results, list)
    ):
        raise ScannerSetupError(
            "Cloud OCR could not read this image. Please try again or add the medicine manually."
        )

    text = "\n".join(
        str(result.get("ParsedText") or "")
        for result in parsed_results
        if isinstance(result, dict)
    )
    return [
        {
            "text": line.strip(),
            "confidence": None,
            "variant": "original",
            "position": None,
        }
        for line in text.splitlines()
        if line.strip()
    ]


def _find_ocr_row_bands(image):
    try:
        import cv2  # type: ignore[reportMissingImports]
        import numpy as np  # type: ignore[reportMissingImports]
    except ImportError as exc:
        raise ScannerSetupError(
            "OpenCV is required for prescription image enhancement. Install the OCR extras."
        ) from exc

    gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    binary = cv2.threshold(
        gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU
    )[1]
    counts = np.count_nonzero(binary, axis=1)
    active_rows = np.flatnonzero(counts > max(20, int(image.width * 0.025)))
    bands = []
    for row in active_rows:
        row = int(row)
        if not bands or row - bands[-1][1] > 8:
            bands.append([row, row])
        else:
            bands[-1][1] = row
    return [
        (start, end)
        for start, end in bands
        if end - start + 1 >= 12
    ]


def _read_easyocr_prescription_body(image, reader, lines):
    from PIL import Image

    rx_positions = [
        float(line["position"])
        for line in lines
        if line.get("position") is not None
        and 0.15 <= float(line["position"]) <= 0.5
        and re.fullmatch(r"\s*r\s*x?\.?\s*", str(line.get("text", "")), re.IGNORECASE)
    ]
    top_ratio = min(0.78, min(rx_positions) + 0.02) if rx_positions else 0.29
    bottom_ratio = min(0.78, top_ratio + 0.36)
    top = int(image.height * top_ratio)
    bottom = int(image.height * bottom_ratio)
    if bottom - top < 40:
        return []

    crop = image.crop((0, top, image.width, bottom))
    bands = _find_ocr_row_bands(crop)
    body_lines = []
    for band_top, band_bottom in bands:
        row_top = max(0, band_top - 8)
        row_bottom = min(crop.height, band_bottom + 9)
        row_crop = crop.crop((0, row_top, crop.width, row_bottom))
        upscaled = row_crop.resize(
            (row_crop.width * 2, row_crop.height * 2),
            Image.Resampling.LANCZOS,
        )
        row_lines = _read_easyocr_lines(upscaled, reader, "prescription-body")
        if not row_lines or max(line["confidence"] for line in row_lines) < 0.6:
            enhanced, thresholded = _preprocess_ocr_images(row_crop)
            row_lines.extend(
                _read_easyocr_lines(enhanced, reader, "prescription-body")
            )
            row_lines.extend(
                _read_easyocr_lines(thresholded, reader, "prescription-body")
            )
        for line in row_lines:
            if line.get("position") is not None:
                line["position"] = round(
                    (
                        top
                        + row_top
                        + float(line["position"]) * row_crop.height
                    ) / image.height,
                    6,
                )
        body_lines.extend(row_lines)
    if not bands:
        upscaled = crop.resize(
            (crop.width * 2, crop.height * 2),
            Image.Resampling.LANCZOS,
        )
        body_lines = _read_easyocr_lines(upscaled, reader, "prescription-body")
        for line in body_lines:
            if line.get("position") is not None:
                line["position"] = round(
                    (top + float(line["position"]) * (bottom - top)) / image.height,
                    6,
                )
    return body_lines


def _group_ocr_text(lines, variant):
    return "\n".join(
        line["text"]
        for line in lines
        if line.get("variant", "original") == variant
    ).strip()


def _ocr_alternatives(lines):
    primary = _group_ocr_text(lines, "original")
    normalize = lambda value: re.sub(r"\s+", " ", value).casefold()
    alternatives = []
    variants = dict.fromkeys(line.get("variant", "original") for line in lines)
    for variant in variants:
        if variant == "original":
            continue
        text = _group_ocr_text(lines, variant)
        if not text or normalize(text) == normalize(primary):
            continue
        confidence = [
            line["confidence"]
            for line in lines
            if line.get("variant") == variant
        ]
        alternatives.append({
            "variant": variant,
            "text": text,
            "confidence": round(sum(confidence) / len(confidence), 3) if confidence else None,
        })
    return alternatives


_MEDICINE_DOSE_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:mg|mcg|μg|ug|g|ml|l|iu|units?|mmol|meq|%|"
    r"tablets?|tabs?|capsules?|caps?|drops?)\b",
    re.IGNORECASE,
)
_MEDICINE_FREQUENCY_RE = re.compile(
    r"\b(?:once|twice|thrice)(?:\s+(?:daily|a\s+day|per\s+day))?\b"
    r"|\b(?:od|bd|bid|tid|tds|qid|hs|sos|prn)\b"
    r"|\b\d+\s*[-/]\s*\d+(?:\s*[-/]\s*\d+){0,2}\b"
    r"|\b\d+\s*(?:times?|x)\s*(?:daily|per\s+day|a\s+day)?\b"
    r"|\b(?:daily|weekly)\b",
    re.IGNORECASE,
)
_MEDICINE_DURATION_RE = re.compile(
    r"\b(?:for\s+|x\s*|×\s*)?(?P<duration>\d+\s*(?:days?|weeks?|months?))\b",
    re.IGNORECASE,
)
_MEDICINE_FORM_PREFIX_RE = re.compile(
    r"^\s*(?:rx|tab(?:let)?s?|cap(?:sule)?s?|syp(?:rup)?|inj(?:ection)?|"
    r"drops?|cream|ointment|gel|susp(?:ension)?)\.?\s+",
    re.IGNORECASE,
)
_NON_MEDICINE_METADATA_WORDS = {
    "address", "age", "an", "clinic", "date", "doctor", "dob", "dr", "hospital",
    "line", "mobile", "mr", "mrs", "ms", "name", "not", "original", "patient",
    "phone", "prescription", "prof", "r", "rx", "sex", "signature",
}
_MEDICINE_NAME_STOP_WORDS = {
    "after", "before", "daily", "food", "for", "morning", "night", "once",
    "itab", "ltab", "tab", "tabs", "take", "tablet", "tablets", "twice",
    "weekly", "with",
}


def _extract_medicine_candidates(lines, regions=()):
    candidates = []
    seen = {}

    def add_line(line, force_name=False):
        text = str(line.get("text", "")).strip()
        if not text:
            return
        line_confidence = line.get("confidence")
        confidence = (
            None
            if "confidence" in line and line_confidence is None
            else round(float(line_confidence or 0), 3)
        )
        dose = _MEDICINE_DOSE_RE.search(text)
        frequency = _MEDICINE_FREQUENCY_RE.search(text)
        duration = _MEDICINE_DURATION_RE.search(text)
        form_prefix = _MEDICINE_FORM_PREFIX_RE.match(text)
        if not force_name and not any((dose, frequency, duration, form_prefix)):
            return

        name_end = min(
            (match.start() for match in (dose, frequency, duration) if match),
            default=len(text),
        )
        name_text = text[:name_end]
        name_text = re.sub(r"^\s*(?:\d{1,2}\s*[.)]\s*)+", "", name_text)
        if force_name:
            name_text = re.sub(r"^\s*\d{1,3}\s+", "", name_text)
        if form_prefix:
            name_text = _MEDICINE_FORM_PREFIX_RE.sub("", name_text, count=1)
        if force_name and not dose:
            name_text = re.sub(
                r"(?:\s+[lI1][oO0][mM][gG]|\d[\w.,/}]*$)\s*$",
                "",
                name_text,
                flags=re.IGNORECASE,
            ).rstrip()
        name_words = re.findall(r"[A-Za-z][A-Za-z0-9-]*", name_text)
        if any(
            word.casefold() in _NON_MEDICINE_METADATA_WORDS
            or word.casefold() in _MEDICINE_NAME_STOP_WORDS
            for word in name_words
        ):
            return
        name = name_text.strip(" \t\r\n.,;:-")
        if not name and not form_prefix:
            return
        if name and not any(character.isalpha() for character in name):
            return
        if force_name and (
            re.fullmatch(r"\s*\d{1,3}\s*[|/\\-]\s*[A-Za-z]\s*", text)
            or not any(character.isalpha() for character in name)
            or float(line_confidence or 0) < 0.05
            or (
                len(re.sub(r"[^A-Za-z0-9]", "", name)) < 3
                and not re.fullmatch(r"[A-Za-z]\d+", name)
            )
        ):
            return
        key = tuple(
            value.casefold()
            for value in (name, dose.group(0) if dose else "",
                          frequency.group(0) if frequency else "",
                          duration.group(0) if duration else "")
        )
        existing = seen.get(key)
        if existing is not None:
            if confidence is not None:
                existing["confidence"] = max(existing["confidence"] or 0, confidence)
            return
        candidate = {
            "name": name,
            "dosage": dose.group(0) if dose else "",
            "frequency": frequency.group(0) if frequency else "",
            "duration": duration.group(0).strip() if duration else "",
            "confidence": confidence,
            "verification": "Needs verification",
        }
        seen[key] = candidate
        candidates.append(candidate)

    ordered_lines = sorted(
        enumerate(lines),
        key=lambda item: (
            item[1].get("position") is None,
            item[1].get("position") or 0,
            item[0],
        ),
    )
    for _, line in ordered_lines:
        body_line = line.get("variant") == "prescription-body"
        if body_line and re.fullmatch(r"\s*[A-Za-z0-9]\s*[.)]\s*", str(line.get("text", ""))):
            continue
        add_line(line, force_name=body_line)

    medicine_name_labels = {
        "drug_name", "medicine_name", "medication_name", "tablet_name",
    }
    for region in regions:
        label = str(region.get("field", "")).casefold().replace(" ", "_")
        if label not in medicine_name_labels:
            continue
        confidence = region.get("ocr_confidence")
        for text in str(region.get("text", "")).splitlines():
            add_line({
                "text": text,
                "confidence": confidence,
                "variant": "YOLO region",
            }, force_name=True)

    return candidates


def _get_yolo_model():
    global _YOLO_MODEL, _YOLO_MODEL_PATH
    configured_path = os.getenv("MEDIALERT_YOLO_MODEL", "").strip()
    if not configured_path:
        return None
    model_path = Path(configured_path).expanduser()
    if not model_path.is_file():
        raise ScannerSetupError(
            "MEDIALERT_YOLO_MODEL must point to an existing YOLOv11 model file trained for prescription regions."
        )
    try:
        from ultralytics import YOLO  # type: ignore[reportMissingImports]
    except ImportError as exc:
        raise ScannerSetupError(
            "YOLOv11 is not installed. Install the OCR extras with "
            "'pip install -r requirements-ocr.txt'."
        ) from exc
    resolved_path = str(model_path.resolve())
    with _YOLO_LOCK:
        if _YOLO_MODEL is None or _YOLO_MODEL_PATH != resolved_path:
            try:
                _YOLO_MODEL = YOLO(resolved_path)
                _YOLO_MODEL_PATH = resolved_path
            except Exception as exc:
                raise ScannerSetupError(
                    "The configured YOLOv11 weights could not be loaded."
                ) from exc
        return _YOLO_MODEL


def _read_yolo_regions(image, reader):
    model = _get_yolo_model()
    if model is None:
        return [], "YOLOv11 weights are not configured; only full-page OCR was used."

    try:
        import numpy as np  # type: ignore[reportMissingImports]

        with _YOLO_LOCK:
            predictions = model.predict(np.asarray(image), verbose=False)
    except Exception as exc:
        raise ScannerSetupError("YOLOv11 could not analyze this image.") from exc

    regions = []
    for prediction in predictions:
        names = prediction.names
        for box in prediction.boxes:
            class_id = int(box.cls[0])
            label = str(names[class_id] if isinstance(names, dict) else names[class_id])
            left, top, right, bottom = [
                int(round(value)) for value in box.xyxy[0].tolist()
            ]
            left = max(0, min(left, image.width))
            right = max(0, min(right, image.width))
            top = max(0, min(top, image.height))
            bottom = max(0, min(bottom, image.height))
            if right <= left or bottom <= top:
                continue
            lines = _read_easyocr_variants(
                image.crop((left, top, right, bottom)), reader
            )
            primary_lines = [
                line for line in lines if line.get("variant") == "original"
            ]
            alternatives = _ocr_alternatives(lines)
            regions.append({
                "field": label,
                "text": "\n".join(line["text"] for line in primary_lines),
                "alternatives": [item["text"] for item in alternatives],
                "detection_confidence": round(float(box.conf[0]), 3),
                "ocr_confidence": max(
                    (line["confidence"] for line in primary_lines), default=None
                ),
            })
    return regions, "YOLOv11 regions are detection candidates only; verify them against the original."


@app.post("/api/scan")
def scan_prescription():
    upload = request.files.get("image")
    if not upload or not upload.filename:
        return error("Choose or capture a prescription image.")
    if upload.mimetype not in ("image/jpeg", "image/png", "image/webp", "image/bmp"):
        return error("Upload a JPG, PNG, WEBP, or BMP image.")
    try:
        from PIL import Image, ImageOps

        with Image.open(upload.stream) as source:
            source.verify()
        upload.stream.seek(0)
        with Image.open(upload.stream) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.load()
        image.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
        try:
            reader = _get_easyocr_reader()
        except EasyOCRUnavailableError:
            reader = None
            lines = _read_ocr_space_lines(image)
            regions = []
        else:
            lines = _read_easyocr_variants(image, reader)
            regions, _ = _read_yolo_regions(image, reader)
        medicine_candidates = _extract_medicine_candidates(lines, regions)
        if reader is not None and not any(
            candidate["name"].strip() for candidate in medicine_candidates
        ):
            body_lines = _read_easyocr_prescription_body(image, reader, lines)
            body_candidates = _extract_medicine_candidates(body_lines)
            if body_candidates:
                medicine_candidates = body_candidates
    except ImportError:
        return error("Image processing dependencies are missing. Install requirements-ocr.txt.", 503)
    except ScannerSetupError as exc:
        return error(str(exc), 503)
    except Exception:
        app.logger.exception("Prescription image processing failed")
        return error("The image could not be processed. Try a clear JPG or PNG image.", 422)

    user_id = current_user_id()
    with connect_db() as db:
        cursor = db.execute(
            "INSERT INTO prescriptions (user_id, created_at) VALUES (?, ?)",
            (user_id, local_now().isoformat(timespec="seconds")),
        )
        prescription_id = cursor.lastrowid
    return jsonify({
        "prescription_id": prescription_id,
        "medicine_candidates": medicine_candidates,
    })


@app.get("/api/medicine-catalog")
def medicine_catalog():
    name = request.args.get("name", "").strip()
    if not name or len(name) > 100:
        return error("Enter a medicine name (up to 100 characters).")
    if re.search(r'["\\\x00-\x1f]', name):
        return error("Medicine name contains unsupported characters.")
    try:
        matches = find_fda_medicine_matches(name)
    except HTTPError as exc:
        if exc.code == 404:
            matches = []
        else:
            return fda_error_response(exc)
    except (URLError, TimeoutError, json.JSONDecodeError):
        return fda_error_response(None)

    requested_name = re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()
    exact_matches = []
    possible_matches = []
    seen = set()
    for match in matches:
        normalized = re.sub(r"[^a-z0-9]+", " ", match.casefold()).strip()
        if normalized in seen:
            continue
        seen.add(normalized)
        if normalized == requested_name:
            exact_matches.append(match)
        else:
            possible_matches.append(match)
    return jsonify({
        "exact_matches": exact_matches,
        "possible_matches": possible_matches,
    })


def find_fda_medicine_matches(name):
    url = (
        "https://api.fda.gov/drug/label.json?search="
        + quote(f'openfda.brand_name:"{name}" OR openfda.generic_name:"{name}"', safe="")
        + "&limit=20"
    )
    req = Request(url, headers={"User-Agent": "CNR-MediAlert/1.0"})
    with urlopen(req, timeout=8) as response:
        data = json.loads(response.read().decode("utf-8"))
    return [
        str(label)
        for result in data.get("results", [])
        for field in ("brand_name", "generic_name")
        for label in result.get("openfda", {}).get(field, [])
        if str(label).strip()
    ]


@app.get("/api/medicine-info")
def medicine_info():
    name = request.args.get("name", "").strip()
    if not name or len(name) > 100:
        return error("Enter a medicine name (up to 100 characters).")
    if re.search(r'["\\\x00-\x1f]', name):
        return error("Medicine name contains unsupported characters.")
    try:
        result = find_fda_label(name)
    except HTTPError as exc:
        return fda_error_response(exc)
    except (URLError, TimeoutError, json.JSONDecodeError):
        return fda_error_response(None)
    except LookupError as exc:
        return error(str(exc), 404)
    fields = {
        "uses": "indications_and_usage",
        "precautions": "warnings",
        "side_effects": "adverse_reactions",
        "storage": "storage_and_handling",
        "food_instructions": "food_effect",
    }
    information = {
        key: " ".join(result.get(source, []))[:1800] if result.get(source) else "Not listed in this label."
        for key, source in fields.items()
    }
    information["medicine"] = name
    information["match_status"] = "Exact brand or generic name match"
    information["source"] = "U.S. FDA drug labeling (openFDA)"
    information["source_url"] = "https://open.fda.gov/apis/drug/label/"
    return jsonify(information)


def find_fda_label(name):
    url = (
        "https://api.fda.gov/drug/label.json?search="
        + quote(f'openfda.brand_name:"{name}" OR openfda.generic_name:"{name}"', safe="")
        + "&limit=5"
    )
    req = Request(url, headers={"User-Agent": "CNR-MediAlert/1.0"})
    with urlopen(req, timeout=8) as response:
        data = json.loads(response.read().decode("utf-8"))
    requested_name = re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()
    for result in data.get("results", []):
        openfda = result.get("openfda", {})
        labels = [
            label
            for field in ("brand_name", "generic_name")
            for label in openfda.get(field, [])
        ]
        if any(
            re.sub(r"[^a-z0-9]+", " ", label.casefold()).strip() == requested_name
            for label in labels
        ):
            return result
    if not data.get("results"):
        raise LookupError("No matching FDA drug label was found for this medicine name.")
    raise LookupError(
        "FDA returned only possible similar-name results. No medicine information was shown; verify the exact name with a pharmacist."
    )


def fda_error_response(exc):
    if isinstance(exc, HTTPError) and exc.code == 404:
        return error("No matching FDA drug label was found for this medicine name.", 404)
    if isinstance(exc, HTTPError):
        return error("The FDA label service is temporarily unavailable. Try again later.", 502)
    return error("No verified information could be retrieved right now. Try again later or ask a pharmacist.", 502)


SAFE_CHAT_ANSWERS = {
    "before food": "“Before food” means before a meal, but the exact interval can vary by medicine. Follow the prescription label or confirm with your pharmacist.",
    "after food": "“After food” means after eating. Follow the exact instructions on your prescription, and ask your pharmacist if the timing is unclear.",
    "unclear": "Do not rely on unclear handwriting or OCR guesses. Contact the prescribing doctor or pharmacist to verify the medicine and directions before adding it.",
    "scan": "Open Prescription Scanner and upload an image. Review each candidate row against the original, correct or remove false detections, and add any missing medicine manually. Verify every row before continuing to the medicine form. Confirm the prescription details and choose reminder times yourself; no scan result is automatically confirmed.",
    "history": "Open History & Reports to review recorded Taken, Skipped, Pending, and Missed reminders and the weekly summary.",
    "add": "Open My Medicines and choose Add medicine. Enter the prescription exactly as verified, choose reminder times yourself, and confirm before saving.",
    "reminder": "Open Medicine Reminders to review today's schedule. Use Taken, Skipped, or Pending to record each reminder.",
}


@app.post("/api/chat")
def chat():
    payload = request.get_json(silent=True) or {}
    question = str(payload.get("message", "")).strip()
    if not question or len(question) > 1000:
        return error("Enter a question of up to 1000 characters.")

    use_question = re.search(
        r"\bwhat\s+(?:is|are)\s+(.+?)\s+(?:generally\s+)?used\s+for[?.!]*$",
        question,
        re.IGNORECASE,
    )
    if use_question:
        medicine_name = use_question.group(1).strip(" \t\r\n.,?!")
        if medicine_name.casefold() in ("this medicine", "my medicine", "the medicine"):
            return jsonify({
                "answer": "Please enter the medicine's name in Medicine Information to check an available FDA label. I can't identify a medicine from context.",
                "source": "CNR MediAlert help",
            })
        if not medicine_name or len(medicine_name) > 100:
            return error("Enter a medicine name of up to 100 characters.")
        if re.search(r'["\\\x00-\x1f]', medicine_name):
            return error("Medicine name contains unsupported characters.")
        try:
            label = find_fda_label(medicine_name)
        except HTTPError as exc:
            return fda_error_response(exc)
        except (URLError, TimeoutError, json.JSONDecodeError):
            return fda_error_response(None)
        except LookupError as exc:
            return error(str(exc), 404)
        uses = " ".join(label.get("indications_and_usage", []))
        if not uses:
            uses = "This FDA label does not list a general use."
        return jsonify({
            "answer": (
                f"Available FDA label information for {medicine_name}: {uses[:1800]} "
                "This is general label information, not personal medical advice. Confirm with your doctor or pharmacist."
            ),
            "source": "U.S. FDA drug labeling (openFDA)",
        })

    key = os.getenv("MEDIALERT_AI_API_KEY")
    if key:
        base_url = os.getenv("MEDIALERT_AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("MEDIALERT_AI_MODEL", "gpt-4o-mini")
        body = json.dumps({
            "model": model,
            "temperature": 0.2,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are the CNR MediAlert general-use assistant. Give simple, general education and "
                        "application help only. Never diagnose, prescribe, recommend a medicine, infer facts "
                        "about a specific medicine, or recommend starting/stopping/changing doses or timing. "
                        "Do not treat OCR as reliable. If a prescription is unclear, tell the user to verify "
                        "with their doctor or pharmacist before acting. For personal medical advice, direct "
                        "them to a clinician or pharmacist. Do not claim to be a clinician."
                    ),
                },
                {"role": "user", "content": question},
            ],
        }).encode("utf-8")
        try:
            req = Request(
                f"{base_url}/chat/completions",
                data=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8"))
            answer = data["choices"][0]["message"]["content"].strip()
            return jsonify({"answer": answer, "source": "AI-generated general guidance"})
        except Exception:
            app.logger.exception("Configured AI service request failed")
            return error("The AI assistant is temporarily unavailable. Please try again.", 502)

    lowered = question.casefold()
    for keyword, answer in SAFE_CHAT_ANSWERS.items():
        if keyword in lowered:
            return jsonify({"answer": answer, "source": "CNR MediAlert help"})
    return jsonify({
        "answer": (
            "I can help with general app use, but I can't verify medicine-specific uses or give personal "
            "medical advice. Use Medicine Information to check an available FDA label, or ask your doctor "
            "or pharmacist."
        ),
        "source": "CNR MediAlert help",
    })


@app.errorhandler(413)
def file_too_large(exc):
    del exc
    return error("Image is too large. Please upload a file smaller than 8 MB.", 413)


_register_postgres_error_handler()
init_db()

if __name__ == "__main__":
    start_notification_scheduler()
    app.run(debug=os.getenv("FLASK_DEBUG") == "1", use_reloader=False)
