package app.relationos.wear

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import app.relationos.protocol.Card
import app.relationos.protocol.Courier
import app.relationos.protocol.Refresh
import app.relationos.protocol.Reply
import app.relationos.protocol.Request
import app.relationos.protocol.Say
import app.relationos.protocol.Shelf
import app.relationos.protocol.Show
import app.relationos.protocol.Today
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

/** What the last thing the user did came to: still working, or the phone's reply. */
sealed interface Outcome {
    data object Working : Outcome
    data class Answered(val reply: Reply) : Outcome
}

/**
 * The screens' one source of state. It decides nothing about the user's
 * words or the day: it carries actions to the [Courier] and shows what came
 * back.
 */
class WatchModel(
    private val courier: Courier,
    private val store: TodayStore,
    private val lastToday: suspend () -> String?,
) : ViewModel() {
    val today: StateFlow<Today?> = store.today
    val pending: StateFlow<List<Say>> = courier.pending

    private val _outcome = MutableStateFlow<Outcome?>(null)
    val outcome: StateFlow<Outcome?> = _outcome.asStateFlow()

    /** The outcome is something to read (a list, a page), not what an action came to. */
    private val _reading = MutableStateFlow(false)
    val reading: StateFlow<Boolean> = _reading.asStateFlow()

    /** The app came to the front: catch up with the phone. */
    fun open() {
        viewModelScope.launch {
            lastToday()?.let(store::accept)
            courier.flush()
            courier.act(::Refresh) // the phone republishes today if it moved
        }
    }

    fun say(text: String) = run { courier.say(text) }

    fun act(make: (id: String) -> Request) = run { courier.act(make) }

    fun show(shelf: Shelf) = run(reading = true) { courier.act { id -> Show(id, shelf) } }

    /** "Brief me": someone's page. */
    fun brief(entityId: Long) = run(reading = true) { courier.act { id -> Card(id, entityId) } }

    private fun run(reading: Boolean = false, work: suspend () -> Reply) {
        _reading.value = reading
        _outcome.value = Outcome.Working
        viewModelScope.launch { _outcome.value = Outcome.Answered(work()) }
    }

    companion object {
        fun factory(app: RelationWatch): ViewModelProvider.Factory = viewModelFactory {
            initializer { WatchModel(app.courier, app.today, app.link::lastToday) }
        }
    }
}
