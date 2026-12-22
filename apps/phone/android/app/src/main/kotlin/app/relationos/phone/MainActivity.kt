package app.relationos.phone

import android.content.Context
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine

/** The screen: draws the shared engine and leaves it running when closed. */
class MainActivity : FlutterActivity() {
    override fun provideFlutterEngine(context: Context): FlutterEngine =
        RelayEngine.obtain(context)

    // The watch relay may still be using it.
    override fun shouldDestroyEngineWithHost(): Boolean = false
}
