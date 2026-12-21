package app.relationos.wear

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.viewModels
import app.relationos.wear.ui.WatchApp

class MainActivity : ComponentActivity() {
    private val model: WatchModel by viewModels { WatchModel.factory(RelationWatch.of(this)) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent { WatchApp(model) }
    }

    override fun onResume() {
        super.onResume()
        model.open()
    }
}
