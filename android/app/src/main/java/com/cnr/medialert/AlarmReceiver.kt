package com.cnr.medialert

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import java.time.LocalTime

/**
 * Triggered by AlarmManager when a scheduled medicine dose (or repeat alert) is due.
 * Fires even if the Flask website, browser, or app UI is closed.
 */
class AlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val doseId = intent.getIntExtra(AlarmScheduler.EXTRA_DOSE_ID, -1)
        if (doseId <= 0) return

        val powerManager = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        val wakeLock = powerManager.newWakeLock(
            PowerManager.PARTIAL_WAKE_LOCK,
            "cnr_medialert:alarm_wake_$doseId",
        )
        wakeLock.acquire(10_000L)
        try {
            val db = ReminderDatabaseHelper(context)
            val dose = db.getDoseById(doseId) ?: return
            // Never fire for already taken/skipped doses; never auto-mark as taken.
            if (dose.status != "pending") return

            val settings = db.getSettings()
            if (AlarmScheduler.isWithinQuietHours(
                    LocalTime.now(),
                    settings.quietHoursStart,
                    settings.quietHoursEnd,
                )
            ) {
                return
            }

            NotificationHelper.showMedicineAlarmNotification(context, dose, settings)

            // Also launch the full-screen alarm screen where Android permits it.
            val fullScreenIntent = Intent(context, AlarmActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra(AlarmScheduler.EXTRA_DOSE_ID, dose.id)
            }
            try {
                context.startActivity(fullScreenIntent)
            } catch (_: Exception) {
                // Full-screen notification intent above remains available as fallback.
            }

            // Queue the next repeated alert if user hasn't responded yet (respects limits & quiet hours).
            AlarmScheduler.scheduleNextRepeatIfAllowed(context, dose)
        } finally {
            if (wakeLock.isHeld) {
                wakeLock.release()
            }
        }
    }
}
