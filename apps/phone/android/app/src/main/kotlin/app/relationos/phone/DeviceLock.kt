package app.relationos.phone

import android.app.Activity
import android.app.KeyguardManager
import android.hardware.biometrics.BiometricManager.Authenticators
import android.hardware.biometrics.BiometricPrompt
import android.os.Build
import android.os.CancellationSignal
import android.view.WindowManager
import androidx.annotation.RequiresApi
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

/**
 * The phone's own fingerprint, face or PIN, for Dart's `AppLock`: this class
 * asks Android whether the owner is here and keeps nothing.
 */
class DeviceLock(private val activity: Activity, engine: FlutterEngine) {
    private val channel = MethodChannel(engine.dartExecutor.binaryMessenger, CHANNEL)
    private val keyguard = activity.getSystemService(KeyguardManager::class.java)
    private var waiting: MethodChannel.Result? = null

    init {
        apply()                                 // a new window forgets the flag
        channel.setMethodCallHandler { call, result ->
            when (call.method) {
                "available" -> result.success(keyguard.isDeviceSecure)
                "confirm" -> confirm(result)
                "hide" -> {
                    hidden = call.arguments as Boolean
                    apply()
                    result.success(true)
                }
                else -> result.notImplemented()
            }
        }
    }

    /** The engine outlives the screen: leave it no handler and nobody waiting. */
    fun detach() {
        channel.setMethodCallHandler(null)
        answer(false)
    }

    /** True when [requestCode] was this class's own. */
    fun onActivityResult(requestCode: Int, resultCode: Int): Boolean {
        if (requestCode != CONFIRM) return false
        answer(resultCode == Activity.RESULT_OK)
        return true
    }

    private fun apply() {
        val flag = WindowManager.LayoutParams.FLAG_SECURE
        if (hidden) activity.window.addFlags(flag) else activity.window.clearFlags(flag)
    }

    private fun answer(yes: Boolean) {
        waiting?.success(yes)
        waiting = null
    }

    private fun confirm(result: MethodChannel.Result) {
        answer(false)
        if (!keyguard.isDeviceSecure) return result.success(false)
        waiting = result
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) prompt() else screen()
    }

    @RequiresApi(Build.VERSION_CODES.Q)
    private fun prompt() {
        val mine = waiting
        BiometricPrompt.Builder(activity)
            .setTitle(activity.getString(R.string.lock_title))
            .apply {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    setAllowedAuthenticators(
                        Authenticators.BIOMETRIC_WEAK or Authenticators.DEVICE_CREDENTIAL,
                    )
                } else {
                    @Suppress("DEPRECATION")
                    setDeviceCredentialAllowed(true)
                }
            }
            .build()
            .authenticate(
                CancellationSignal(), activity.mainExecutor,
                object : BiometricPrompt.AuthenticationCallback() {
                    // A wrong finger is not the end: Android asks again itself.
                    override fun onAuthenticationSucceeded(r: BiometricPrompt.AuthenticationResult?) {
                        if (waiting === mine) answer(true)
                    }

                    override fun onAuthenticationError(code: Int, message: CharSequence?) {
                        if (waiting === mine) answer(false)
                    }
                },
            )
    }

    @Suppress("DEPRECATION")                    // the only way before Android 10
    private fun screen() {
        val ask = keyguard.createConfirmDeviceCredentialIntent(
            activity.getString(R.string.lock_title), null,
        ) ?: return answer(false)
        activity.startActivityForResult(ask, CONFIRM)
    }

    private companion object {
        const val CHANNEL = "app.relationos/lock"
        const val CONFIRM = 0x5a2
        var hidden = false
    }
}
