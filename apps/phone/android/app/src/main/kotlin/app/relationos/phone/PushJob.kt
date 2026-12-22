package app.relationos.phone

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.PersistableBundle
import kotlin.concurrent.thread

/** The alarm rang, or a button on a notification was tapped: both need the app awake. */
class PushReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val note = intent.getStringExtra(PushLink.NOTE)
        PushJob.now(context, note, intent.getIntExtra(PushLink.ACTION, 0))
    }
}

/**
 * Runs Dart for one look or one tap, with the app closed. A receiver has
 * seconds; a job has the minutes a slow server may need.
 *
 * No network condition: Android counts a home network without internet as
 * none, and the server may be on one. Offline, Dart says so and looks again.
 */
class PushJob : JobService() {
    override fun onStartJob(params: JobParameters): Boolean {
        RelayEngine.obtain(this)
        val note = params.extras.getString(PushLink.NOTE)
        val action = params.extras.getInt(PushLink.ACTION)
        thread(name = "push") {
            if (note == null) PushLink.ask("wake", null)
            else PushLink.ask("action", """{"note":$note,"action":$action}""")
            jobFinished(params, false)
        }
        return true
    }

    // Stopped by Android: the alarm or the next regular look goes on from here.
    override fun onStopJob(params: JobParameters): Boolean = false

    companion object {
        private const val REGULAR = 1
        private const val LOOK = 2
        private const val TAPS = 1000
        private const val EVERY_MS = 15 * 60 * 1000L

        private fun jobs(context: Context) = context.getSystemService(JobScheduler::class.java)

        private fun job(context: Context, id: Int) =
            JobInfo.Builder(id, ComponentName(context, PushJob::class.java))

        /** Under the alarm: a look every 15 minutes, kept through a restart of the phone. */
        fun keepLooking(context: Context) {
            if (jobs(context).getPendingJob(REGULAR) != null) return
            jobs(context).schedule(
                job(context, REGULAR).setPeriodic(EVERY_MS).setPersisted(true).build(),
            )
        }

        fun now(context: Context, note: String?, action: Int) {
            // A tap is its own job: two taps in a row are two answers.
            val id = if (note == null) LOOK else TAPS + ("$note#$action".hashCode() and 0xFFFFFF)
            val extras = PersistableBundle().apply {
                note?.let { putString(PushLink.NOTE, it) }
                putInt(PushLink.ACTION, action)
            }
            val job = job(context, id).setExtras(extras)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                if (jobs(context).schedule(job.setExpedited(true).build())
                    == JobScheduler.RESULT_SUCCESS
                ) return
                job.setExpedited(false)         // today's quota of urgent jobs is spent
            }
            jobs(context).schedule(job.setOverrideDeadline(0).build())
        }

        fun stop(context: Context) {
            jobs(context).cancel(REGULAR)
            jobs(context).cancel(LOOK)
        }
    }
}
