# Keep CNR mediAlert WebView JS bridge methods
-keepclassmembers class com.cnr.medialert.MainActivity$AndroidBridge {
    @android.webkit.JavascriptInterface <methods>;
}
