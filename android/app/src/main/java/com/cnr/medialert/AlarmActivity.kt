package com.cnr.medialert

import android.app.KeyguardManager
import android.content.Context
import android.media.AudioAttributes
import android.media.Ringtone
import android.media.RingtoneManager
import android.os.Build
import android.os.Bundle
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.view.WindowManager
import android.widget.Button
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/**
 * Full-screen native medicine alarm interface designed to wake the screen
 * and display clearly over the lock screen on compatible Android devices.
 */
class AlarmActivity : AppCompatActivity() {
    private var ringtone: Ringtone? = null
    private var vibrator: Vibrator? = null
    private var doseId: Int = -1
    private var snoozeMinutes: Int = 5

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        configureLockScreenFlags()
        setContentView(R.layout.activity_alarm)

        doseId = intent.getIntExtra(AlarmScheduler.EXTRA_DOSE_ID, -1)
        val db = ReminderDatabaseHelper(this)
        val settings = db.getSettings()
        snoozeMinutes = settings.snoozeMinutes.coerceIn(5, 60)
        val dose = if (doseId > 0) db.getDoseById(doseId) else null

        if (dose == null || dose.status != "pending") {
            finish()
            return
        }

        findViewById<TextView>(R.id.tvMedicineName).text = dose.medicineName
        findViewById<TextView>(R.id.tvDosage).text =
            dose.dosage.ifBlank { "Verified dosage" }
        val displayTime = if (dose.snoozedUntil.length >= 16) {
            dose.snoozedUntil.substring(11, 16)
        } else {
            dose.doseTime
        }
        findViewById<TextView>(R.id.tvScheduledTime).text =
            "Scheduled: ${AlarmScheduler.formatReadableTime(displayTime)}"
        val tod = when (dose.timeOfDay) {
            "morning" -> "Morning"
            "afternoon" -> "Afternoon"
            "night" -> "Night"
            else -> ""
        }
        val food = NotificationHelper.formatMealRelation(dose.mealRelation)
        findViewById<TextView>(R.id.tvFoodInstructions).text =
            listOf(tod, food).filter { it.isNotBlank() }.joinToString(" · ")

        findViewById<Button>(R.id.btnSnooze).text =
            getString(R.string.btn_snooze_format, snoozeMinutes)

        findViewById<Button>(R.id.btnTaken).setOnClickListener {
            stopAlertMedia()
            val takenAt = OffsetDateTime.now(ZoneId.systemDefault())
                .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
            db.markDoseTaken(doseId, takenAt)
            AlarmScheduler.cancelAlarm(this, doseId)
            NotificationHelper.cancelDoseNotification(this, doseId)
            SyncWorker.enqueueImmediate(this)
            finish()
        }

        findViewById<Button>(R.id.btnSnooze).setOnClickListener {
            stopAlertMedia()
            AlarmScheduler.scheduleSnooze(this, doseId, snoozeMinutes)
            SyncWorker.enqueueImmediate(this)
            finish()
        }

        if (settings.soundEnabled) {
            startAlertMedia()
        }
    }

    private fun configureLockScreenFlags() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
            val keyguard = getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
            keyguard.requestDismissKeyguard(this, null)
        } else {
            @Suppress("DEPRECATION")
            window.addFlags(
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                    WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON or
                    WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD,
            )
        }
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    private fun startAlertMedia() {
        try {
            val uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)
                ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
            ringtone = RingtoneManager.getRingtone(applicationContext, uri)?.apply {
                audioAttributes = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ALARM)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                    .build()
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    isLooping = true
                }
                play()
            }
        } catch (_: Exception) {
            // Audio may be unavailable in rare silent environments
        }

        try {
            vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                (getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager).defaultVibrator
            } else {
                @Suppress("DEPRECATION")
                getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
            }
            val pattern = longArrayOf(0, 600, 350, 600)
            vibrator?.vibrate(VibrationEffect.createWaveform(pattern, 0))
        } catch (_: Exception) {
            // Ignore vibration failures
        }
    }

    private fun stopAlertMedia() {
        try {
            ringtone?.stop()
        } catch (_: Exception) {
        }
        ringtone = null
        try {
            vibrator?.cancel()
        } catch (_: Exception) {
        }
        vibrator = null
    }

    override fun onDestroy() {
        stopAlertMedia()
        super.onDestroy()
    }
}
