package com.cnr.medialert

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

data class LocalDose(
    val id: Int,
    val medicineId: Int,
    val medicineName: String,
    val dosage: String,
    val timeOfDay: String,
    val mealRelation: String,
    val doseDate: String,
    val doseTime: String,
    val status: String,
    val snoozedUntil: String,
    val actualTakenAt: String,
    val repeatCount: Int,
)

data class ReminderSettings(
    val repeatIntervalMinutes: Int = 5,
    val snoozeMinutes: Int = 5,
    val maxRepeats: Int = 6,
    val quietHoursStart: String = "",
    val quietHoursEnd: String = "",
    val soundEnabled: Boolean = true,
)

data class PendingSyncEvent(
    val id: Long,
    val doseId: Int,
    val action: String,
    val occurredAt: String,
    val snoozedUntil: String,
    val snoozeMinutes: Int,
)

/**
 * Persistent SQLite storage for offline reminders, settings, and sync events.
 * Uses direct SQLiteOpenHelper for reliability across all Android 8+ devices.
 */
class ReminderDatabaseHelper(context: Context) :
    SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION) {

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE doses (
                id INTEGER PRIMARY KEY,
                medicine_id INTEGER NOT NULL,
                medicine_name TEXT NOT NULL,
                dosage TEXT NOT NULL DEFAULT '',
                time_of_day TEXT NOT NULL DEFAULT '',
                meal_relation TEXT NOT NULL DEFAULT '',
                dose_date TEXT NOT NULL,
                dose_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                snoozed_until TEXT NOT NULL DEFAULT '',
                actual_taken_at TEXT NOT NULL DEFAULT '',
                repeat_count INTEGER NOT NULL DEFAULT 0
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE reminder_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                repeat_interval_minutes INTEGER NOT NULL DEFAULT 5,
                snooze_minutes INTEGER NOT NULL DEFAULT 5,
                max_repeats INTEGER NOT NULL DEFAULT 6,
                quiet_hours_start TEXT NOT NULL DEFAULT '',
                quiet_hours_end TEXT NOT NULL DEFAULT '',
                sound_enabled INTEGER NOT NULL DEFAULT 1
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE pending_sync_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dose_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                snoozed_until TEXT NOT NULL DEFAULT '',
                snooze_minutes INTEGER NOT NULL DEFAULT 5
            )
            """.trimIndent(),
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // Additive upgrades only; preserve existing user reminders.
    }

    fun upsertDosesFromServer(doses: List<LocalDose>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val dirtyIds = getDirtyDoseIds(db)
            val serverIds = HashSet<Int>()
            for (dose in doses) {
                serverIds.add(dose.id)
                // Do not overwrite locally modified (unsynced) TAKEN/SNOOZE actions.
                if (dirtyIds.contains(dose.id)) continue
                val existing = getDoseById(dose.id)
                val preservedRepeat = if (existing != null &&
                    existing.status == "pending" &&
                    dose.status == "pending" &&
                    existing.snoozedUntil == dose.snoozedUntil
                ) existing.repeatCount else 0
                val values = ContentValues().apply {
                    put("id", dose.id)
                    put("medicine_id", dose.medicineId)
                    put("medicine_name", dose.medicineName)
                    put("dosage", dose.dosage)
                    put("time_of_day", dose.timeOfDay)
                    put("meal_relation", dose.mealRelation)
                    put("dose_date", dose.doseDate)
                    put("dose_time", dose.doseTime)
                    put("status", dose.status)
                    put("snoozed_until", dose.snoozedUntil)
                    put("actual_taken_at", dose.actualTakenAt)
                    put("repeat_count", preservedRepeat)
                }
                db.insertWithOnConflict("doses", null, values, SQLiteDatabase.CONFLICT_REPLACE)
            }
            // Remove stale non-dirty pending doses that were deleted on the server.
            db.rawQuery("SELECT id, status FROM doses", null).use { cursor ->
                while (cursor.moveToNext()) {
                    val id = cursor.getInt(0)
                    val status = cursor.getString(1)
                    if (status == "pending" && !serverIds.contains(id) && !dirtyIds.contains(id)) {
                        db.delete("doses", "id = ?", arrayOf(id.toString()))
                    }
                }
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    private fun getDirtyDoseIds(db: SQLiteDatabase): Set<Int> {
        val ids = HashSet<Int>()
        db.rawQuery("SELECT DISTINCT dose_id FROM pending_sync_events", null).use { cursor ->
            while (cursor.moveToNext()) {
                ids.add(cursor.getInt(0))
            }
        }
        return ids
    }

    fun getDoseById(doseId: Int): LocalDose? {
        readableDatabase.rawQuery(
            "SELECT * FROM doses WHERE id = ? LIMIT 1",
            arrayOf(doseId.toString()),
        ).use { cursor ->
            return if (cursor.moveToFirst()) readDose(cursor) else null
        }
    }

    fun getPendingDoses(): List<LocalDose> {
        val list = ArrayList<LocalDose>()
        readableDatabase.rawQuery(
            "SELECT * FROM doses WHERE status = 'pending' ORDER BY dose_date, dose_time",
            null,
        ).use { cursor ->
            while (cursor.moveToNext()) {
                list.add(readDose(cursor))
            }
        }
        return list
    }

    fun markDoseTaken(doseId: Int, actualTakenAtIso: String) {
        val values = ContentValues().apply {
            put("status", "taken")
            put("snoozed_until", "")
            put("actual_taken_at", actualTakenAtIso)
            put("repeat_count", 0)
        }
        writableDatabase.update("doses", values, "id = ?", arrayOf(doseId.toString()))
        enqueueSyncEvent(doseId, "taken", actualTakenAtIso, "", 0)
    }

    fun snoozeDose(doseId: Int, snoozedUntilIso: String, snoozeMinutes: Int, occurredAtIso: String) {
        val values = ContentValues().apply {
            put("status", "pending")
            put("snoozed_until", snoozedUntilIso)
            put("repeat_count", 0)
        }
        writableDatabase.update("doses", values, "id = ?", arrayOf(doseId.toString()))
        enqueueSyncEvent(doseId, "snooze", occurredAtIso, snoozedUntilIso, snoozeMinutes)
    }

    fun incrementRepeatCount(doseId: Int): Int {
        val current = getDoseById(doseId)?.repeatCount ?: 0
        val next = current + 1
        val values = ContentValues().apply { put("repeat_count", next) }
        writableDatabase.update("doses", values, "id = ?", arrayOf(doseId.toString()))
        return next
    }

    fun saveSettings(settings: ReminderSettings) {
        val values = ContentValues().apply {
            put("id", 1)
            put("repeat_interval_minutes", settings.repeatIntervalMinutes)
            put("snooze_minutes", settings.snoozeMinutes)
            put("max_repeats", settings.maxRepeats)
            put("quiet_hours_start", settings.quietHoursStart)
            put("quiet_hours_end", settings.quietHoursEnd)
            put("sound_enabled", if (settings.soundEnabled) 1 else 0)
        }
        writableDatabase.insertWithOnConflict(
            "reminder_settings",
            null,
            values,
            SQLiteDatabase.CONFLICT_REPLACE,
        )
    }

    fun getSettings(): ReminderSettings {
        readableDatabase.rawQuery(
            "SELECT * FROM reminder_settings WHERE id = 1 LIMIT 1",
            null,
        ).use { cursor ->
            if (!cursor.moveToFirst()) return ReminderSettings()
            return ReminderSettings(
                repeatIntervalMinutes = cursor.getInt(cursor.getColumnIndexOrThrow("repeat_interval_minutes")),
                snoozeMinutes = cursor.getInt(cursor.getColumnIndexOrThrow("snooze_minutes")),
                maxRepeats = cursor.getInt(cursor.getColumnIndexOrThrow("max_repeats")),
                quietHoursStart = cursor.getString(cursor.getColumnIndexOrThrow("quiet_hours_start")) ?: "",
                quietHoursEnd = cursor.getString(cursor.getColumnIndexOrThrow("quiet_hours_end")) ?: "",
                soundEnabled = cursor.getInt(cursor.getColumnIndexOrThrow("sound_enabled")) != 0,
            )
        }
    }

    private fun enqueueSyncEvent(
        doseId: Int,
        action: String,
        occurredAt: String,
        snoozedUntil: String,
        snoozeMinutes: Int,
    ) {
        val values = ContentValues().apply {
            put("dose_id", doseId)
            put("action", action)
            put("occurred_at", occurredAt)
            put("snoozed_until", snoozedUntil)
            put("snooze_minutes", snoozeMinutes)
        }
        writableDatabase.insert("pending_sync_events", null, values)
    }

    fun getPendingSyncEvents(): List<PendingSyncEvent> {
        val events = ArrayList<PendingSyncEvent>()
        readableDatabase.rawQuery(
            "SELECT * FROM pending_sync_events ORDER BY id ASC",
            null,
        ).use { cursor ->
            while (cursor.moveToNext()) {
                events.add(
                    PendingSyncEvent(
                        id = cursor.getLong(cursor.getColumnIndexOrThrow("id")),
                        doseId = cursor.getInt(cursor.getColumnIndexOrThrow("dose_id")),
                        action = cursor.getString(cursor.getColumnIndexOrThrow("action")),
                        occurredAt = cursor.getString(cursor.getColumnIndexOrThrow("occurred_at")),
                        snoozedUntil = cursor.getString(cursor.getColumnIndexOrThrow("snoozed_until")) ?: "",
                        snoozeMinutes = cursor.getInt(cursor.getColumnIndexOrThrow("snooze_minutes")),
                    ),
                )
            }
        }
        return events
    }

    fun deleteSyncEvents(ids: List<Long>) {
        if (ids.isEmpty()) return
        val db = writableDatabase
        db.beginTransaction()
        try {
            for (id in ids) {
                db.delete("pending_sync_events", "id = ?", arrayOf(id.toString()))
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    fun clearAll() {
        val db = writableDatabase
        db.delete("doses", null, null)
        db.delete("pending_sync_events", null, null)
    }

    private fun readDose(cursor: android.database.Cursor): LocalDose = LocalDose(
        id = cursor.getInt(cursor.getColumnIndexOrThrow("id")),
        medicineId = cursor.getInt(cursor.getColumnIndexOrThrow("medicine_id")),
        medicineName = cursor.getString(cursor.getColumnIndexOrThrow("medicine_name")),
        dosage = cursor.getString(cursor.getColumnIndexOrThrow("dosage")) ?: "",
        timeOfDay = cursor.getString(cursor.getColumnIndexOrThrow("time_of_day")) ?: "",
        mealRelation = cursor.getString(cursor.getColumnIndexOrThrow("meal_relation")) ?: "",
        doseDate = cursor.getString(cursor.getColumnIndexOrThrow("dose_date")),
        doseTime = cursor.getString(cursor.getColumnIndexOrThrow("dose_time")),
        status = cursor.getString(cursor.getColumnIndexOrThrow("status")),
        snoozedUntil = cursor.getString(cursor.getColumnIndexOrThrow("snoozed_until")) ?: "",
        actualTakenAt = cursor.getString(cursor.getColumnIndexOrThrow("actual_taken_at")) ?: "",
        repeatCount = cursor.getInt(cursor.getColumnIndexOrThrow("repeat_count")),
    )

    companion object {
        private const val DB_NAME = "cnr_medialert_reminders.db"
        private const val DB_VERSION = 1
    }
}
