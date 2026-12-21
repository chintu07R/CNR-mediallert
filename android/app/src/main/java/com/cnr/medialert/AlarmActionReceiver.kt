package com.cnr.medialert

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/**
 * Handles I'VE TAKEN IT and SNOOZE actions directly from the notification shade.
 * Updates local SQLite immediately, cancels/reschedules AlarmManager, and queues server sync.
 */
class AlarmActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val doseId = intent.getIntExtra(AlarmScheduler.EXTRA_DOSE_ID, -1)
        if (doseId <= 0) return

        val db = ReminderDatabaseHelper(context)
        when (intent.action) {
            NotificationHelper.ACTION_TAKEN -> {
                val takenAt = OffsetDateTime.now(ZoneId.systemDefault())
                    .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
                db.markDoseTaken(doseId, takenAt)
                AlarmScheduler.cancelAlarm(context, doseId)
                NotificationHelper.cancelDoseNotification(context, doseId)
                SyncWorker.enqueueImmediate(context)
            }
            NotificationHelper.ACTION_SNOOZE -> {
                val minutes = db.getSettings().snoozeMinutes.coerceIn(5, 60)
                AlarmScheduler.scheduleSnooze(context, doseId, minutes)
                SyncWorker.enqueueImmediate(context)
            }
        }
    }
}
