package app.relationos.phone

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import android.provider.Settings
import androidx.core.app.NotificationChannelCompat
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import io.flutter.embedding.engine.FlutterEngine
import org.json.JSONObject

/**
 * The phone's notification tray and alarm clock: the platform side of Dart's
 * `SystemTray` (channel `app.relationos/push`).
 *
 * Dart and the server decide what is shown, when to look next and what a tap
 * means. This class shows a note, sets the one alarm, and carries the whole
 * note inside every tap, so it can be answered after the app was closed.
 * Android mirrors these notifications, buttons included, to a paired watch.
 */
object PushLink {
    const val CHANNEL = "app.relationos/push"
    const val NOTE = "note"
    const val ACTION = "action"
    private const val TIMED = "reminders"
    private const val NUDGES = "nudges"

    private val dart = DartPort(CHANNEL)

    /** The screen, while there is one: only it can ask the user for permission. */
    var asker: (((() -> Unit) -> Unit))? = null

    fun attach(context: Context, engine: FlutterEngine) {
        val app = context.applicationContext
        dart.attach(engine) { call, result ->
            when (call.method) {
                "rights" -> result.success(rights(app))
                "ask" -> {
                    val ask = asker
                    if (ask == null) result.success(rights(app)) else ask { result.success(rights(app)) }
                }
                "askExact" -> {
                    askExact(app)
                    result.success(null)
                }
                "show" -> {
                    show(app, call.arguments as String)
                    result.success(null)
                }
                "clear" -> {
                    NotificationManagerCompat.from(app).cancel(call.arguments as String, 0)
                    result.success(null)
                }
                "wake" -> {
                    PushJob.keepLooking(app)
                    wake(app, (call.arguments as Number).toLong())
                    result.success(null)
                }
                "stop" -> {
                    PushJob.stop(app)
                    alarms(app).cancel(alarm(app))
                    NotificationManagerCompat.from(app).cancelAll()
                    result.success(null)
                }
                else -> return@attach false
            }
            true
        }
    }

    /** One look, or one tap, handed to Dart (a background thread only). */
    fun ask(method: String, arguments: String?): Any? = dart.ask(method, arguments, TIMEOUT_S)

    private fun alarms(context: Context) = context.getSystemService(AlarmManager::class.java)

    private fun exact(context: Context) =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.S || alarms(context).canScheduleExactAlarms()

    private fun rights(context: Context) = mapOf(
        "show" to NotificationManagerCompat.from(context).areNotificationsEnabled(),
        "exact" to exact(context),
    )

    private fun askExact(context: Context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return
        context.startActivity(
            Intent(
                Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM,
                Uri.fromParts("package", context.packageName, null),
            ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        )
    }

    private fun alarm(context: Context) = PendingIntent.getBroadcast(
        context, 0, Intent(context, PushReceiver::class.java), FLAGS,
    )

    /**
     * Counted from now on the clock nobody can set, so a wrong phone clock
     * moves no reminder.
     */
    private fun wake(context: Context, seconds: Long) {
        val at = SystemClock.elapsedRealtime() + seconds * 1000
        val alarms = alarms(context)
        if (exact(context)) {
            try {
                alarms.setExactAndAllowWhileIdle(
                    AlarmManager.ELAPSED_REALTIME_WAKEUP, at, alarm(context),
                )
                return
            } catch (_: SecurityException) {
                // taken back between the question and the call
            }
        }
        alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, alarm(context))
    }

    private fun show(context: Context, json: String) {
        val note = JSONObject(json)
        val tag = note.getString("tag")
        val timed = note.getBoolean("timed")
        val channel = if (timed) TIMED else NUDGES
        val tray = NotificationManagerCompat.from(context)
        if (!tray.areNotificationsEnabled()) return
        tray.createNotificationChannel(
            NotificationChannelCompat.Builder(
                channel,
                if (timed) NotificationManagerCompat.IMPORTANCE_HIGH
                else NotificationManagerCompat.IMPORTANCE_DEFAULT,
            ).setName(context.getString(if (timed) R.string.push_timed else R.string.push_nudges))
                .build(),
        )
        val lines = note.getJSONArray("lines").let { a -> List(a.length()) { a.getString(it) } }
        fun builder() = NotificationCompat.Builder(context, channel)
            .setSmallIcon(R.drawable.ic_pip)
            .setColor(PIP)
        val open = Intent(context, MainActivity::class.java)
            .setAction(Intent.ACTION_VIEW).setData(uri(tag, "open"))
            .putExtra(NOTE, json)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val shown = builder()
            .setContentTitle(note.getString("title"))
            .setContentText(lines.firstOrNull())
            .setStyle(NotificationCompat.BigTextStyle().bigText(lines.joinToString("\n")))
            .setContentIntent(PendingIntent.getActivity(context, 0, open, FLAGS))
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .setPriority(
                if (timed) NotificationCompat.PRIORITY_HIGH else NotificationCompat.PRIORITY_DEFAULT,
            )
            .setCategory(
                if (timed) NotificationCompat.CATEGORY_REMINDER
                else NotificationCompat.CATEGORY_RECOMMENDATION,
            )
            // On a lock screen set to hide private content: that there is
            // something, never who or what.
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setPublicVersion(builder().setContentTitle(context.getString(R.string.push_hidden)).build())
        val actions = note.getJSONArray("actions")
        for (i in 0 until actions.length()) {
            val tap = Intent(context, PushReceiver::class.java).setData(uri(tag, "$i"))
                .putExtra(NOTE, json).putExtra(ACTION, i)
            shown.addAction(
                0, actions.getJSONObject(i).getString("label"),
                PendingIntent.getBroadcast(context, 0, tap, FLAGS),
            )
        }
        try {
            tray.notify(tag, 0, shown.build())
        } catch (_: SecurityException) {
            // taken back just now; Dart sees it at its next look
        }
    }

    /** Two intents differing only in extras are one PendingIntent; the data keeps them apart. */
    private fun uri(tag: String, what: String) = Uri.fromParts("relationos", "$tag/$what", null)

    private const val FLAGS = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    private const val PIP = 0xFF8E6FD1.toInt()
    private const val TIMEOUT_S = 60L
}
