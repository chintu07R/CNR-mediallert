package com.cnr.medialert

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.LocalTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/**
 * Schedules, repeats, snoozes, cancels, and restores AlarmManager medicine alarms.
 * Works offline and across device restarts without keeping the app open.
 */
object AlarmScheduler {
    const val EXTRA_DOSE_ID = "extra_dose_id"
    const val EXTRA_IS_REPEAT = "extra_is_repeat"

    fun rescheduleAllPending(context: Context) {
        val db = ReminderDatabaseHelper(context)
        val pending = db.getPendingDoses()
        val nowMillis = System.currentTimeMillis()
        for (dose in pending) {
            val triggerMillis = computeTriggerMillis(dose) ?: continue
            // Skip doses far in the past (> 12 hours overdue) to avoid alarm storms on reboot.
            if (triggerMillis < nowMillis - 12 * 60 * 60 * 1000L) continue
            val effectiveTrigger = if (triggerMillis <= nowMillis) nowMillis + 2_000L else triggerMillis
            scheduleExactAlarm(context, dose.id, effectiveTrigger, isRepeat = false)
        }
    }

    fun scheduleExactAlarm(
        context: Context,
        doseId: Int,
        triggerAtMillis: Long,
        isRepeat: Boolean,
    ) {
        val alarmManager = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val pendingIntent = buildAlarmPendingIntent(context, doseId, isRepeat)
        val canExact = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            alarmManager.canScheduleExactAlarms()
        } else {
            true
        }
        try {
            if (canExact) {
                alarmManager.setExactAndAllowWhileIdle(
                    AlarmManager.RTC_WAKEUP,
                    triggerAtMillis,
                    pendingIntent,
                )
            } else {
                alarmManager.setAndAllowWhileIdle(
                    AlarmManager.RTC_WAKEUP,
                    triggerAtMillis,
                    pendingIntent,
                )
            }
        } catch (_: SecurityException) {
            alarmManager.setAndAllowWhileIdle(
                AlarmManager.RTC_WAKEUP,
                triggerAtMillis,
                pendingIntent,
            )
        }
    }

    fun scheduleSnooze(context: Context, doseId: Int, snoozeMinutes: Int): String {
        val minutes = snoozeMinutes.coerceIn(5, 60)
        val triggerAt = System.currentTimeMillis() + minutes * 60_000L
        cancelAlarm(context, doseId)
        val snoozedUntilIso = OffsetDateTime.now(ZoneId.systemDefault())
            .plusMinutes(minutes.toLong())
            .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
        val occurredAtIso = OffsetDateTime.now(ZoneId.systemDefault())
            .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
        ReminderDatabaseHelper(context).snoozeDose(doseId, snoozedUntilIso, minutes, occurredAtIso)
        scheduleExactAlarm(context, doseId, triggerAt, isRepeat = false)
        NotificationHelper.cancelDoseNotification(context, doseId)
        return snoozedUntilIso
    }

    fun scheduleNextRepeatIfAllowed(context: Context, dose: LocalDose) {
        val db = ReminderDatabaseHelper(context)
        val settings = db.getSettings()
        if (dose.status != "pending") return
        val nextCount = db.incrementRepeatCount(dose.id)
        if (nextCount >= settings.maxRepeats) return
        val intervalMs = settings.repeatIntervalMinutes.coerceIn(1, 60) * 60_000L
        val nextTrigger = System.currentTimeMillis() + intervalMs
        val nextTime = LocalDateTime.now().plusMinutes(settings.repeatIntervalMinutes.coerceIn(1, 60).toLong()).toLocalTime()
        if (isWithinQuietHours(nextTime, settings.quietHoursStart, settings.quietHoursEnd)) return
        scheduleExactAlarm(context, dose.id, nextTrigger, isRepeat = true)
    }

    fun cancelAlarm(context: Context, doseId: Int) {
        val alarmManager = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        alarmManager.cancel(buildAlarmPendingIntent(context, doseId, isRepeat = false))
        alarmManager.cancel(buildAlarmPendingIntent(context, doseId, isRepeat = true))
    }

    fun isWithinQuietHours(now: LocalTime, startStr: String, endStr: String): Boolean {
        if (startStr.isBlank() || endStr.isBlank()) return false
        return try {
            val start = LocalTime.parse(startStr)
            val end = LocalTime.parse(endStr)
            if (!start.isAfter(end)) {
                !now.isBefore(start) && now.isBefore(end)
            } else {
                !now.isBefore(start) || now.isBefore(end)
            }
        } catch (_: Exception) {
            false
        }
    }

    fun computeTriggerMillis(dose: LocalDose): Long? {
        return try {
            if (dose.snoozedUntil.isNotBlank()) {
                OffsetDateTime.parse(dose.snoozedUntil).toInstant().toEpochMilli()
            } else {
                val date = LocalDate.parse(dose.doseDate)
                val time = LocalTime.parse(dose.doseTime)
                LocalDateTime.of(date, time).atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()
            }
        } catch (_: Exception) {
            null
        }
    }

    fun formatReadableTime(hhmm: String): String {
        return try {
            val parsed = LocalTime.parse(hhmm.take(5))
            parsed.format(DateTimeFormatter.ofPattern("h:mm a", Locale.getDefault()))
        } catch (_: Exception) {
            hhmm
        }
    }

    private fun buildAlarmPendingIntent(
        context: Context,
        doseId: Int,
        isRepeat: Boolean,
    ): PendingIntent {
        val intent = Intent(context, AlarmReceiver::class.java).apply {
            action = "com.cnr.medialert.ALARM_FIRE_$doseId"
            putExtra(EXTRA_DOSE_ID, doseId)
            putExtra(EXTRA_IS_REPEAT, isRepeat)
        }
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        return PendingIntent.getBroadcast(context, doseId * 10 + (if (isRepeat) 1 else 0), intent, flags)
    }
}
