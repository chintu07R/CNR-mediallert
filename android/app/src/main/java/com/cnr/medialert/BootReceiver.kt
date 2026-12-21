package com.cnr.medialert

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.UserManager

/**
 * Restores all pending AlarmManager medicine reminders after device restart,
 * app update, or clock/timezone changes.
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val validActions = setOf(
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_MY_PACKAGE_REPLACED,
            Intent.ACTION_TIME_CHANGED,
            Intent.ACTION_TIMEZONE_CHANGED,
        )
        if (intent.action !in validActions) return
        val userManager = context.getSystemService(Context.USER_SERVICE) as? UserManager
        if (userManager != null && !userManager.isUserUnlocked) return
        NotificationHelper.ensureChannels(context)
        AlarmScheduler.rescheduleAllPending(context)
        SyncWorker.enqueuePeriodic(context)
        SyncWorker.enqueueImmediate(context)
    }
}
