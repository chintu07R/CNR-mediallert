package com.cnr.medialert

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import java.util.concurrent.Executors

/**
 * Main native container hosting the existing CNR mediAlert Flask dashboard,
 * exposing the JS sync bridge, handling camera/gallery uploads, and requesting
 * notification/alarm reliability permissions on all compatible Android phones.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var webView: WebView
    private lateinit var tvSyncStatus: TextView
    private var fileUploadCallback: ValueCallback<Array<Uri>>? = null
    private val executor = Executors.newSingleThreadExecutor()

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) { result ->
        val callback = fileUploadCallback
        fileUploadCallback = null
        if (callback == null) return@registerForActivityResult
        val uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
        callback.onReceiveValue(uris)
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (!granted) {
            Toast.makeText(
                this,
                "Enable Notifications so CNR mediAlert can deliver medicine alarms.",
                Toast.LENGTH_LONG,
            ).show()
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        NotificationHelper.ensureChannels(this)
        SyncWorker.enqueuePeriodic(this)
        requestRuntimePermissions()

        webView = findViewById(R.id.webView)
        tvSyncStatus = findViewById(R.id.tvSyncStatus)

        findViewById<Button>(R.id.btnSync).setOnClickListener { triggerSyncNow(showToast = true) }
        findViewById<Button>(R.id.btnDeviceSetup).setOnClickListener {
            showSetupMenu()
        }

        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            allowFileAccess = false
            cacheMode = WebSettings.LOAD_DEFAULT
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
        }
        webView.addJavascriptInterface(AndroidBridge(), "CNRAndroidBridge")

        webView.webViewClient = object : WebViewClient() {
            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                CookieManager.getInstance().flush()
                triggerSyncNow(showToast = false)
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                fileUploadCallback?.onReceiveValue(null)
                fileUploadCallback = filePathCallback
                return try {
                    val intent = fileChooserParams?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "image/*"
                    }
                    fileChooserLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    fileUploadCallback = null
                    false
                }
            }
        }

        val serverUrl = ApiSyncClient.getServerUrl(this)
        if (serverUrl.contains("YOUR-RENDER-APP")) {
            promptForServerUrl()
        } else {
            webView.loadUrl(serverUrl)
        }
    }

    private fun requestRuntimePermissions() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun showSetupMenu() {
        val options = arrayOf(
            "Alarm reliability & battery setup",
            "Change Flask server URL",
            "Test full-screen alarm screen",
        )
        AlertDialog.Builder(this)
            .setTitle("CNR mediAlert Setup")
            .setItems(options) { _, which ->
                when (which) {
                    0 -> OemBatteryHelper.showReliabilityDialog(this)
                    1 -> promptForServerUrl()
                    2 -> showLocalAlarmPreview()
                }
            }
            .show()
    }

    private fun promptForServerUrl() {
        val input = EditText(this).apply {
            hint = "https://your-app.onrender.com"
            setText(ApiSyncClient.getServerUrl(this@MainActivity).takeUnless { it.contains("YOUR-RENDER-APP") } ?: "")
        }
        AlertDialog.Builder(this)
            .setTitle(getString(R.string.server_url_title))
            .setMessage("Enter the URL of your existing CNR mediAlert Flask server:")
            .setView(input)
            .setPositiveButton("Save & Open") { _, _ ->
                val url = input.text.toString().trim().trimEnd('/')
                if (url.startsWith("http://") || url.startsWith("https://")) {
                    ApiSyncClient.setServerUrl(this, url)
                    webView.loadUrl(url)
                } else {
                    Toast.makeText(this, "Enter a valid http:// or https:// URL.", Toast.LENGTH_SHORT).show()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun showLocalAlarmPreview() {
        val db = ReminderDatabaseHelper(this)
        val firstPending = db.getPendingDoses().firstOrNull()
        if (firstPending != null) {
            startActivity(
                Intent(this, AlarmActivity::class.java).apply {
                    putExtra(AlarmScheduler.EXTRA_DOSE_ID, firstPending.id)
                },
            )
        } else {
            Toast.makeText(
                this,
                "Save and sync a verified medicine reminder first to preview the native alarm.",
                Toast.LENGTH_LONG,
            ).show()
        }
    }

    private fun triggerSyncNow(showToast: Boolean) {
        executor.execute {
            val ok = ApiSyncClient.syncNow(applicationContext)
            runOnUiThread {
                val pendingCount = ReminderDatabaseHelper(this).getPendingDoses().size
                tvSyncStatus.text = if (ok) {
                    "Synced · $pendingCount offline alarm(s)"
                } else {
                    "Offline mode · $pendingCount saved alarm(s)"
                }
                if (showToast) {
                    Toast.makeText(
                        this,
                        if (ok) "Alarms synchronized with Flask server." else "Using saved local alarms (sign in or connect to sync).",
                        Toast.LENGTH_SHORT,
                    ).show()
                }
            }
        }
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun syncReminders() {
            triggerSyncNow(showToast = false)
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack()
        } else {
            super.onBackPressed()
        }
    }

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }
}
