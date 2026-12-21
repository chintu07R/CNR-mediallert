package com.cnr.medialert

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import java.util.concurrent.Executors

/**
 * Full-screen native container hosting the existing CNR mediAlert Flask dashboard,
 * keeping native offline AlarmManager alarms and sync intact.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var webView: WebView
    private lateinit var offlineBanner: View
    private lateinit var loadingOverlay: View
    private lateinit var errorOverlay: View
    private lateinit var tvLoadingMessage: TextView
    private lateinit var tvErrorMessage: TextView
    private lateinit var connectivityManager: ConnectivityManager

    private var fileUploadCallback: ValueCallback<Array<Uri>>? = null
    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())
    private var hasLoadedOnce = false
    private var mainFrameFailed = false
    private var networkCallbackRegistered = false

    private val slowWakeRunnable = Runnable {
        if (loadingOverlay.visibility == View.VISIBLE) {
            tvLoadingMessage.text = getString(R.string.loading_message_slow)
        }
    }

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            runOnUiThread {
                updateOfflineBanner(false)
                if (errorOverlay.visibility == View.VISIBLE && !hasLoadedOnce) {
                    loadDashboardUrl(ApiSyncClient.getServerUrl(this@MainActivity))
                } else {
                    triggerSyncNow()
                }
            }
        }

        override fun onLost(network: Network) {
            runOnUiThread {
                updateOfflineBanner(!isNetworkAvailable())
            }
        }

        override fun onCapabilitiesChanged(network: Network, capabilities: NetworkCapabilities) {
            val online = capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
            runOnUiThread {
                updateOfflineBanner(!online)
            }
        }
    }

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
        // Proper status bar & system bar inset handling across Android 8–15.
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = true
            isAppearanceLightNavigationBars = true
        }

        setContentView(R.layout.activity_main)
        applySystemBarInsets()

        NotificationHelper.ensureChannels(this)
        SyncWorker.enqueuePeriodic(this)
        requestRuntimePermissions()

        webView = findViewById(R.id.webView)
        offlineBanner = findViewById(R.id.offlineBanner)
        loadingOverlay = findViewById(R.id.loadingOverlay)
        errorOverlay = findViewById(R.id.errorOverlay)
        tvLoadingMessage = findViewById(R.id.tvLoadingMessage)
        tvErrorMessage = findViewById(R.id.tvErrorMessage)
        connectivityManager = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager

        findViewById<Button>(R.id.btnRetry).setOnClickListener {
            loadDashboardUrl(ApiSyncClient.getServerUrl(this))
        }
        findViewById<TextView>(R.id.btnOfflineRetry).setOnClickListener {
            loadDashboardUrl(ApiSyncClient.getServerUrl(this))
        }
        findViewById<Button>(R.id.btnOptionalSetup).setOnClickListener {
            showSetupMenu()
        }

        // Persistent cookies & storage so login works and stays signed in.
        val cookieManager = CookieManager.getInstance()
        cookieManager.setAcceptCookie(true)
        cookieManager.setAcceptThirdPartyCookies(webView, true)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            useWideViewPort = true
            loadWithOverviewMode = true
            allowFileAccess = false
            cacheMode = WebSettings.LOAD_DEFAULT
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            mediaPlaybackRequiresUserGesture = false
        }
        webView.addJavascriptInterface(AndroidBridge(), "CNRAndroidBridge")

        webView.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                super.onPageStarted(view, url, favicon)
                mainFrameFailed = false
                if (!hasLoadedOnce) {
                    showLoadingOverlay()
                }
            }

            override fun onPageCommitVisible(view: WebView?, url: String?) {
                super.onPageCommitVisible(view, url)
                if (!mainFrameFailed) {
                    hasLoadedOnce = true
                    hideOverlays()
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                CookieManager.getInstance().flush()
                if (!mainFrameFailed) {
                    hasLoadedOnce = true
                    hideOverlays()
                    triggerSyncNow()
                }
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?,
            ) {
                super.onReceivedError(view, request, error)
                if (request?.isForMainFrame == true) {
                    mainFrameFailed = true
                    showErrorOverlay(!isNetworkAvailable())
                }
            }

            override fun onReceivedHttpError(
                view: WebView?,
                request: WebResourceRequest?,
                errorResponse: WebResourceResponse?,
            ) {
                super.onReceivedHttpError(view, request, errorResponse)
                val code = errorResponse?.statusCode ?: return
                if (request?.isForMainFrame == true && code >= 500) {
                    mainFrameFailed = true
                    showErrorOverlay(!isNetworkAvailable())
                }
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

        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                    }
                }
            },
        )

        registerNetworkObserver()
        updateOfflineBanner(!isNetworkAvailable())

        // Open the Flask dashboard immediately using the default Render URL (no Setup required).
        loadDashboardUrl(ApiSyncClient.getServerUrl(this))
    }

    private fun applySystemBarInsets() {
        val root = findViewById<View>(R.id.rootContainer)
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout(),
            )
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            val bottom = maxOf(bars.bottom, ime.bottom)
            view.setPadding(bars.left, bars.top, bars.right, bottom)
            insets
        }
    }

    private fun loadDashboardUrl(url: String) {
        mainFrameFailed = false
        showLoadingOverlay()
        updateOfflineBanner(!isNetworkAvailable())
        webView.loadUrl(url)
    }

    private fun showLoadingOverlay() {
        mainHandler.removeCallbacks(slowWakeRunnable)
        tvLoadingMessage.text = getString(R.string.loading_message)
        errorOverlay.visibility = View.GONE
        loadingOverlay.visibility = View.VISIBLE
        mainHandler.postDelayed(slowWakeRunnable, 6_000L)
    }

    private fun showErrorOverlay(isOffline: Boolean) {
        mainHandler.removeCallbacks(slowWakeRunnable)
        loadingOverlay.visibility = View.GONE
        tvErrorMessage.text = getString(
            if (isOffline) R.string.error_message_offline else R.string.error_message_server,
        )
        errorOverlay.visibility = View.VISIBLE
        updateOfflineBanner(isOffline)
    }

    private fun hideOverlays() {
        mainHandler.removeCallbacks(slowWakeRunnable)
        loadingOverlay.visibility = View.GONE
        errorOverlay.visibility = View.GONE
    }

    private fun updateOfflineBanner(offline: Boolean) {
        offlineBanner.visibility = if (offline) View.VISIBLE else View.GONE
    }

    private fun isNetworkAvailable(): Boolean {
        val network = connectivityManager.activeNetwork ?: return false
        val caps = connectivityManager.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
            caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
    }

    private fun registerNetworkObserver() {
        if (networkCallbackRegistered) return
        try {
            val request = NetworkRequest.Builder()
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .build()
            connectivityManager.registerNetworkCallback(request, networkCallback)
            networkCallbackRegistered = true
        } catch (_: Exception) {
            networkCallbackRegistered = false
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
            "Reset to default Render URL",
            "Test full-screen alarm screen",
        )
        AlertDialog.Builder(this)
            .setTitle("CNR mediAlert Setup")
            .setItems(options) { _, which ->
                when (which) {
                    0 -> OemBatteryHelper.showReliabilityDialog(this)
                    1 -> promptForServerUrl()
                    2 -> {
                        ApiSyncClient.setServerUrl(this, BuildConfig.DEFAULT_SERVER_URL)
                        hasLoadedOnce = false
                        loadDashboardUrl(BuildConfig.DEFAULT_SERVER_URL)
                    }
                    3 -> showLocalAlarmPreview()
                }
            }
            .show()
    }

    private fun promptForServerUrl() {
        val input = EditText(this).apply {
            hint = BuildConfig.DEFAULT_SERVER_URL
            setText(ApiSyncClient.getServerUrl(this@MainActivity))
        }
        AlertDialog.Builder(this)
            .setTitle(getString(R.string.server_url_title))
            .setMessage("Optional override URL for your CNR mediAlert Flask server:")
            .setView(input)
            .setPositiveButton("Save & Open") { _, _ ->
                val url = input.text.toString().trim().trimEnd('/')
                if (url.startsWith("http://") || url.startsWith("https://")) {
                    ApiSyncClient.setServerUrl(this, url)
                    hasLoadedOnce = false
                    loadDashboardUrl(url)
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

    private fun triggerSyncNow() {
        executor.execute {
            ApiSyncClient.syncNow(applicationContext)
        }
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun syncReminders() {
            triggerSyncNow()
        }

        @JavascriptInterface
        fun openSetup() {
            runOnUiThread { showSetupMenu() }
        }
    }

    override fun onResume() {
        super.onResume()
        updateOfflineBanner(!isNetworkAvailable())
    }

    override fun onPause() {
        CookieManager.getInstance().flush()
        super.onPause()
    }

    override fun onStop() {
        CookieManager.getInstance().flush()
        super.onStop()
    }

    override fun onDestroy() {
        mainHandler.removeCallbacks(slowWakeRunnable)
        if (networkCallbackRegistered) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback)
            } catch (_: Exception) {
            }
            networkCallbackRegistered = false
        }
        executor.shutdownNow()
        super.onDestroy()
    }
}
