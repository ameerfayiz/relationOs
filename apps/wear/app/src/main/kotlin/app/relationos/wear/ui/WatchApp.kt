package app.relationos.wear.ui

import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.wear.compose.material3.AppScaffold
import androidx.wear.compose.navigation.SwipeDismissableNavHost
import androidx.wear.compose.navigation.composable
import androidx.wear.compose.navigation.rememberSwipeDismissableNavController
import app.relationos.wear.R
import app.relationos.wear.WatchModel

/** Routes. Items and questions are addressed by their place in today. */
private object Route {
    const val HOME = "home"
    const val LISTEN = "listen"
    const val ITEM = "item/{at}"
    const val WHICH = "which/{at}"
    const val RESULT = "result"
    fun item(at: Int) = "item/$at"
    fun which(at: Int) = "which/$at"
}

@Composable
fun WatchApp(model: WatchModel) {
    val nav = rememberSwipeDismissableNavController()
    val today by model.today.collectAsStateWithLifecycle()
    val pending by model.pending.collectAsStateWithLifecycle()
    val outcome by model.outcome.collectAsStateWithLifecycle()

    val reading by model.reading.collectAsStateWithLifecycle()

    // Every action lands on the result screen, replacing the screen it came from.
    fun showResult() = nav.navigate(Route.RESULT) {
        popUpTo(Route.HOME)
    }

    val said: (String) -> Unit = { model.say(it); showResult() }
    val sheet = rememberSpeechSheet(stringResource(R.string.listening_prompt), said)
    val talk = rememberTalk(listen = { nav.navigate(Route.LISTEN) }, sheet = sheet)

    RelationTheme {
        AppScaffold {
            SwipeDismissableNavHost(navController = nav, startDestination = Route.HOME) {
                composable(Route.HOME) {
                    HomeScreen(
                        today = today,
                        kept = pending.size,
                        onTalk = talk,
                        onItem = { nav.navigate(Route.item(it)) },
                        onQuestion = { nav.navigate(Route.which(it)) },
                        onShow = { model.show(it); showResult() },
                    )
                }
                composable(Route.LISTEN) {
                    ListenScreen(
                        onHeard = said,
                        onSilence = { nav.popBackStack(Route.HOME, inclusive = false) },
                        onTrouble = { nav.popBackStack(Route.HOME, inclusive = false); sheet() },
                    )
                }
                composable(Route.ITEM) { entry ->
                    val item = entry.arguments?.getString("at")?.toIntOrNull()
                        ?.let { today?.items?.getOrNull(it) }
                    if (item == null) {
                        nav.popBackStack()
                    } else {
                        ItemScreen(
                            item,
                            onAct = { make -> model.act(make); showResult() },
                            onBrief = { model.brief(it); showResult() },
                        )
                    }
                }
                composable(Route.WHICH) { entry ->
                    val question = entry.arguments?.getString("at")?.toIntOrNull()
                        ?.let { today?.questions?.getOrNull(it) }
                    if (question == null) {
                        nav.popBackStack()
                    } else {
                        WhichScreen(question) { make -> model.act(make); showResult() }
                    }
                }
                composable(Route.RESULT) {
                    ResultScreen(
                        outcome = outcome,
                        reading = reading,
                        onAct = { make -> model.act(make) },
                        onBrief = { model.brief(it) },
                        onClose = { nav.popBackStack(Route.HOME, inclusive = false) },
                    )
                }
            }
        }
    }
}
