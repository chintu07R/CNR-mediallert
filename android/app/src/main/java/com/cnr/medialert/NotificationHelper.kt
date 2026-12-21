package com.cnr.medialert

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.os.Build
import androidx.core.app.NotificationCompat

/**
 * Manages high-importance alarm NotificationChannel, full-screen intents,
 * duplicate prevention, and TAKEN / SNOOZE notification actions.
 */
object NotificationHelper {
    const val CHANNEL_ALARM_ID = "cnr_medialert_alarms"
    const val ACTION_TAKEN = "com.cnr.medialert.ACTION_TAKEN"
    const val ACTION_SNOOZE = "com.cnr.medialert.ACTION_SNOOZE"

    fun ensureChannels(context: Context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val alarmSound = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)
            ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
        val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_ALARM)
            .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
            .build()
        val channel = NotificationChannel(
            CHANNEL_ALARM_ID,
            context.getString(R.string.channel_alarm_name),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = context.getString(R.string.channel_alarm_desc)
            enableVibration(true)
            vibrationPattern = longArrayOf(0, 500, 300, 500)
            setSound(alarmSound, attrs)
            lockscreenVisibility = NotificationCompat.VISIBILITY_PUBLIC
            setBypassDnd(true)
        }
        manager.createNotificationChannel(channel)
    }

    fun showMedicineAlarmNotification(context: Context, dose: LocalDose, settings: ReminderSettings) {
        ensureChannels(context)
        val notificationId = doseNotificationId(dose.id)
        val tag = "cnr-dose-${dose.id}"

        val fullScreenIntent = Intent(context, AlarmActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(AlarmScheduler.EXTRA_DOSE_ID, dose.id)
        }
        val fullScreenPending = PendingIntent.getActivity(
            context,
            notificationId,
            fullScreenIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val takenIntent = Intent(context, AlarmActionReceiver::class.java).apply {
            action = ACTION_TAKEN
            putExtra(AlarmScheduler.EXTRA_DOSE_ID, dose.id)
        }
        val takenPending = PendingIntent.getBroadcast(
            context,
            notificationId + 1,
            takenIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val snoozeIntent = Intent(context, AlarmActionReceiver::class.java).apply {
            action = ACTION_SNOOZE
            putExtra(AlarmScheduler.EXTRA_DOSE_ID, dose.id)
        }
        val snoozePending = PendingIntent.getBroadcast(
            context,
            notificationId + 2,
            snoozeIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val foodText = formatMealRelation(dose.mealRelation)
        val timeText = AlarmScheduler.formatReadableTime(
            if (dose.snoozedUntil.length >= 16) dose.snoozedUntil.substring(11, 16) else dose.doseTime,
        )
        val contentText = buildString {
            if (dose.dosage.isNotBlank()) append(dose.dosage).append(" · ")
            append(timeText)
            if (foodText.isNotBlank()) append(" · ").append(foodText)
        }

        val builder = NotificationCompat.Builder(context, CHANNEL_ALARM_ID)
            .setSmallIcon(R.drawable.cnr_logo)
            .setContentTitle("It's Time for Your Medicine: ${dose.medicineName}")
            .setContentText(contentText)
            .setStyle(NotificationCompat.BigTextStyle().bigText(contentText))
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setOngoing(true)
            .setAutoCancel(false)
            .setOnlyAlertOnce(false)
            .setFullScreenIntent(fullScreenPending, true)
            .setContentIntent(fullScreenPending)
            .addAction(0, context.getString(R.string.btn_taken), takenPending)
            .addAction(
                0,
                context.getString(R.string.btn_snooze_format, settings.snoozeMinutes),
                snoozePending,
            )

        if (!settings.soundEnabled) {
            builder.setSilent(true)
        }

        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        // Tag + stable notification ID prevents duplicate notifications for the same dose.
        manager.notify(tag, notificationId, builder.build())
    }

    fun cancelDoseNotification(context: Context, doseId: Int) {
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.cancel("cnr-dose-$doseId", doseNotificationId(doseId))
    }

    fun formatMealRelation(value: String): String = when (value) {
        "before_food" -> "Before food"
        "after_food" -> "After food"
        "with_food" -> "With food"
        else -> "Food instruction not specified"
    }

    private fun doseNotificationId(doseId: Int): Int = 10_000 + (doseId * 10)
}
