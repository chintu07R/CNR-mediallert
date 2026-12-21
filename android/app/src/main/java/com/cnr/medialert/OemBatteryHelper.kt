package com.cnr.medialert

import android.app.AlarmManager
import android.app.AlertDialog
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import java.util.Locale

/**
 * Universal reliability helper for Motorola, Samsung, Xiaomi/Redmi, Realme,
 * OnePlus, Vivo, Oppo, and Google Pixel devices.
 */
object OemBatteryHelper {

    fun getDeviceGuidanceMessage(): String {
        val manufacturer = Build.MANUFACTURER.lowercase(Locale.ROOT)
        return when {
            manufacturer.contains("xiaomi") || manufacturer.contains("redmi") || manufacturer.contains("poco") ->
                "On Xiaomi/Redmi/POCO: enable Autostart, set Battery saver to 'No restrictions', and allow 'Display pop-up windows while running in the background'."
            manufacturer.contains("samsung") ->
                "On Samsung: go to Device Care → Battery → Background usage limits and add CNR mediAlert to 'Never sleeping apps'."
            manufacturer.contains("oppo") || manufacturer.contains("realme") || manufacturer.contains("oneplus") ->
                "On Oppo/Realme/OnePlus: enable 'Allow background activity', 'Allow auto-launch', and disable battery optimization for CNR mediAlert."
            manufacturer.contains("vivo") || manufacturer.contains("iqoo") ->
                "On Vivo: enable 'Autostart' and set Background power consumption to 'High background power usage'."
            manufacturer.contains("motorola") ->
                "On Motorola: set Battery usage for CNR mediAlert to 'Unrestricted' so exact alarms fire on time."
            else ->
                "Set Battery usage for CNR mediAlert to 'Unrestricted' and keep Exact Alarms and Notifications enabled for reliable offline alerts."
        }
    }

    fun showReliabilityDialog(context: Context) {
        val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        val ignoringBattery = pm.isIgnoringBatteryOptimizations(context.packageName)
        val exactOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            (context.getSystemService(Context.ALARM_SERVICE) as AlarmManager).canScheduleExactAlarms()
        } else true
        val fullScreenOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            (context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).canUseFullScreenIntent()
        } else true

        val summary = buildString {
            append(getDeviceGuidanceMessage())
            append("\n\nStatus:\n")
            append("• Unrestricted battery: ").append(if (ignoringBattery) "OK" else "Needs action").append('\n')
            append("• Exact alarms: ").append(if (exactOk) "OK" else "Needs action").append('\n')
            append("• Full-screen alarm: ").append(if (fullScreenOk) "OK" else "Needs action")
        }

        val builder = AlertDialog.Builder(context)
            .setTitle("Alarm Reliability Setup")
            .setMessage(summary)
            .setPositiveButton("Battery settings") { _, _ -> requestIgnoreBatteryOptimization(context) }
            .setNeutralButton("Close", null)

        if (!exactOk && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            builder.setNegativeButton("Exact alarms") { _, _ ->
                openIntentSafely(
                    context,
                    Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM).apply {
                        data = Uri.parse("package:${context.packageName}")
                    },
                )
            }
        } else if (!fullScreenOk && Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            builder.setNegativeButton("Full-screen") { _, _ ->
                openIntentSafely(
                    context,
                    Intent(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT).apply {
                        data = Uri.parse("package:${context.packageName}")
                    },
                )
            }
        }
        builder.show()
    }

    fun requestIgnoreBatteryOptimization(context: Context) {
        val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(context.packageName)) {
            openIntentSafely(
                context,
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                    data = Uri.parse("package:${context.packageName}")
                },
            )
            return
        }
        val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
            data = Uri.parse("package:${context.packageName}")
        }
        openIntentSafely(context, intent)
    }

    private fun openIntentSafely(context: Context, intent: Intent) {
        try {
            context.startActivity(intent)
        } catch (_: Exception) {
            try {
                context.startActivity(
                    Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                        data = Uri.parse("package:${context.packageName}")
                    },
                )
            } catch (_: Exception) {
                // Ignore if device restricts settings shortcut
            }
        }
    }
}
