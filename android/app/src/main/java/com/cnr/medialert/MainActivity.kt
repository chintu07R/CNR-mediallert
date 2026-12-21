package com.cnr.medialert

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlarmManager
import android.app.AlertDialog
import android.app.NotificationManager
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
import android.provider.MediaStore
import android.provider.Settings
import android.view.View
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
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
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import java.io.File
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
    private var pendingCameraPhotoUri: Uri? = null
    private var pendingCameraPhotoFile: File? = null
    private var pendingPermissionRequest: PermissionRequest? = null
    private var pendingFileChooserParams: WebChromeClient.FileChooserParams? = null
    private var awaitingCameraForChooser = false
    private var continueAlertPermissionsAfterNotify = false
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
        val cameraUri = pendingCameraPhotoUri
        val cameraFile = pendingCameraPhotoFile
        fileUploadCallback = null
        pendingCameraPhotoUri = null
        pendingCameraPhotoFile = null
        if (callback == null) return@registerForActivityResult

        val uris: Array<Uri>? = if (result.resultCode == RESULT_OK) {
            val picked = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
            when {
                picked != null && picked.isNotEmpty() -> picked
                cameraUri != null && cameraFile != null && cameraFile.exists() && cameraFile.length() > 0L ->
                    arrayOf(cameraUri)
                else -> null
            }
        } else {
            null
        }
        callback.onReceiveValue(uris)
    }

    private val cameraPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        val webRequest = pendingPermissionRequest
        pendingPermissionRequest = null
        if (webRequest != null) {
            if (granted) {
                webRequest.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE))
            } else {
                webRequest.deny()
                Toast.makeText(
                    this,
                    "Camera permission is required to scan prescriptions with the camera.",
                    Toast.LENGTH_LONG,
                ).show()
            }
        }
        if (awaitingCameraForChooser) {
            awaitingCameraForChooser = false
            val params = pendingFileChooserParams
            pendingFileChooserParams = null
            launchGalleryOrCameraChooser(params, includeCamera = granted)
        }
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        val shouldContinue = continueAlertPermissionsAfterNotify
        continueAlertPermissionsAfterNotify = false
        if (!granted) {
            Toast.makeText(
                this,
                "Enable Notifications so CNR mediAlert can deliver medicine alarms.",
                Toast.LENGTH_LONG,
            ).show()
        } else if (shouldContinue) {
            requestNativeAlertPermissions()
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
                    injectNativeAlertHook(view)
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
            override fun onPermissionRequest(request: PermissionRequest?) {
                if (request == null) return
                runOnUiThread {
                    val wantsCamera = request.resources.contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE)
                    if (!wantsCamera) {
                        request.deny()
                        return@runOnUiThread
                    }
                    if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.CAMERA)
                        == PackageManager.PERMISSION_GRANTED
                    ) {
                        request.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE))
                    } else {
                        pendingPermissionRequest?.deny()
                        pendingPermissionRequest = request
                        cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
                    }
                }
            }

            override fun onPermissionRequestCanceled(request: PermissionRequest?) {
                if (pendingPermissionRequest == request) {
                    pendingPermissionRequest = null
                }
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                fileUploadCallback?.onReceiveValue(null)
                fileUploadCallback = filePathCallback
                if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.CAMERA)
                    == PackageManager.PERMISSION_GRANTED
                ) {
                    return launchGalleryOrCameraChooser(fileChooserParams, includeCamera = true)
                }
                pendingFileChooserParams = fileChooserParams
                awaitingCameraForChooser = true
                cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
                return true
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

    private fun launchGalleryOrCameraChooser(
        fileChooserParams: WebChromeClient.FileChooserParams?,
        includeCamera: Boolean,
    ): Boolean {
        return try {
            val galleryIntent = Intent(Intent.ACTION_GET_CONTENT).apply {
                addCategory(Intent.CATEGORY_OPENABLE)
                type = "image/*"
                putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("image/*"))
            }
            val extraIntents = mutableListOf<Intent>()
            if (includeCamera) {
                val cameraIntent = createCameraCaptureIntent()
                if (cameraIntent != null) {
                    extraIntents.add(cameraIntent)
                }
            }
            val chooser = Intent.createChooser(galleryIntent, "Choose prescription image").apply {
                if (extraIntents.isNotEmpty()) {
                    putExtra(Intent.EXTRA_INITIAL_INTENTS, extraIntents.toTypedArray())
                }
            }
            // Also respect direct capture requests from HTML capture attribute.
            if (fileChooserParams?.isCaptureEnabled == true && extraIntents.isNotEmpty()) {
                fileChooserLauncher.launch(extraIntents.first())
            } else {
                fileChooserLauncher.launch(chooser)
            }
            true
        } catch (_: Exception) {
            fileUploadCallback?.onReceiveValue(null)
            fileUploadCallback = null
            pendingCameraPhotoUri = null
            pendingCameraPhotoFile = null
            false
        }
    }

    private fun createCameraCaptureIntent(): Intent? {
        return try {
            val captureIntent = Intent(MediaStore.ACTION_IMAGE_CAPTURE)
            if (captureIntent.resolveActivity(packageManager) == null) return null
            val dir = File(cacheDir, "prescriptions").apply { mkdirs() }
            val photoFile = File(dir, "prescription_${System.currentTimeMillis()}.jpg")
            val photoUri = FileProvider.getUriForFile(
                this,
                "${packageName}.fileprovider",
                photoFile,
            )
            pendingCameraPhotoFile = photoFile
            pendingCameraPhotoUri = photoUri
            captureIntent.putExtra(MediaStore.EXTRA_OUTPUT, photoUri)
            captureIntent.addFlags(
                Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_READ_URI_PERMISSION,
            )
            captureIntent
        } catch (_: Exception) {
            pendingCameraPhotoFile = null
            pendingCameraPhotoUri = null
            null
        }
    }

    private fun injectNativeAlertHook(view: WebView?) {
        val script = """
            (function() {
              if (!window.CNRAndroidBridge || !window.CNRAndroidBridge.enableAlerts) return;
              function bindNativeButton(id) {
                var btn = document.getElementById(id);
                if (!btn || btn.dataset.cnrNativeBound) return;
                btn.dataset.cnrNativeBound = '1';
                btn.addEventListener('click', function(ev) {
                  ev.preventDefault();
                  ev.stopImmediatePropagation();
                  window.CNRAndroidBridge.enableAlerts();
                }, true);
              }
              bindNativeButton('pushButton');
              bindNativeButton('profileEnablePushBtn');
              var status = document.getElementById('appStatus');
              if (status && /cannot show system notifications/i.test(status.textContent || '')) {
                status.textContent = '';
              }
              var pushStatus = document.getElementById('profilePushStatus');
              if (pushStatus) {
                pushStatus.textContent = 'Managed natively by CNR mediAlert Android app';
              }
            })();
        """.trimIndent()
        view?.evaluateJavascript(script, null)
    }

    private fun requestNativeAlertPermissions() {
        val missingNotifications = Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        val missingExactAlarms = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
            !(getSystemService(Context.ALARM_SERVICE) as AlarmManager).canScheduleExactAlarms()
        val missingFullScreen = Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE &&
            !(getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).canUseFullScreenIntent()

        if (!missingNotifications && !missingExactAlarms && !missingFullScreen) {
            Toast.makeText(
                this,
                "All native medicine alert permissions are already enabled.",
                Toast.LENGTH_SHORT,
            ).show()
            return
        }

        val steps = mutableListOf<String>()
        if (missingNotifications) steps.add("• Notifications (required for medicine alerts)")
        if (missingExactAlarms) steps.add("• Alarms & reminders (exact timing)")
        if (missingFullScreen) steps.add("• Full-screen notifications (lock-screen alarm)")

        val builder = AlertDialog.Builder(this)
            .setTitle("Enable Medicine Alerts")
            .setMessage("Allow these native Android permissions so alarms always ring on time:\n\n${steps.joinToString("\n")}")
            .setNeutralButton("Close", null)

        when {
            missingNotifications -> {
                builder.setPositiveButton("Allow Notifications") { _, _ ->
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                        continueAlertPermissionsAfterNotify = true
                        notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                    }
                }
            }
            missingExactAlarms -> {
                builder.setPositiveButton("Allow Exact Alarms") { _, _ ->
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                        openSettingsSafely(
                            Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM).apply {
                                data = Uri.parse("package:$packageName")
                            },
                        )
                    }
                }
            }
            missingFullScreen -> {
                builder.setPositiveButton("Allow Full-Screen") { _, _ ->
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                        openSettingsSafely(
                            Intent(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT).apply {
                                data = Uri.parse("package:$packageName")
                            },
                        )
                    }
                }
            }
        }
        builder.show()
    }

    private fun openSettingsSafely(intent: Intent) {
        try {
            startActivity(intent)
        } catch (_: Exception) {
            try {
                startActivity(
                    Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                        data = Uri.parse("package:$packageName")
                    },
                )
            } catch (_: Exception) {
                // Ignore if device restricts settings shortcut
            }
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

        @JavascriptInterface
        fun enableAlerts() {
            runOnUiThread { requestNativeAlertPermissions() }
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
