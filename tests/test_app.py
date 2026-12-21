import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

import app as medialert


class MediAlertApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        medialert.DATABASE = Path(self.temp_dir.name) / "test.sqlite3"
        medialert.init_db()
        medialert.app.config.update(TESTING=True)
        self.client = medialert.app.test_client()
        registration = self.client.post(
            "/api/auth/register",
            json={"name": "Demo User", "pin": "1234"},
        )
        self.assertEqual(registration.status_code, 201, registration.get_json())
        self.user_id = str(registration.get_json()["user"]["id"])

    def tearDown(self):
        self.temp_dir.cleanup()

    def medicine_payload(self, **overrides):
        payload = {
            "name": "Demo medicine",
            "dosage": "1 tablet",
            "frequency": "Once daily",
            "duration": "5 days",
            "instructions": "After food",
            "start_date": date.today().isoformat(),
            "end_date": "",
            "schedule_type": "daily",
            "reminder_times": ["23:59"],
            "weekdays": [],
            "custom_dates": [],
            "confirmed": True,
            "verified": True,
        }
        payload.update(overrides)
        return payload

    def create_medicine(self, **overrides):
        response = self.client.post(
            "/api/medicines", json=self.medicine_payload(**overrides)
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def test_api_requires_login_and_pin_is_hashed(self):
        unauthenticated = medialert.app.test_client()
        self.assertEqual(unauthenticated.get("/").status_code, 200)
        self.assertEqual(unauthenticated.get("/api/medicines").status_code, 401)

        with medialert.connect_db() as db:
            user = db.execute(
                "SELECT pin_hash FROM users WHERE id=?",
                (self.user_id,),
            ).fetchone()
        self.assertNotEqual(user["pin_hash"], "1234")

        self.client.post("/api/auth/logout", json={})
        login = self.client.post(
            "/api/auth/login",
            json={"name": "demo user", "pin": "1234"},
        )
        self.assertEqual(login.status_code, 200, login.get_json())
        self.assertTrue(login.get_json()["authenticated"])

    def test_registration_validates_pin_and_duplicate_name(self):
        invalid_pin = self.client.post(
            "/api/auth/register",
            json={"name": "Other User", "pin": "12"},
        )
        self.assertEqual(invalid_pin.status_code, 400)
        duplicate = self.client.post(
            "/api/auth/register",
            json={"name": "demo user", "pin": "5678"},
        )
        self.assertEqual(duplicate.status_code, 409)

    def test_accounts_cannot_read_or_change_each_others_medicines(self):
        medicine = self.create_medicine(
            name="Account A medicine",
            duration="",
            reminder_times=["23:59"],
        )
        dose = self.client.get(
            f"/api/reminders?date={date.today().isoformat()}"
        ).get_json()[0]

        other_client = medialert.app.test_client()
        registration = other_client.post(
            "/api/auth/register",
            json={"name": "Account B", "pin": "5678"},
        )
        self.assertEqual(registration.status_code, 201)
        self.assertEqual(other_client.get("/api/medicines").get_json(), [])
        self.assertEqual(
            other_client.get(f"/api/reminders?date={date.today().isoformat()}").get_json(),
            [],
        )
        self.assertEqual(other_client.get("/api/history").get_json()["entries"], [])
        self.assertEqual(
            other_client.patch(
                f"/api/doses/{dose['id']}",
                json={"status": "taken"},
            ).status_code,
            404,
        )
        self.assertEqual(
            other_client.delete(f"/api/medicines/{medicine['id']}").status_code,
            404,
        )
        self.assertEqual(len(self.client.get("/api/medicines").get_json()), 1)

    def test_saving_medicine_requires_explicit_confirmation(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(confirmed=False),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/medicines").get_json(), [])

    def test_saving_medicine_requires_explicit_verification(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(verified=False),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/medicines").get_json(), [])

    def test_duplicate_name_is_rejected_for_same_prescription(self):
        with medialert.connect_db() as db:
            prescription_id = db.execute(
                "INSERT INTO prescriptions (user_id, created_at) VALUES (?, ?)",
                (self.user_id, medialert.local_now().isoformat(timespec="seconds")),
            ).lastrowid
        payload = self.medicine_payload(prescription_id=prescription_id)
        self.assertEqual(self.client.post("/api/medicines", json=payload).status_code, 201)
        duplicate = self.client.post("/api/medicines", json=payload)
        self.assertEqual(duplicate.status_code, 409)

    def test_weekly_and_custom_schedules_only_create_selected_dates(self):
        monday = date.today() + timedelta(days=(7 - date.today().weekday()) % 7)
        tuesday = monday + timedelta(days=1)
        self.create_medicine(
            name="Weekly medicine",
            schedule_type="weekly",
            weekdays=[0],
            start_date=monday.isoformat(),
            reminder_times=["09:30"],
        )
        self.create_medicine(
            name="Custom medicine",
            schedule_type="custom",
            custom_dates=[tuesday.isoformat()],
            start_date=monday.isoformat(),
            reminder_times=["10:30"],
        )

        monday_reminders = self.client.get(
            f"/api/reminders?date={monday.isoformat()}"
        ).get_json()
        tuesday_reminders = self.client.get(
            f"/api/reminders?date={tuesday.isoformat()}"
        ).get_json()
        self.assertEqual([item["name"] for item in monday_reminders], ["Weekly medicine"])
        self.assertEqual(
            {item["name"] for item in tuesday_reminders},
            {"Custom medicine"},
        )

    def test_reminders_keep_user_confirmed_time_of_day_and_food_instructions(self):
        medicine = self.create_medicine(
            name="Scheduled medicine",
            duration="",
            reminder_times=["07:30", "13:00", "21:00"],
            dose_details=[
                {"time": "07:30", "time_of_day": "morning", "meal_relation": "before_food"},
                {"time": "13:00", "time_of_day": "afternoon", "meal_relation": "after_food"},
                {"time": "21:00", "time_of_day": "night", "meal_relation": "not_specified"},
            ],
        )
        self.assertEqual(len(medicine["dose_details"]), 3)
        reminders = self.client.get(
            f"/api/reminders?date={date.today().isoformat()}"
        ).get_json()
        details = {item["dose_time"]: item for item in reminders}
        self.assertEqual(details["07:30"]["time_of_day"], "morning")
        self.assertEqual(details["07:30"]["meal_relation"], "before_food")
        self.assertEqual(details["13:00"]["meal_relation"], "after_food")
        self.assertEqual(details["21:00"]["meal_relation"], "not_specified")

    def test_explicit_schedule_details_must_cover_every_reminder_time(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(
                duration="",
                reminder_times=["09:00"],
                dose_details=[{
                    "time": "09:00",
                    "time_of_day": "",
                    "meal_relation": "not_specified",
                }],
            ),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("morning, afternoon, or night", response.get_json()["error"])

    def test_history_keeps_dose_details_after_medicine_is_edited(self):
        medicine = self.create_medicine()
        reminders = self.client.get(
            f"/api/reminders?date={date.today().isoformat()}"
        ).get_json()
        self.assertEqual(len(reminders), 1)

        update = self.medicine_payload(
            name="Renamed medicine",
            dosage="2 tablets",
            reminder_times=["23:58"],
        )
        self.assertEqual(
            self.client.put(
                f"/api/medicines/{medicine['id']}", json=update
            ).status_code,
            200,
        )
        history = self.client.get("/api/history").get_json()["entries"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["name"], "Demo medicine")
        self.assertEqual(history[0]["dosage"], "1 tablet")

    def test_dose_status_is_recorded_and_invalid_status_is_rejected(self):
        self.create_medicine()
        reminder = self.client.get(
            f"/api/reminders?date={date.today().isoformat()}"
        ).get_json()[0]

        response = self.client.patch(
            f"/api/doses/{reminder['id']}", json={"status": "taken"}
        )
        self.assertEqual(response.get_json()["status"], "taken")
        invalid = self.client.patch(
            f"/api/doses/{reminder['id']}", json={"status": "changed-dose"}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            self.client.get("/api/history").get_json()["week"]["taken"], 1
        )

    def test_snooze_persists_a_local_follow_up_time(self):
        self.create_medicine(reminder_times=["23:59"])
        reminder = self.client.get(
            f"/api/reminders?date={medialert.local_now().date().isoformat()}"
        ).get_json()[0]
        response = self.client.post(
            f"/api/doses/{reminder['id']}/snooze",
            json={"minutes": 10},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["snoozed_until"])
        invalid = self.client.post(
            f"/api/doses/{reminder['id']}/snooze",
            json={"minutes": 2},
        )
        self.assertEqual(invalid.status_code, 400)

    def test_local_alarm_repeats_until_actioned_and_pauses_for_snooze(self):
        now = medialert.local_now().replace(second=0, microsecond=0)
        due_time = (now - timedelta(minutes=1)).strftime("%H:%M")
        self.create_medicine(start_date=now.date().isoformat(), reminder_times=[due_time])
        reminder = self.client.get(
            f"/api/reminders?date={now.date().isoformat()}"
        ).get_json()[0]
        medialert._LOCAL_ALARM_LAST_AT = None
        self.addCleanup(setattr, medialert, "_LOCAL_ALARM_LAST_AT", None)

        with patch.object(medialert, "_is_windows", return_value=True), patch.object(
            medialert, "_play_local_alarm"
        ) as play_alarm:
            medialert.process_local_alarms(now)
            medialert.process_local_alarms(now + timedelta(seconds=10))
            self.assertEqual(play_alarm.call_count, 1)

            medialert.process_local_alarms(now + timedelta(seconds=31))
            self.assertEqual(play_alarm.call_count, 2)

            snooze = self.client.post(
                f"/api/doses/{reminder['id']}/snooze",
                json={"minutes": 10},
            )
            self.assertEqual(snooze.status_code, 200)
            medialert.process_local_alarms(now + timedelta(seconds=40))
            self.assertEqual(play_alarm.call_count, 2)

            medialert.process_local_alarms(now + timedelta(minutes=11))
            self.assertEqual(play_alarm.call_count, 3)

            taken = self.client.patch(
                f"/api/doses/{reminder['id']}",
                json={"status": "taken"},
            )
            self.assertEqual(taken.status_code, 200)
            medialert.process_local_alarms(now + timedelta(minutes=12))
            self.assertEqual(play_alarm.call_count, 3)

    @unittest.skipUnless(os.name == "nt", "Windows system sounds are only available on Windows")
    def test_local_alarm_uses_windows_exclamation_sound(self):
        import winsound

        with patch("winsound.MessageBeep") as play_sound:
            medialert._play_local_alarm()

        play_sound.assert_called_once_with(winsound.MB_ICONEXCLAMATION)

    def test_background_push_event_is_sent_once_and_survives_reinitialization(self):
        now = medialert.local_now().replace(second=0, microsecond=0)
        due_time = (now - timedelta(minutes=1)).strftime("%H:%M")
        self.create_medicine(
            start_date=now.date().isoformat(),
            reminder_times=[due_time],
        )
        subscription = {
            "endpoint": "https://push.example.test/subscription",
            "keys": {"p256dh": "public", "auth": "auth"},
        }
        with medialert.connect_db() as db:
            db.execute(
                """INSERT INTO push_subscriptions
                (user_id, endpoint, subscription_json, created_at)
                VALUES (?, ?, ?, ?)""",
                (
                    self.user_id, subscription["endpoint"], json.dumps(subscription),
                    now.isoformat(timespec="seconds"),
                ),
            )
        environment = {
            "MEDIALERT_VAPID_PUBLIC_KEY": "public",
            "MEDIALERT_VAPID_PRIVATE_KEY": "private",
            "MEDIALERT_VAPID_SUBJECT": "mailto:test@example.test",
        }
        with patch.dict(os.environ, environment), patch("pywebpush.webpush") as send:
            medialert.process_due_notifications(now)
            medialert.init_db()
            medialert.process_due_notifications(now)
        self.assertEqual(send.call_count, 1)
        with medialert.connect_db() as db:
            event = db.execute("SELECT status FROM notification_events").fetchone()
        self.assertEqual(event["status"], "sent")

    def test_push_is_sent_only_to_the_medicine_owners_account(self):
        now = medialert.local_now().replace(second=0, microsecond=0)
        due_time = (now - timedelta(minutes=1)).strftime("%H:%M")
        self.create_medicine(
            name="Account A medicine",
            duration="",
            start_date=now.date().isoformat(),
            reminder_times=[due_time],
        )
        subscription_a = {
            "endpoint": "https://push-a.example.test/subscription",
            "keys": {"p256dh": "public-a", "auth": "auth-a"},
        }
        self.assertEqual(
            self.client.post("/api/push/subscriptions", json=subscription_a).status_code,
            200,
        )

        account_b = medialert.app.test_client()
        self.assertEqual(
            account_b.post(
                "/api/auth/register",
                json={"name": "Account B", "pin": "5678"},
            ).status_code,
            201,
        )
        account_b.post(
            "/api/medicines",
            json=self.medicine_payload(
                name="Account B medicine",
                duration="",
                start_date=now.date().isoformat(),
                reminder_times=[due_time],
            ),
        )
        subscription_b = {
            "endpoint": "https://push-b.example.test/subscription",
            "keys": {"p256dh": "public-b", "auth": "auth-b"},
        }
        self.assertEqual(
            account_b.post("/api/push/subscriptions", json=subscription_b).status_code,
            200,
        )

        environment = {
            "MEDIALERT_VAPID_PUBLIC_KEY": "public",
            "MEDIALERT_VAPID_PRIVATE_KEY": "private",
            "MEDIALERT_VAPID_SUBJECT": "mailto:test@example.test",
        }
        with patch.dict(os.environ, environment), patch("pywebpush.webpush") as send:
            medialert.process_due_notifications(now)

        deliveries = {
            (
                call.kwargs["subscription_info"]["endpoint"],
                json.loads(call.kwargs["data"])["title"],
            )
            for call in send.call_args_list
        }
        self.assertEqual(
            deliveries,
            {
                (subscription_a["endpoint"], "Medicine reminder: Account A medicine"),
                (subscription_b["endpoint"], "Medicine reminder: Account B medicine"),
            },
        )

    def test_push_is_disabled_without_vapid_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                self.client.get("/api/push/config").get_json(),
                {"enabled": False, "public_key": ""},
            )
        worker = self.client.get("/service-worker.js")
        self.assertEqual(worker.status_code, 200)
        self.assertIn(b"notificationclick", worker.data)
        worker.close()

    def test_invalid_reminder_time_is_rejected(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(reminder_times=["24:00"]),
        )
        self.assertEqual(response.status_code, 400)

    def test_blank_prescription_fields_can_be_saved_without_creating_reminders(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(
                dosage="",
                frequency="",
                duration="",
                reminder_times=[],
            ),
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["dosage"], "")
        self.assertEqual(response.get_json()["frequency"], "")
        self.assertEqual(
            self.client.get(f"/api/reminders?date={date.today().isoformat()}").get_json(),
            [],
        )

    def test_confirmed_medicine_without_reminders_is_not_marked_as_taken(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(
                name="Paracetamol",
                dosage="650 mg",
                frequency="OD",
                duration="",
                reminder_times=[],
            ),
        )

        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["verification_status"], "Verified")
        self.assertEqual(response.get_json()["reminder_times"], [])
        self.assertEqual(
            self.client.get(f"/api/reminders?date={date.today().isoformat()}").get_json(),
            [],
        )
        self.assertEqual(self.client.get("/api/history").get_json()["entries"], [])

    def test_duration_limits_reminders_to_the_prescribed_day_count(self):
        self.create_medicine(duration="2 days", reminder_times=["09:00"])
        for offset, expected_count in ((0, 1), (1, 1), (2, 0)):
            target = date.today() + timedelta(days=offset)
            reminders = self.client.get(f"/api/reminders?date={target.isoformat()}").get_json()
            self.assertEqual(len(reminders), expected_count)

    def test_unparseable_duration_requires_a_reviewed_end_date(self):
        response = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(duration="one month"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("reviewed end date", response.get_json()["error"])

    def test_home_and_safe_chat_fallback_are_available(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)
        self.assertIn("prescription from your gallery", html)
        self.assertIn("Scan prescription", html)
        self.assertIn('type="file" accept="image/*" required', html)
        self.assertIn("from your gallery", html)
        self.assertIn("Medicine Name", html)
        self.assertIn("Medication dashboard", html)
        response = self.client.post(
            "/api/chat", json={"message": "What does before food mean?"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("pharmacist", response.get_json()["answer"])

    @patch("app.find_fda_label")
    def test_chat_uses_verified_label_for_medicine_use_questions(self, find_label):
        find_label.return_value = {
            "openfda": {"generic_name": ["aspirin"]},
            "indications_and_usage": ["Label-listed use."],
        }
        response = self.client.post(
            "/api/chat",
            json={"message": "What is aspirin generally used for?"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["source"], "U.S. FDA drug labeling (openFDA)")
        self.assertIn("Label-listed use.", response.get_json()["answer"])
        find_label.assert_called_once_with("aspirin")

    def test_chat_will_not_guess_which_medicine_the_user_means(self):
        response = self.client.post(
            "/api/chat",
            json={"message": "What is this medicine generally used for?"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("enter the medicine's name", response.get_json()["answer"])

    @patch("app.find_fda_label")
    def test_chat_rejects_malformed_medicine_search(self, find_label):
        response = self.client.post(
            "/api/chat",
            json={"message": 'What is aspirin" OR brand used for?'},
        )
        self.assertEqual(response.status_code, 400)
        find_label.assert_not_called()

    @patch("app.find_fda_label")
    def test_medicine_information_does_not_fill_missing_label_fields(self, find_label):
        find_label.return_value = {
            "openfda": {"generic_name": ["demo"]},
            "indications_and_usage": ["Label-listed use."],
        }
        response = self.client.get("/api/medicine-info?name=Demo")
        self.assertEqual(response.status_code, 200)
        details = response.get_json()
        self.assertEqual(details["uses"], "Label-listed use.")
        self.assertEqual(details["side_effects"], "Not listed in this label.")
        self.assertEqual(details["match_status"], "Exact brand or generic name match")

    def test_medicine_candidate_extraction_returns_only_ordered_names(self):
        candidates = medialert._extract_medicine_candidates([
            {
                "variant": "original",
                "text": "Tab. Paracetamol 500 mg 1-0-1 for 5 days",
                "confidence": 0.88,
            },
            {
                "variant": "contrast-enhanced",
                "text": "Tab. Paracetamol 500 mg 1-0-1 for 5 days",
                "confidence": 0.93,
            },
            {
                "variant": "original",
                "text": "Take twice daily after food",
                "confidence": 0.91,
            },
            {
                "variant": "original",
                "text": "Dr Smith 500 mg",
                "confidence": 0.99,
            },
            {
                "variant": "original",
                "text": "Syp. Cetirizine",
                "confidence": 0.72,
            },
            {
                "variant": "original",
                "text": "Tab. Paracetamol 250 mg",
                "confidence": 0.81,
            },
            {
                "variant": "contrast-enhanced",
                "text": "Tab. Not an original line 250 mg",
                "confidence": 0.99,
            },
        ])
        self.assertEqual(
            [item["name"] for item in candidates],
            ["Paracetamol", "Cetirizine", "Paracetamol"],
        )
        self.assertEqual(
            candidates,
            [
                {
                    "name": "Paracetamol",
                    "dosage": "500 mg",
                    "frequency": "1-0-1",
                    "duration": "for 5 days",
                    "confidence": 0.93,
                    "verification": "Needs verification",
                },
                {
                    "name": "Cetirizine",
                    "dosage": "",
                    "frequency": "",
                    "duration": "",
                    "confidence": 0.72,
                    "verification": "Needs verification",
                },
                {
                    "name": "Paracetamol",
                    "dosage": "250 mg",
                    "frequency": "",
                    "duration": "",
                    "confidence": 0.81,
                    "verification": "Needs verification",
                },
            ],
        )

    def test_enhanced_ocr_variants_contribute_candidates_without_resolving_conflicts(self):
        candidates = medialert._extract_medicine_candidates([
            {
                "variant": "original",
                "text": "Tab. Paracetamol 500 mg",
                "confidence": 0.8,
                "position": 0.1,
            },
            {
                "variant": "original",
                "text": "Tab. Cetirizine 10 mg",
                "confidence": 0.75,
                "position": 0.8,
            },
            {
                "variant": "opencv-enhanced",
                "text": "Tab. Paracetamol 500 mg",
                "confidence": 0.95,
                "position": 0.1,
            },
            {
                "variant": "adaptive-threshold",
                "text": "Tab. Paracetemol 500 mg",
                "confidence": 0.65,
                "position": 0.1,
            },
        ])

        self.assertEqual(
            [item["name"] for item in candidates],
            ["Paracetamol", "Paracetemol", "Cetirizine"],
        )
        self.assertEqual(candidates[0]["confidence"], 0.95)
        self.assertTrue(all(
            item["verification"] == "Needs verification"
            for item in candidates
        ))

    def test_easyocr_results_include_normalized_vertical_position(self):
        class Reader:
            options = None

            def readtext(self, image, **options):
                self.options = options
                return [(
                    [[10, 20], [90, 20], [90, 30], [10, 30]],
                    "Tab. Paracetamol 500 mg",
                    0.83,
                )]

        reader = Reader()
        lines = medialert._read_easyocr_lines(
            Image.new("RGB", (100, 100), "white"),
            reader,
            "original",
        )

        self.assertEqual(lines[0]["position"], 0.25)
        self.assertEqual(lines[0]["variant"], "original")
        self.assertEqual(reader.options["decoder"], "beamsearch")

    def test_prescription_body_candidates_strip_list_numbers_and_directions(self):
        lines = [
            {"variant": "prescription-body", "text": "R", "confidence": 0.99},
            {"variant": "prescription-body", "text": "J)", "confidence": 0.92},
            {"variant": "prescription-body", "text": "20 | M", "confidence": 0.526},
            {
                "variant": "prescription-body",
                "text": "1) Paracetamol 650r4",
                "confidence": 0.515,
            },
            {
                "variant": "prescription-body",
                "text": "1 4 tab OD",
                "confidence": 0.197,
            },
            {
                "variant": "prescription-body",
                "text": "- [ tab 'OD",
                "confidence": 0.332,
            },
            {"variant": "prescription-body", "text": "2)", "confidence": 0.999},
            {
                "variant": "prescription-body",
                "text": "Cetirizine lomg",
                "confidence": 0.479,
            },
            {"variant": "prescription-body", "text": "3)", "confidence": 0.999},
            {
                "variant": "prescription-body",
                "text": "Pantoprazole 40m}",
                "confidence": 0.443,
            },
            {"variant": "prescription-body", "text": "OT", "confidence": 0.885},
            {"variant": "prescription-body", "text": "Cat", "confidence": 0.002},
        ]

        candidates = medialert._extract_medicine_candidates(lines)

        self.assertEqual(
            [item["name"] for item in candidates],
            ["Paracetamol", "Cetirizine", "Pantoprazole"],
        )
        self.assertTrue(all(
            item["verification"] == "Needs verification"
            for item in candidates
        ))

    def test_instruction_only_ocr_lines_are_not_medicine_names(self):
        candidates = medialert._extract_medicine_candidates([
            {"variant": "original", "text": "1 4 tab OD", "confidence": 0.2},
            {"variant": "original", "text": "Ltab 'OD", "confidence": 0.3},
        ])

        self.assertEqual(candidates, [])

    def test_row_band_detection_separates_handwritten_lines(self):
        image = Image.new("RGB", (100, 200), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((4, 30, 96, 49), fill="black")
        draw.rectangle((4, 80, 96, 105), fill="black")

        self.assertEqual(
            medialert._find_ocr_row_bands(image),
            [(30, 49), (80, 105)],
        )

    def test_row_crop_ocr_maps_position_back_to_page(self):
        image = Image.new("RGB", (100, 200), "white")
        with patch("app._find_ocr_row_bands", return_value=[(5, 30)]), patch(
            "app._read_easyocr_lines",
            return_value=[{
                "variant": "prescription-body",
                "text": "Paracetamol",
                "confidence": 0.8,
                "position": 0.5,
            }],
        ) as read_lines:
            lines = medialert._read_easyocr_prescription_body(image, object(), [])

        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0]["position"], 0.3825)
        self.assertEqual(read_lines.call_args.args[2], "prescription-body")

    @patch("app._read_yolo_regions", return_value=([], "No custom model configured."))
    @patch(
        "app._read_easyocr_prescription_body",
        return_value=[
            {
                "variant": "prescription-body",
                "text": "1) Paracetamol650m4",
                "confidence": 0.515,
                "position": 0.35,
            },
        ],
    )
    @patch("app._read_easyocr_variants", return_value=[])
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_falls_back_to_cropped_prescription_body(
        self, reader, read_variants, read_body, regions
    ):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")

        response = self.client.post(
            "/api/scan",
            data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["name"] for item in response.get_json()["medicine_candidates"]],
            ["Paracetamol"],
        )
        reader.assert_called_once()
        read_variants.assert_called_once()
        read_body.assert_called_once()
        regions.assert_called_once()

    @patch("app._read_easyocr_prescription_body", return_value=[])
    @patch("app._read_yolo_regions", return_value=([], "No custom model configured."))
    @patch("app._read_easyocr_variants", return_value=[])
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_downscales_large_mobile_photos_before_ocr(
        self, reader, read_variants, regions, read_body
    ):
        image_buffer = io.BytesIO()
        Image.new("RGB", (3200, 1600), "white").save(image_buffer, format="JPEG")

        response = self.client.post(
            "/api/scan",
            data={"image": (io.BytesIO(image_buffer.getvalue()), "phone-photo.jpg")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(read_variants.call_args.args[0].size, (2400, 1200))
        reader.assert_called_once()
        regions.assert_called_once()
        read_body.assert_called_once()

    def test_unclear_medicine_line_is_not_guessed(self):
        candidates = medialert._extract_medicine_candidates([
            {"variant": "original", "text": "Tab. 500 mg"},
            {"variant": "original", "text": "Dr Smith 500 mg"},
        ])
        self.assertEqual(
            candidates,
            [{
                "name": "",
                "dosage": "500 mg",
                "frequency": "",
                "duration": "",
                "confidence": 0,
                "verification": "Needs verification",
            }],
        )

    def test_fda_label_search_rejects_similar_name_results(self):
        body = json.dumps({
            "results": [{
                "openfda": {
                    "brand_name": ["Demo XR"],
                    "generic_name": ["demo extended release"],
                }
            }]
        }).encode("utf-8")
        with patch("app.urlopen", return_value=io.BytesIO(body)):
            with self.assertRaisesRegex(LookupError, "similar-name"):
                medialert.find_fda_label("Demo")

    def test_medicine_catalog_separates_exact_and_possible_matches(self):
        body = json.dumps({
            "results": [
                {"openfda": {"brand_name": ["Demo", "Demo XR"], "generic_name": ["demo"]}},
                {"openfda": {"generic_name": ["demo extended release"]}},
            ]
        }).encode("utf-8")
        with patch("app.urlopen", return_value=io.BytesIO(body)):
            response = self.client.get("/api/medicine-catalog?name=Demo")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "exact_matches": ["Demo"],
                "possible_matches": ["Demo XR", "demo extended release"],
            },
        )

    @patch("app.urlopen")
    def test_medicine_catalog_rejects_unsafe_queries(self, urlopen):
        response = self.client.get('/api/medicine-catalog?name=Demo%22%20OR%20brand')
        self.assertEqual(response.status_code, 400)
        urlopen.assert_not_called()

    @patch(
        "app._read_yolo_regions",
        return_value=(
            [{
                "field": "medicine_name",
                "text": "Possible name",
                "detection_confidence": 0.88,
                "ocr_confidence": 0.74,
            }],
            "YOLO field requires verification.",
        ),
    )
    @patch(
        "app._read_easyocr_variants",
        return_value=[
            {
                "variant": "original",
                "text": "Drug name: unreadable",
                "confidence": 0.41,
            },
            {
                "variant": "contrast-enhanced",
                "text": "Drug name: alternate guess",
                "confidence": 0.46,
            },
        ],
    )
    @patch("app._read_easyocr_prescription_body", return_value=[])
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_returns_only_names_and_does_not_choose_conflicting_ocr(
        self, reader, read_body, read_variants, regions
    ):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        response = self.client.post(
            "/api/scan",
            data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["medicine_candidates"], [])
        self.assertIsInstance(result["prescription_id"], int)
        self.assertEqual(set(result), {"prescription_id", "medicine_candidates"})
        self.assertNotIn("text", result)
        self.assertNotIn("regions", result)
        self.assertNotIn("alternatives", result)
        reader.assert_called_once()
        read_body.assert_called_once()
        read_variants.assert_called_once()
        regions.assert_called_once()

    @patch(
        "app._read_yolo_regions",
        return_value=([], "No custom YOLO regions configured."),
    )
    @patch(
        "app._read_easyocr_variants",
        return_value=[{
            "variant": "original",
            "text": "Tab. Paracetamol 500 mg 1-0-1 for 5 days",
            "confidence": 0.9,
        }],
    )
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_returns_a_name_only_candidate_for_manual_verification(
        self, reader, read_variants, regions
    ):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        scan = self.client.post(
            "/api/scan",
            data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(scan.status_code, 200)
        self.assertEqual(
            scan.get_json(),
            {
                "prescription_id": scan.get_json()["prescription_id"],
                "medicine_candidates": [{
                    "name": "Paracetamol",
                    "dosage": "500 mg",
                    "frequency": "1-0-1",
                    "duration": "for 5 days",
                    "confidence": 0.9,
                    "verification": "Needs verification",
                }],
            },
        )
        reader.assert_called_once()
        read_variants.assert_called_once()
        regions.assert_called_once()

    @patch("app.requests.post")
    @patch(
        "app._get_easyocr_reader",
        side_effect=medialert.EasyOCRUnavailableError("EasyOCR is not installed."),
    )
    def test_scan_uses_ocr_space_when_easyocr_is_missing(self, reader, post):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        api_response = Mock()
        api_response.json.return_value = {
            "IsErroredOnProcessing": False,
            "ParsedResults": [
                {"ParsedText": "Tab. Paracetamol 500 mg 1-0-1 for 5 days"},
                {"ParsedText": "Syp. Cetirizine 5 mg once daily"},
            ],
        }
        post.return_value = api_response

        with patch.dict(os.environ, {"OCR_API_KEY": "unit-test-key"}):
            response = self.client.post(
                "/api/scan",
                data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200, response.get_json())
        candidates = response.get_json()["medicine_candidates"]
        self.assertEqual(
            [item["name"] for item in candidates],
            ["Paracetamol", "Cetirizine"],
        )
        self.assertTrue(all(item["confidence"] is None for item in candidates))
        request = post.call_args.kwargs
        self.assertEqual(request["headers"], {"apikey": "unit-test-key"})
        self.assertEqual(request["data"], {"language": "eng", "OCREngine": "2"})
        self.assertEqual(request["timeout"], 30)
        self.assertLessEqual(len(request["files"]["file"][1]), 1_000_000)
        reader.assert_called_once()
        api_response.raise_for_status.assert_called_once()
        post.assert_called_once()

    @patch("app.requests.post")
    @patch(
        "app._get_easyocr_reader",
        side_effect=medialert.EasyOCRUnavailableError("EasyOCR is not installed."),
    )
    def test_scan_reports_cloud_ocr_errors_and_timeouts(self, reader, post):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        api_response = Mock()
        api_response.json.return_value = {"IsErroredOnProcessing": True}
        post.return_value = api_response

        with patch.dict(os.environ, {"OCR_API_KEY": "unit-test-key"}):
            failed_response = self.client.post(
                "/api/scan",
                data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
                content_type="multipart/form-data",
            )
            post.side_effect = medialert.requests.Timeout("test timeout")
            timeout_response = self.client.post(
                "/api/scan",
                data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
                content_type="multipart/form-data",
            )

        for response in (failed_response, timeout_response):
            self.assertEqual(response.status_code, 503)
            self.assertIn("manually", response.get_json()["error"])
        reader.assert_called()
        self.assertEqual(post.call_count, 2)

    def test_ocr_space_upload_compresses_images_below_one_megabyte(self):
        image = Image.effect_noise((2400, 2400), 100).convert("RGB")

        compressed = medialert._compress_ocr_space_image(image)

        self.assertLessEqual(len(compressed), 1_000_000)
        self.assertTrue(compressed.startswith(b"\xff\xd8"))

    @patch("app.requests.post")
    @patch(
        "app._get_easyocr_reader",
        side_effect=medialert.EasyOCRUnavailableError("EasyOCR is not installed."),
    )
    def test_scan_without_easyocr_or_cloud_key_suggests_manual_entry(self, reader, post):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")

        with patch.dict(os.environ, {"OCR_API_KEY": ""}):
            response = self.client.post(
                "/api/scan",
                data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("manually", response.get_json()["error"])
        reader.assert_called_once()
        post.assert_not_called()

    @patch("app._read_yolo_regions", return_value=([], "No custom model configured."))
    @patch("app._read_easyocr_prescription_body", return_value=[])
    @patch("app._read_easyocr_variants", return_value=[])
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_marks_empty_ocr_as_unreadable_without_guessing(
        self, reader, read_variants, read_body, regions
    ):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        response = self.client.post(
            "/api/scan",
            data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["medicine_candidates"], [])
        self.assertEqual(set(result), {"prescription_id", "medicine_candidates"})
        reader.assert_called_once()
        read_variants.assert_called_once()
        read_body.assert_called_once()
        regions.assert_called_once()

    @patch(
        "app._read_easyocr_variants",
        return_value=[{
            "variant": "original",
            "text": "sample",
            "confidence": 0.9,
        }],
    )
    @patch("app._get_easyocr_reader", return_value=object())
    def test_scan_reports_invalid_configured_yolo_weights(self, reader, read_variants):
        image_buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
        missing_weights = str(Path(self.temp_dir.name) / "missing.pt")
        with patch.dict(os.environ, {"MEDIALERT_YOLO_MODEL": missing_weights}):
            response = self.client.post(
                "/api/scan",
                data={"image": (io.BytesIO(image_buffer.getvalue()), "scan.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("existing YOLOv11 model file", response.get_json()["error"])
        reader.assert_called_once()
        read_variants.assert_called_once()

    def test_existing_database_is_migrated_with_history_snapshots(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        db = sqlite3.connect(legacy_path)
        try:
            db.executescript(
                """
                CREATE TABLE medicines (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, dosage TEXT NOT NULL,
                    frequency TEXT NOT NULL, duration TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '', start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL DEFAULT '', schedule_type TEXT NOT NULL,
                    reminder_times TEXT NOT NULL, weekdays TEXT NOT NULL DEFAULT '[]',
                    custom_dates TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL
                );
                CREATE TABLE doses (
                    id INTEGER PRIMARY KEY, medicine_id INTEGER NOT NULL,
                    dose_date TEXT NOT NULL, dose_time TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', updated_at TEXT NOT NULL,
                    UNIQUE(medicine_id, dose_date, dose_time)
                );
                INSERT INTO medicines VALUES (
                    1, 'Legacy medicine', '1 tablet', 'Once daily', '', '',
                    '2026-01-01', '', 'daily', '[\"09:00\"]', '[]', '[]', '2026-01-01'
                );
                INSERT INTO doses VALUES (
                    1, 1, '2026-01-01', '09:00', 'taken', '2026-01-01T09:00:00'
                );
                """
            )
        finally:
            db.close()
        medialert.DATABASE = legacy_path
        medialert.init_db()
        self.client.post("/api/auth/logout", json={})
        registration = self.client.post(
            "/api/auth/register",
            json={"name": "Legacy Owner", "pin": "3456"},
        )
        self.assertEqual(registration.status_code, 201)
        history = self.client.get("/api/history").get_json()["entries"]
        self.assertEqual(history[0]["name"], "Legacy medicine")
        self.assertEqual(history[0]["dosage"], "1 tablet")

    @patch("app.process_due_notifications")
    def test_cron_check_reminders_requires_valid_token(self, process_due):
        self.client.post("/api/auth/logout", json={})

        with patch.dict(os.environ, {}, clear=True):
            missing_secret = self.client.post("/api/cron/check-reminders")
            self.assertEqual(missing_secret.status_code, 503)
            process_due.assert_not_called()

        with patch.dict(os.environ, {"CRON_SECRET": "top-secret-token"}, clear=False):
            missing_token = self.client.post("/api/cron/check-reminders")
            self.assertEqual(missing_token.status_code, 401)
            wrong_header = self.client.post(
                "/api/cron/check-reminders",
                headers={"Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(wrong_header.status_code, 401)
            wrong_query = self.client.get("/api/cron/check-reminders?token=wrong-token")
            self.assertEqual(wrong_query.status_code, 401)
            process_due.assert_not_called()

            ok_post = self.client.post(
                "/api/cron/check-reminders",
                headers={"Authorization": "Bearer top-secret-token"},
            )
            self.assertEqual(ok_post.status_code, 200)
            self.assertEqual(ok_post.get_json(), {"ok": True})
            self.assertEqual(process_due.call_count, 1)

            ok_get = self.client.get("/api/cron/check-reminders?token=top-secret-token")
            self.assertEqual(ok_get.status_code, 200)
            self.assertEqual(ok_get.get_json(), {"ok": True})
            self.assertEqual(process_due.call_count, 2)

    def test_dashboard_shows_scanner_and_medicines_with_sidebar_sections(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)
        self.assertIn("Prescription Scanner", html)
        self.assertIn("My Medicines", html)
        self.assertIn("sidebarCollapseBtn", html)
        self.assertIn("fullScreenAlarm", html)
        self.assertIn("It's Time for Your Medicine!", html)
        self.assertIn("I'VE TAKEN IT", html)
        self.assertIn("SNOOZE FOR 5 MINUTES", html)
        for section_id in (
            "page-reminders",
            "page-history",
            "page-adherence",
            "page-information",
            "page-assistant",
            "page-iot",
            "page-profile",
            "page-settings",
            "page-reports",
        ):
            self.assertIn(section_id, html)

    def test_actual_taken_at_snooze_default_and_adherence(self):
        created = self.client.post(
            "/api/medicines",
            json=self.medicine_payload(name="Vitamin D3", reminder_times=["08:00"]),
        )
        self.assertEqual(created.status_code, 201)
        today = medialert.local_now().date().isoformat()
        reminders = self.client.get(f"/api/reminders?date={today}").get_json()
        self.assertEqual(len(reminders), 1)
        dose_id = reminders[0]["id"]

        # Default snooze is 5 minutes and keeps status pending.
        snoozed = self.client.post(f"/api/doses/{dose_id}/snooze", json={})
        self.assertEqual(snoozed.status_code, 200)
        self.assertEqual(snoozed.get_json()["status"], "pending")
        self.assertTrue(snoozed.get_json()["snoozed_until"])

        # Marking taken saves actual_taken_at and clears snoozed_until.
        taken = self.client.patch(f"/api/doses/{dose_id}", json={"status": "taken"})
        self.assertEqual(taken.status_code, 200)
        taken_data = taken.get_json()
        self.assertEqual(taken_data["status"], "taken")
        self.assertEqual(taken_data["snoozed_until"], "")
        self.assertTrue(taken_data["actual_taken_at"])

        adherence = self.client.get("/api/adherence")
        self.assertEqual(adherence.status_code, 200)
        adh_json = adherence.get_json()
        self.assertEqual(adh_json["today"]["taken"], 1)
        self.assertEqual(adh_json["today"]["rate_percent"], 100)
        self.assertEqual(adh_json["recent_taken"][0]["name"], "Vitamin D3")

    def test_reminder_settings_and_android_sync_endpoints(self):
        bad = self.client.put(
            "/api/reminder-settings",
            json={"repeat_interval_minutes": 5, "snooze_minutes": 5, "max_repeats": 6, "quiet_hours_start": "22:00"},
        )
        self.assertEqual(bad.status_code, 400)

        saved = self.client.put(
            "/api/reminder-settings",
            json={
                "repeat_interval_minutes": 10,
                "snooze_minutes": 5,
                "max_repeats": 4,
                "quiet_hours_start": "22:00",
                "quiet_hours_end": "06:30",
                "sound_enabled": True,
            },
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.get_json()["repeat_interval_minutes"], 10)
        self.assertEqual(saved.get_json()["max_repeats"], 4)

        self.client.post(
            "/api/medicines",
            json=self.medicine_payload(name="Metformin", reminder_times=["09:00"]),
        )
        meds = self.client.get("/api/medicines").get_json()
        self.assertIn("next_reminder", meds[0])

        sync_pull = self.client.get("/api/sync/reminders?days=3")
        self.assertEqual(sync_pull.status_code, 200)
        pull_data = sync_pull.get_json()
        self.assertEqual(pull_data["settings"]["repeat_interval_minutes"], 10)
        self.assertGreaterEqual(len(pull_data["doses"]), 1)
        dose_id = pull_data["doses"][0]["id"]

        sync_push = self.client.post(
            "/api/sync/dose-events",
            json={
                "events": [
                    {
                        "dose_id": dose_id,
                        "action": "taken",
                        "occurred_at": "2026-12-21T09:04:00+05:30",
                    }
                ]
            },
        )
        self.assertEqual(sync_push.status_code, 200)
        push_data = sync_push.get_json()
        self.assertEqual(len(push_data["applied"]), 1)
        self.assertEqual(push_data["applied"][0]["status"], "taken")
        self.assertEqual(push_data["applied"][0]["actual_taken_at"], "2026-12-21T09:04:00+05:30")


if __name__ == "__main__":
    unittest.main()
