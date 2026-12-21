package com.cnr.medialert

import android.content.Context
import android.webkit.CookieManager
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL

/**
 * Synchronizes local SQLite reminder records with the existing Flask backend
 * using the authenticated WebView session cookies.
 */
object ApiSyncClient {
    const val PREFS_NAME = "cnr_medialert_prefs"
    const val KEY_SERVER_URL = "server_url"

    fun getServerUrl(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val saved = prefs.getString(KEY_SERVER_URL, "")?.trim().orEmpty()
        return saved.ifBlank { BuildConfig.DEFAULT_SERVER_URL }.trimEnd('/')
    }

    fun setServerUrl(context: Context, url: String) {
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SERVER_URL, url.trim().trimEnd('/'))
            .apply()
    }

    fun syncNow(context: Context): Boolean {
        val baseUrl = getServerUrl(context)
        if (baseUrl.contains("YOUR-RENDER-APP")) return false
        val cookies = CookieManager.getInstance().getCookie(baseUrl) ?: return false
        if (cookies.isBlank()) return false

        val db = ReminderDatabaseHelper(context)

        // 1. Push any offline TAKEN / SNOOZE actions first.
        val pendingEvents = db.getPendingSyncEvents()
        if (pendingEvents.isNotEmpty()) {
            val eventArray = JSONArray()
            for (ev in pendingEvents) {
                eventArray.put(
                    JSONObject().apply {
                        put("dose_id", ev.doseId)
                        put("action", ev.action)
                        put("occurred_at", ev.occurredAt)
                        if (ev.snoozedUntil.isNotBlank()) put("snoozed_until", ev.snoozedUntil)
                        if (ev.snoozeMinutes > 0) put("snooze_minutes", ev.snoozeMinutes)
                    },
                )
            }
            val body = JSONObject().put("events", eventArray).toString()
            val response = requestJson("$baseUrl/api/sync/dose-events", "POST", cookies, body)
            if (response != null) {
                db.deleteSyncEvents(pendingEvents.map { it.id })
            }
        }

        // 2. Pull updated settings and upcoming 7 days of verified doses.
        val pullJson = requestJson("$baseUrl/api/sync/reminders?days=7", "GET", cookies, null)
            ?: return false
        val obj = JSONObject(pullJson)

        obj.optJSONObject("settings")?.let { s ->
            db.saveSettings(
                ReminderSettings(
                    repeatIntervalMinutes = s.optInt("repeat_interval_minutes", 5),
                    snoozeMinutes = s.optInt("snooze_minutes", 5),
                    maxRepeats = s.optInt("max_repeats", 6),
                    quietHoursStart = s.optString("quiet_hours_start", ""),
                    quietHoursEnd = s.optString("quiet_hours_end", ""),
                    soundEnabled = s.optBoolean("sound_enabled", true),
                ),
            )
        }

        val dosesArray = obj.optJSONArray("doses") ?: JSONArray()
        val parsedDoses = ArrayList<LocalDose>(dosesArray.length())
        for (i in 0 until dosesArray.length()) {
            val d = dosesArray.getJSONObject(i)
            parsedDoses.add(
                LocalDose(
                    id = d.getInt("id"),
                    medicineId = d.getInt("medicine_id"),
                    medicineName = d.optString("name", d.optString("medicine_name", "Medicine")),
                    dosage = d.optString("dosage", d.optString("medicine_dosage", "")),
                    timeOfDay = d.optString("time_of_day", ""),
                    mealRelation = d.optString("meal_relation", ""),
                    doseDate = d.getString("dose_date"),
                    doseTime = d.getString("dose_time"),
                    status = d.optString("status", "pending"),
                    snoozedUntil = d.optString("snoozed_until", ""),
                    actualTakenAt = d.optString("actual_taken_at", ""),
                    repeatCount = 0,
                ),
            )
        }
        db.upsertDosesFromServer(parsedDoses)
        AlarmScheduler.rescheduleAllPending(context)
        return true
    }

    private fun requestJson(
        urlStr: String,
        method: String,
        cookieHeader: String,
        jsonBody: String?,
    ): String? {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = 10_000
                readTimeout = 15_000
                setRequestProperty("Cookie", cookieHeader)
                setRequestProperty("Accept", "application/json")
                if (jsonBody != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                    OutputStreamWriter(outputStream, Charsets.UTF_8).use { it.write(jsonBody) }
                }
            }
            if (conn.responseCode in 200..299) {
                BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { it.readText() }
            } else {
                null
            }
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }
}
