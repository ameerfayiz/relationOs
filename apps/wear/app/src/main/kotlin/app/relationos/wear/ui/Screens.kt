package app.relationos.wear.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.wear.compose.foundation.lazy.TransformingLazyColumn
import androidx.wear.compose.foundation.lazy.TransformingLazyColumnScope
import androidx.wear.compose.foundation.lazy.rememberTransformingLazyColumnState
import androidx.wear.compose.material3.Button
import androidx.wear.compose.material3.CircularProgressIndicator
import androidx.wear.compose.material3.EdgeButton
import androidx.wear.compose.material3.FilledTonalButton
import androidx.wear.compose.material3.ListHeader
import androidx.wear.compose.material3.MaterialTheme
import androidx.wear.compose.material3.OutlinedButton
import androidx.wear.compose.material3.ScreenScaffold
import androidx.wear.compose.material3.Text
import androidx.wear.compose.material3.TitleCard
import app.relationos.protocol.Channel
import app.relationos.protocol.Done
import app.relationos.protocol.Item
import app.relationos.protocol.Kind
import app.relationos.protocol.Question
import app.relationos.protocol.Quiet
import app.relationos.protocol.Reply
import app.relationos.protocol.Request
import app.relationos.protocol.Select
import app.relationos.protocol.Shelf
import app.relationos.protocol.Snooze
import app.relationos.protocol.SnoozeBy
import app.relationos.protocol.Status
import app.relationos.protocol.Today
import app.relationos.protocol.Touch
import app.relationos.wear.Outcome
import app.relationos.wear.R

/** A request the user's tap makes, given the id the courier gives it. */
typealias Make = (id: String) -> Request

/** A scrolling screen with one big button at the bottom edge. */
@Composable
private fun Scroll(
    edge: String,
    onEdge: () -> Unit,
    content: TransformingLazyColumnScope.() -> Unit,
) {
    val state = rememberTransformingLazyColumnState()
    ScreenScaffold(
        scrollState = state,
        edgeButton = { EdgeButton(onClick = onEdge) { Text(edge) } },
    ) { padding ->
        TransformingLazyColumn(
            state = state,
            contentPadding = padding,
            verticalArrangement = Arrangement.spacedBy(4.dp),
            content = content,
        )
    }
}

@Composable
private fun Centered(text: String, style: androidx.compose.ui.text.TextStyle = MaterialTheme.typography.bodyMedium) {
    Text(text, modifier = Modifier.fillMaxWidth(), textAlign = TextAlign.Center, style = style)
}

@Composable
fun HomeScreen(
    today: Today?,
    kept: Int,
    onTalk: (String) -> Unit,
    onItem: (Int) -> Unit,
    onQuestion: (Int) -> Unit,
    onShow: (Shelf) -> Unit,
) {
    val talk = rememberTalk(stringResource(R.string.listening_prompt), onTalk)
    val questions = today?.questions.orEmpty()
    val items = today?.items.orEmpty()
    Scroll(edge = stringResource(R.string.talk), onEdge = talk) {
        item {
            Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.fillMaxWidth()) {
                Pip(if (questions.isNotEmpty()) Mood.ALERT else Mood.IDLE)
                Centered(
                    when {
                        today == null -> stringResource(R.string.no_today)
                        !today.signedIn -> stringResource(R.string.signed_out)
                        items.isEmpty() -> stringResource(R.string.nothing_today)
                        else -> pluralStringResource(R.plurals.things_today, items.size, items.size)
                    },
                    MaterialTheme.typography.titleMedium,
                )
            }
        }
        if (kept > 0) item { Centered(pluralStringResource(R.plurals.kept_on_watch, kept, kept), MaterialTheme.typography.labelSmall) }
        val waiting = today?.waiting ?: 0
        if (waiting > 0) item { Centered(pluralStringResource(R.plurals.waiting_on_phone, waiting, waiting), MaterialTheme.typography.labelSmall) }
        if (questions.isNotEmpty()) {
            item { ListHeader { Text(stringResource(R.string.questions)) } }
            questions.forEachIndexed { at, q ->
                item {
                    FilledTonalButton(
                        onClick = { onQuestion(at) },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text(stringResource(R.string.which, q.reference), maxLines = 1) },
                        secondaryLabel = q.transcript?.let { { Text(it, maxLines = 2) } },
                    )
                }
            }
        }
        if (items.isNotEmpty()) {
            item { ListHeader { Text(stringResource(R.string.today)) } }
            items.forEachIndexed { at, entry ->
                item {
                    TitleCard(
                        onClick = { onItem(at) },
                        title = { Text(entry.entity ?: entry.lead, maxLines = 1) },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text(entry.lead, maxLines = 3) }
                }
            }
        }
        if (today?.signedIn == true) {
            item { ListHeader { Text(stringResource(R.string.look_at)) } }
            Shelf.entries.forEach { shelf ->
                item {
                    OutlinedButton(
                        onClick = { onShow(shelf) },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text(stringResource(labelOf(shelf))) },
                    )
                }
            }
        }
    }
}

private fun labelOf(shelf: Shelf) = when (shelf) {
    Shelf.TODOS -> R.string.todos
    Shelf.WEEK -> R.string.week
    Shelf.ROUTINES -> R.string.routines
    Shelf.PEOPLE -> R.string.people
    Shelf.THINGS -> R.string.things
}

/** One thing on today, with the buttons its kind has (the phone's Today chips). */
@Composable
fun ItemScreen(item: Item, onAct: (Make) -> Unit, onBrief: (Long) -> Unit) {
    val actions: List<Pair<String, Make>> = buildList {
        val fact = item.factId
        val entity = item.entityId
        when (item.kind) {
            Kind.REMINDER -> if (fact != null) {
                add(stringResource(R.string.done) to { id -> Done(id, fact) })
                add(stringResource(R.string.in_an_hour) to { id -> Snooze(id, fact, SnoozeBy.HOUR) })
                add(stringResource(R.string.tomorrow) to { id -> Snooze(id, fact, SnoozeBy.TOMORROW) })
                if (item.repeats) add(stringResource(R.string.stop_repeating) to { id -> Done(id, fact, series = true) })
            }
            Kind.REACH -> if (entity != null) {
                add(stringResource(R.string.called) to { id -> Touch(id, entity, Channel.CALL) })
                add(stringResource(R.string.messaged) to { id -> Touch(id, entity, Channel.MESSAGE) })
                add(stringResource(R.string.not_this_week) to { id -> Quiet(id, entity, 7) })
            }
            else -> Unit
        }
    }
    val (edge, edgeAct) = actions.firstOrNull() ?: (null to null)
    val body: TransformingLazyColumnScope.() -> Unit = {
        item { Centered(item.lead, MaterialTheme.typography.titleMedium) }
        item.entity?.let { name -> item { Centered(name, MaterialTheme.typography.labelMedium) } }
        item.lines.filter { it != item.lead }.forEach { line -> item { Centered("· $line") } }
        actions.drop(1).forEach { (label, make) ->
            item {
                OutlinedButton(onClick = { onAct(make) }, modifier = Modifier.fillMaxWidth(), label = { Text(label) })
            }
        }
        item.entityId?.let { entity ->
            item {
                FilledTonalButton(
                    onClick = { onBrief(entity) },
                    modifier = Modifier.fillMaxWidth(),
                    label = { Text(stringResource(R.string.brief_me)) },
                )
            }
        }
    }
    if (edge != null && edgeAct != null) {
        Scroll(edge = edge, onEdge = { onAct(edgeAct) }, content = body)
    } else {
        val state = rememberTransformingLazyColumnState()
        ScreenScaffold(scrollState = state) { padding ->
            TransformingLazyColumn(state = state, contentPadding = padding, content = body)
        }
    }
}

/** "Which Arjun did you mean?" — nothing is saved until the user picks. */
@Composable
fun WhichScreen(question: Question, onAct: (Make) -> Unit) {
    val state = rememberTransformingLazyColumnState()
    ScreenScaffold(scrollState = state) { padding ->
        TransformingLazyColumn(state = state, contentPadding = padding, verticalArrangement = Arrangement.spacedBy(4.dp)) {
            whichItems(question, onAct)
        }
    }
}

private fun TransformingLazyColumnScope.whichItems(question: Question, onAct: (Make) -> Unit) {
    item {
        Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.fillMaxWidth()) {
            Pip(Mood.THINK, size = 40.dp)
            Centered(stringResource(R.string.which, question.reference), MaterialTheme.typography.titleMedium)
        }
    }
    question.transcript?.let { said -> item { Centered("“$said”", MaterialTheme.typography.labelSmall) } }
    question.candidates.forEach { c ->
        item {
            Button(
                onClick = { onAct { id -> Select(id, question.referenceId, c.id) } },
                modifier = Modifier.fillMaxWidth(),
                label = { Text(c.name, maxLines = 1) },
                secondaryLabel = c.hint?.let { { Text(it, maxLines = 2) } },
            )
        }
    }
    if (question.allowNew) {
        item {
            OutlinedButton(
                onClick = { onAct { id -> Select(id, question.referenceId, null) } },
                modifier = Modifier.fillMaxWidth(),
                label = { Text(stringResource(R.string.someone_new)) },
            )
        }
    }
}

/** What the phone said back: the receipt, an answer, or a question. */
@Composable
fun ResultScreen(
    outcome: Outcome?,
    reading: Boolean,
    onAct: (Make) -> Unit,
    onBrief: (Long) -> Unit,
    onClose: () -> Unit,
) {
    val reply = (outcome as? Outcome.Answered)?.reply
    if (reply == null) {
        Column(
            modifier = Modifier.fillMaxWidth().padding(top = 40.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Pip(Mood.THINK)
            CircularProgressIndicator()
            Text(stringResource(R.string.thinking))
        }
        return
    }
    val question = reply.question
    if (reply.status == Status.ASK && question != null) {
        WhichScreen(question, onAct)
        return
    }
    Scroll(edge = stringResource(R.string.ok), onEdge = onClose) {
        item {
            Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.fillMaxWidth()) {
                Pip(moodOf(reply))
                Centered(reply.answer ?: reply.message ?: defaultText(reply.status), MaterialTheme.typography.bodyMedium)
            }
        }
        reply.lines.forEach { line -> item { Centered("· $line", MaterialTheme.typography.labelSmall) } }
        reply.entries.forEach { entry ->
            item {
                FilledTonalButton(
                    onClick = { onBrief(entry.entityId) },
                    modifier = Modifier.fillMaxWidth(),
                    label = { Text(entry.text, maxLines = 2) },
                )
            }
        }
        if (reply.offers.isNotEmpty()) {
            item { ListHeader { Text(stringResource(if (reading) R.string.tap_when_done else R.string.finish_this)) } }
            reply.offers.forEach { offer ->
                item {
                    FilledTonalButton(
                        onClick = { onAct { id -> Done(id, offer.factId) } },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text(if (reading) offer.text else stringResource(R.string.yes_done), maxLines = 2) },
                        secondaryLabel = if (reading) null else ({ Text(offer.text, maxLines = 2) }),
                    )
                }
            }
        }
    }
}

private fun moodOf(reply: Reply) = when (reply.status) {
    Status.DONE -> Mood.HAPPY
    Status.ASK -> Mood.THINK
    Status.KEPT -> Mood.IDLE
    Status.OFFLINE, Status.REFUSED, Status.SIGNED_OUT -> Mood.ALERT
}

@Composable
private fun defaultText(status: Status) = stringResource(
    when (status) {
        Status.DONE, Status.ASK -> R.string.status_done
        Status.KEPT -> R.string.status_kept
        Status.OFFLINE -> R.string.status_offline
        Status.REFUSED -> R.string.status_refused
        Status.SIGNED_OUT -> R.string.status_signed_out
    },
)
