package app.relationos.phone

import android.content.Context
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.embedding.engine.FlutterEngineCache
import io.flutter.embedding.engine.dart.DartExecutor

/**
 * The ONE Flutter engine of the app process, shared by the screen
 * ([MainActivity]), the watch relay ([WearRelayService]) and the notifications
 * ([PushJob]).
 *
 * The Dart side owns the session, the outbox and the relay; two engines would
 * be two writers of one outbox file and two refreshers of one session (a
 * rotated refresh token presented twice ends the session). So the watch,
 * arriving while the app is closed, starts this engine headless, and an
 * activity opened later draws on the same one.
 */
object RelayEngine {
    private const val ID = "relationos"

    /** Main thread only (Flutter's rule for creating and running an engine). */
    fun obtain(context: Context): FlutterEngine {
        FlutterEngineCache.getInstance().get(ID)?.let { return it }
        val app = context.applicationContext
        val engine = FlutterEngine(app)
        WearLink.attach(app, engine)
        PushLink.attach(app, engine)
        engine.dartExecutor.executeDartEntrypoint(DartExecutor.DartEntrypoint.createDefault())
        FlutterEngineCache.getInstance().put(ID, engine)
        return engine
    }
}
