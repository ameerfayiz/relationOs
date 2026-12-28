// relationOs Mini App — a client of the /v1 API like the bot, nothing more.
// Every action calls an endpoint the bot already uses; nothing is decided
// here (intent, identity, timing and dates all come from the server).
// Names and facts are user-typed: they are only ever set as text (h() below
// builds nodes and text nodes, never parses markup), and the CSP forbids inline script anyway.
"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const API = "/v1";
const DAYS = { 7: "week", 14: "2 weeks", 30: "month", 60: "2 months",
               90: "3 months", 180: "6 months", 365: "year" };
const TOUCH = [["📞 call", "call"], ["☕ met", "met"], ["💬 message", "message"]];
const RHYTHMS = [["2 weeks", 14], ["month", 30], ["3 months", 90], ["off", null]];
// A day of a routine's history, by the server's state (null = no occurrence).
const CELL = { done: "✅", missed: "✗", moved: "↷", open: "○" };
// Screens reached from a tab keep that tab lit.
const TAB_OF = { week: "today", routines: "today" };

// ---- credentials: Telegram's signed initData, or (development only, on a
// server that allows unauthenticated loopback use) ?user=<telegram id>.
function credentials() {
  if (tg && tg.initData) return { Authorization: "tma " + tg.initData };
  const dev = new URLSearchParams(location.search).get("user");
  if (dev && /^\d+$/.test(dev)) return { "X-User-Id": "telegram:" + dev };
  return null;
}
const AUTH = credentials();

function newKey() {        // one key per user action: a retry repeats it
  return (crypto.randomUUID && crypto.randomUUID()) ||
    Date.now().toString(36) + Math.random().toString(36).slice(2);
}

async function api(method, path, body, key) {
  const headers = { ...AUTH };
  const form = body instanceof FormData;         // a file: the browser names its type
  if (body !== undefined && !form) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const r = await fetch(API + path, {
    method, headers, body: body === undefined || form ? body : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data.detail;
    throw new Error(typeof d === "string" ? d
      : r.status === 413 ? "that file is too big" : `request failed (${r.status})`);
  }
  return data;
}

// ---- DOM: text-only construction.
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el[k] = v;
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const view = () => document.getElementById("view");
function show(...nodes) { view().replaceChildren(...nodes.flat(Infinity).filter((n) => n)); window.scrollTo(0, 0); }

let toastTimer;
function toast(text) {
  const t = document.getElementById("toast");
  t.textContent = text; t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 2600);
}
function guard(fn) {       // every tap: errors become a toast, never a dead page
  return async (ev) => {
    const btn = ev && ev.currentTarget;
    if (btn) btn.disabled = true;
    try { await fn(ev); } catch (e) { toast("⚠️ " + e.message); }
    finally { if (btn) btn.disabled = false; }
  };
}

const when = (f) => {
  if (!f.event_date) return "";
  return " @" + f.event_date + (f.event_time ? " " + f.event_time : "");
};
const touchLine = (t) => t ? `last touch: ${t.channel} ${t.ago}` : "no conversation logged yet";
const kindBadge = (word) => word ? h("span", { class: "badge" }, word) : null;

// ---- navigation: tabs + a back stack for person pages.
const stack = [];
function setTab(name) {
  for (const b of document.querySelectorAll("#tabs button"))
    b.classList.toggle("on", b.dataset.view === name);
}
function go(name, arg, push = true) {
  if (push && stack.length && stack[stack.length - 1][0] === name &&
      stack[stack.length - 1][1] === arg) push = false;
  if (push) stack.push([name, arg]);
  if (tg) (stack.length > 1 ? tg.BackButton.show() : tg.BackButton.hide());
  if (VIEWS[name] !== VIEWS.person) setTab(TAB_OF[name] || name);
  VIEWS[name](arg).catch((e) => show(h("p", { class: "muted" }, "⚠️ " + e.message)));
}
function back() {
  stack.pop();
  const [name, arg] = stack[stack.length - 1] || ["today"];
  go(name, arg, false);
}

// ---- actions shared by several screens.
function touchChips(entityId) {
  return TOUCH.map(([label, channel]) => h("button", {
    onclick: guard(async () => {
      const r = await api("POST", `/entities/${entityId}/touch`, { channel }, newKey());
      toast(r.replayed ? "✓ already logged" : `✓ logged: ${label}`);
    }),
  }, label));
}
function rhythmChips(entityId, after) {
  return RHYTHMS.map(([label, days]) => h("button", {
    onclick: guard(async () => {
      const r = await api("PUT", `/entities/${entityId}/cadence`, { every_days: days });
      toast(r.every_days ? `🔁 nudge after ${r.span}` : "🔕 no rhythm");
      if (after) after();
    }),
  }, label));
}

// ---- Today: what is due (a pure read — the bot's push is what consumes it).
async function today() {
  const r = await api("GET", "/due-briefings");
  const more = h("div", { class: "chips" },
    h("button", { onclick: () => go("week") }, "📅 this week ›"),
    h("button", { onclick: () => go("routines") }, "🔁 your routines ›"));
  if (!r.due.length)
    return show(h("p", { class: "muted" }, "Nothing due right now. Add a note, or set a rhythm on someone you want to keep in touch with."), more);
  show(r.due.map(dueCard), more);
}

// A loop closes by one route (POST /loops/{id}/resolve) — the push's ✅ done.
// For a routine it settles the occurrence nearest today, so only a one-shot or
// today's occurrence is offered the button.
function doneButton(factId, label, after) {
  return h("button", { class: "chip primary", onclick: guard(async () => {
    await api("POST", `/loops/${factId}/resolve`);
    toast("✅ done");                      // the reloaded view says what is next
    await after();
  }) }, label);
}

// ---- This week: GET /agenda — every occurrence, day by day. Labels,
// distances and the neighbouring spans (prev/next) are the server's; nothing
// here computes a date. `start` is the span being browsed (default: today).
async function week(start) {
  const r = await api("GET", "/agenda?days=7" + (start ? "&start=" + encodeURIComponent(start) : ""));
  const browsing = r.start !== r.today;
  const nav = h("div", { class: "row" },
    h("button", { class: "chip", onclick: () => go("week", r.prev) }, "◀ earlier"),
    browsing ? h("button", { class: "chip", onclick: () => go("week") }, "today") : null,
    h("button", { class: "chip", onclick: () => go("week", r.next) }, "later ▶"));
  const out = [h("h2", null, browsing ? r.label : "This week"), nav];
  if (!r.items.length)
    out.push(h("p", { class: "muted" }, browsing ? "Nothing on your calendar these days."
      : "Nothing on your calendar this week. Tell me a plan, a birthday or a routine and it lands here."));
  let day = null;
  for (const o of r.items) {
    if (o.date !== day) { day = o.date; out.push(h("h3", null, `${o.label} · ${o.when}`)); }
    // A routine's tap settles the occurrence nearest today: offered on today's
    // only. A routine's past day left untapped was missed (ISO dates compare).
    const open = o.is_loop && !o.done && (!o.recurrence || o.date === r.today);
    const missed = o.recurrence && o.is_loop && !o.done && o.date < r.today;
    out.push(h("div", { class: "row" },
      h("div", { class: "grow" },
        h("div", { class: o.done || missed ? "muted" : null },
          (o.is_loop ? (o.done ? "✅ " : missed ? "✗ " : "☐ ") : "") + (o.time ? o.time + " " : "") + o.text),
        h("div", { class: "small muted tap", onclick: () => go("person", o.entity_id) },
          [o.entity, o.repeat && "🔁 " + o.repeat, ...yearly(o)].filter(Boolean).join(" · "))),
      open ? doneButton(o.fact_id, "✅ done", () => week(start)) : null));
  }
  show(out);
}

// What someone's birthday says beside the name (the server's words).
const yearly = (o) => [o.turns, o.gift, o.hint];

// ---- Your routines: GET /routines — each repeating to-do's last week, done
// only where the user tapped it.
async function routines() {
  const r = await api("GET", "/routines");
  if (!r.routines.length)
    return show(h("h2", null, "Your routines"), h("p", { class: "muted" },
      "No repeating to-dos yet. Try: remind me to take my meds every day at 9."));
  show(h("h2", null, "Your routines"), r.routines.map(routineCard),
    h("p", { class: "small muted" }, "✅ done · ✗ missed · ↷ moved · ○ today · oldest day first"));
}
function routineCard(x) {
  const last = x.days[x.days.length - 1];
  return h("div", { class: "card" },
    h("div", { class: "lead" }, "🔁 " + (x.time ? x.time + " " : "") + x.text),
    h("div", { class: "small muted" },
      x.repeat + (x.next ? ` · next ${x.next.label} (${x.next.when})` : "")),
    h("div", { class: "strip" }, x.days.map((c) => h("span", {
      class: "cell " + (c.state || "none"), title: `${c.label}: ${c.state || "no occurrence"}`,
    }, CELL[c.state] || "·"))),
    h("div", { class: "small" }, x.due ? `done ${x.done} of ${x.due}` : "nothing due yet"),
    last && last.state === "open"
      ? h("div", { class: "chips" }, doneButton(x.fact_id, "✅ done today", routines)) : null);
}
function dueCard(item) {
  const facts = item.reason === "reminder" || item.reason === "meeting"
    ? item.briefing.slice(1) : item.briefing;
  const chips = h("div", { class: "chips" });
  const f0 = item.briefing[0];
  if (item.reason === "reminder" && f0) {
    chips.append(
      h("button", { class: "primary", onclick: guard(async (ev) => {
        await api("POST", `/loops/${f0.fact_id}/resolve`);
        ev.target.closest(".card").remove(); toast("✅ done");
      }) }, "✅ done"),
      ...["1h", "tomorrow"].map((by) => h("button", { onclick: guard(async (ev) => {
        await api("POST", `/facts/${f0.fact_id}/snooze`, { by });
        ev.target.closest(".card").remove(); toast(`⏰ moved (${by})`);
      }) }, "⏰ " + by)));
    if (f0.recurrence)            // ✅ done = this time; this ends the routine
      chips.append(h("button", { onclick: guard(async (ev) => {
        await api("POST", `/loops/${f0.fact_id}/resolve`, { series: true });
        ev.target.closest(".card").remove(); toast("🛑 stopped repeating");
      }) }, "🛑 stop repeating"));
  } else if (item.reason === "suggest") {
    chips.append(
      h("button", { class: "primary", onclick: guard(async (ev) => {
        await api("PUT", `/entities/${item.entity_id}/cadence`, { every_days: item.every_days });
        ev.target.closest(".card").remove(); toast("🔁 rhythm set");
      }) }, `🔁 yes, every ${DAYS[item.every_days] || item.every_days + " days"}`),
      h("button", { onclick: (ev) => ev.target.closest(".card").remove() }, "no thanks"));
  } else if (item.reason !== "meeting") {
    chips.append(...touchChips(item.entity_id));
    if (item.reason === "overdue")
      chips.append(h("button", { onclick: guard(async (ev) => {
        await api("POST", `/entities/${item.entity_id}/snooze`, { days: 7 });
        ev.target.closest(".card").remove(); toast("🔕 not this week");
      }) }, "not this week"));
  }
  const icon = { reminder: "⏰", date: "🔔", overdue: "☕", followup: "💬",
                 suggest: "💡", meeting: "📅" }[item.reason] || "•";
  return h("div", { class: "card" },
    h("div", { class: "lead tap", onclick: () => go("person", item.entity_id) },
      `${icon} ${item.entity}`),
    h("div", null, item.lead),
    facts.map((f) => h("div", { class: "small muted" }, "• " + f.text + when(f))),
    chips);
}

// ---- People: search, three views, pages of 50.
const people = { q: "", view: "name", offset: 0 };
async function peopleView() {
  const input = h("input", { type: "search", placeholder: "Search names…", value: people.q });
  const pick = h("select", { onchange: () => { people.view = pick.value; people.offset = 0; load(); } },
    [["name", "A–Z"], ["recent", "Talked recently"], ["overdue", "Overdue"], ["archived", "Archived"]].map(
      ([v, label]) => h("option", { value: v, selected: v === people.view }, label)));
  const list = h("div");
  let timer;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { people.q = input.value.trim(); people.offset = 0; load(); }, 250);
  });
  async function load() {
    const qs = new URLSearchParams({ view: people.view, offset: people.offset, limit: 50 });
    if (people.q) qs.set("q", people.q);
    const r = await api("GET", "/entities?" + qs);
    list.replaceChildren(...personRows(r.entities));
    if (!r.entities.length)
      list.append(h("p", { class: "muted" }, people.view === "name"
        ? "No one matches." : people.view === "recent"
          ? "No conversations logged this year." : people.view === "archived"
            ? "Nothing archived." : "No one is past their rhythm."));
    const nav = h("div", { class: "chips" });
    if (people.offset > 0) nav.append(h("button", { onclick: () => { people.offset -= 50; load(); } }, "‹ previous"));
    if (people.offset + r.entities.length < r.total)
      nav.append(h("button", { onclick: () => { people.offset += 50; load(); } }, "next ›"));
    list.append(h("p", { class: "small muted" },
      r.total ? `${people.offset + 1}–${people.offset + r.entities.length} of ${r.total}` : ""), nav);
  }
  show(h("div", { class: "bar" }, input, pick), list);
  await load();
}
// Put away or bring back, and delete: beside rename on every page but yours.
// A delete is asked about first, in place: the second tap is the answer.
function shelfChips(card) {
  const sure = h("div", { class: "card", hidden: true },
    h("p", null, `Forget everything you told me about ${card.name}? This cannot be undone. The messages you typed stay in your own search.`),
    h("div", { class: "chips" },
      h("button", { class: "chip", onclick: guard(async () => {
        await api("POST", `/forget-entity/${card.entity_id}`, {}, newKey());
        toast(`${card.name} is deleted`);
        location.hash = "#people";
      }) }, "yes, delete"),
      h("button", { class: "chip", onclick: () => { sure.hidden = true; } }, "keep")));
  return [h("div", { class: "chips" },
    h("button", { class: "chip", onclick: guard(async () => {
      await api("PUT", `/entities/${card.entity_id}/archived`, { archived: !card.archived });
      toast(card.archived ? `✓ ${card.name} is back` : `${card.name} is archived`);
      await person(card.entity_id);
    }) }, card.archived ? "📤 bring back" : "🗄 archive"),
    h("button", { class: "chip", onclick: () => { sure.hidden = false; } }, "🗑 delete")), sure];
}

// Rename: the server decides whether the name is somebody else's already.
function renameForm(card) {
  const name = h("input", { type: "text", value: card.name });
  const keep = h("input", { type: "checkbox", checked: true });
  const ask = h("div");
  const send = async (distinct) => {
    const said = { name: name.value.trim(), keep_old: keep.checked, distinct };
    if (!said.name) return;
    const r = await api("PUT", `/entities/${card.entity_id}/name`, said, newKey());
    if (r.renamed) { toast(`✎ ${r.entity.name}`); go("person", card.entity_id, false); return; }
    ask.replaceChildren(h("p", { class: "small" }, `There is already a ${said.name}. The same one?`),
      h("div", { class: "chips" }, r.candidates.map((c) =>
        h("button", { class: "chip primary", onclick: guard(async () => {
          await api("POST", "/confirm", { dup_id: card.entity_id, target_id: c.id });
          toast("✓ joined"); go("person", c.id, false);
        }) }, `yes, join with ${c.name}${c.hint ? ` (${c.hint})` : ""}`)),
        h("button", { class: "chip", onclick: guard(() => send(true)) }, "no, a different one")));
  };
  return [name, h("label", { class: "small" }, keep, ` still answer to “${card.name}”`),
    h("div", { class: "bar" }, h("button", { class: "chip primary", onclick: guard(() => send(false)) }, "save")), ask];
}
function personRows(rows) {
  return rows.map((e) => h("div", { class: "row tap", onclick: () => go("person", e.id) },
    h("div", { class: "grow" },
      h("div", { class: "name" }, e.canonical_name, " ", kindBadge(e.kind_word)),
      h("div", { class: "small muted" },
        e.overdue_days !== undefined ? `${e.overdue_days} day(s) past your rhythm · ` : "",
        e.last_touch ? `${e.last_touch.channel} ${e.last_touch.ago}` : `${e.facts} fact(s)`,
        e.open_loops ? ` · ${e.open_loops} open` : ""))));
}

// ---- Photos: fetched with the credential and shown from memory, which is given
// back as soon as the picture is drawn.
const PHOTOS_SHOWN = 12, PHOTO_SIDE = 1600;
function picture(photo, props) {
  const img = h("img", { alt: photo.caption || "photo", ...props });
  const gone = () => img.replaceWith(h("span", { class: "small muted" }, "(photo not here any more)"));
  fetch(photo.url, { headers: AUTH }).then((r) => r.ok ? r.blob() : Promise.reject(r.status))
    .then((b) => {
      const url = URL.createObjectURL(b);
      img.onload = () => URL.revokeObjectURL(url);
      img.onerror = () => { URL.revokeObjectURL(url); gone(); };
      img.src = url;
    }).catch(gone);
  return img;
}
// The picture as big as it is useful here; what the browser cannot read is
// sent as it is, for the server to judge.
async function smaller(file) {
  try {
    const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
    const k = Math.min(1, PHOTO_SIDE / Math.max(bmp.width, bmp.height));
    const c = h("canvas", { width: Math.round(bmp.width * k), height: Math.round(bmp.height * k) });
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    bmp.close();
    return await new Promise((done) => c.toBlob((b) => done(b || file), "image/jpeg", 0.85));
  } catch (e) { return file; }
}
// Someone's photos: tap one to see it whole and to take it back; add another.
function photoStrip(card, reload) {
  const strip = h("div", { class: "photos" }), big = h("div");
  const add = (list) => strip.append(...list.map((p) => picture(p, { class: "tap",
    onclick: () => big.replaceChildren(h("div", { class: "card" },
      picture(p, { class: "whole", onclick: () => big.replaceChildren() }),
      h("div", { class: "small muted" }, [p.caption, p.said].filter(Boolean).join(" · ")),
      h("button", { class: "chip", onclick: guard(async () => {
        if (!confirm("Remove this photo?")) return;
        await api("POST", `/forget-media/${p.media_id}`); toast("🗑 removed"); reload();
      }) }, "🗑 remove"))) })));
  add(card.photos.slice(0, PHOTOS_SHOWN));
  let at = PHOTOS_SHOWN;
  const more = h("button", { class: "chip", hidden: card.photos.length <= at, onclick: () => {
    add(card.photos.slice(at, at += PHOTOS_SHOWN)); more.hidden = card.photos.length <= at;
  } }, "more…");
  const input = h("input", { type: "file", accept: "image/*", hidden: true,
    onchange: guard(async () => {
      const file = input.files[0];
      input.value = "";
      if (!file) return;
      pick.disabled = true;
      try {
        const form = new FormData();
        form.append("entity_id", card.entity_id);
        form.append("file", await smaller(file), "photo.jpg");
        await api("POST", "/media", form);
        toast("📷 saved"); reload();
      } finally { pick.disabled = false; }
    }) });
  const pick = h("button", { class: "chip", onclick: () => input.click() }, "📷 add a photo");
  return [strip, big, h("div", { class: "bar" }, more, pick, input)];
}
// "Show me a picture of Arjun": the answer to a typed ask.
function photosOf(name) {
  const box = h("div");
  api("GET", `/media/${encodeURIComponent(name)}`).then((r) => {
    if (r.ambiguous) return box.replaceChildren(
      h("div", { class: "lead" }, `Which ${r.ambiguous.reference} did you mean?`),
      h("div", { class: "chips" }, r.ambiguous.candidates.map((c) =>
        h("button", { onclick: () => go("person", c.id) }, c.name + (c.hint ? ` — ${c.hint}` : "")))));
    box.replaceChildren(h("div", { class: "photos" }, r.media.slice(0, PHOTOS_SHOWN)
      .map((p) => picture(p, { class: "tap", onclick: () => go("person", r.entity_id) }))));
  }).catch((e) => box.replaceChildren(h("p", { class: "muted" }, "📷 " + e.message)));
  return box;
}

// ---- Person: the card (/facts?entity_id) + the 1-hop graph (/graph).
async function person(id) {
  const [card, graph] = await Promise.all([
    api("GET", `/facts?entity_id=${id}&limit=20`),
    api("GET", `/graph?entity_id=${id}`),
  ]);
  const isGroup = card.kind === "group";
  const top = new Set(card.briefing);
  const timeline = h("div");
  const reload = () => go("person", id, false);
  const addFacts = (facts) => timeline.append(...facts.map((f) => factRow(f, card.name, top, reload)));
  addFacts(card.facts);
  let before = card.next_before;
  const more = h("button", { class: "chip", hidden: !before, onclick: guard(async () => {
    const r = await api("GET", `/facts?entity_id=${id}&limit=20&before=${before}`);
    addFacts(r.facts); before = r.next_before; more.hidden = !before;
  }) }, "older…");
  const nodes = []; let members = null;
  if (isGroup) members = await api("GET", `/entities?circle=${id}&limit=100`);
  const rhythm = card.rhythm
    ? `you aim for ${card.rhythm.phrase}${card.rhythm.circle ? " with " + card.rhythm.circle : ""}`
    : "no keep-in-touch rhythm";
  const alias = h("input", { type: "text", placeholder: "Add a nickname or spelling…" });
  // The server says who you talk to (`touchable`: people) and what a rhythm can
  // be set on (`rhythmic`: people and circles). A company's, a place's or a
  // thing's page is its facts and connections.
  const editor = h("div", { class: "card", hidden: true });
  nodes.push(h("h2", null, card.name, " ", kindBadge(card.kind_word), " ",
    card.kind === "self" ? null : h("button", { class: "chip", onclick: () => {
      editor.hidden = !editor.hidden;
      if (!editor.hidden) editor.replaceChildren(...renameForm(card));
    } }, "✏️ rename")), editor);
  if (card.archived) nodes.push(h("div", { class: "small muted" },
    "archived — out of your lists, no reminders"));
  if (card.kind !== "self") nodes.push(...shelfChips(card));
  nodes.push(...photoStrip(card, reload));
  if (card.also.length) nodes.push(h("div", { class: "small muted" }, "also: " + card.also.join(", ")));
  if (card.rhythmic) nodes.push(h("div", { class: "small muted" },
    card.touchable ? `${touchLine(card.last_touch)} · ${rhythm}` : rhythm));
  if (card.touchable) nodes.push(h("div", { class: "chips" }, touchChips(id)));
  if (card.rhythmic) nodes.push(
    h("h3", null, "Rhythm"), h("div", { class: "chips" }, rhythmChips(id, reload)));
  const brief = card.facts.filter((f) => top.has(f.fact_id));
  if (brief.length) nodes.push(h("h3", null, "Top of mind"),
    h("div", { class: "card" }, brief.map((f) => h("div", { class: "hl" }, f.text + when(f)))));
  if (members) nodes.push(h("h3", null, `Members (${members.total})`), personRows(members.entities));
  if (card.contacts.length) nodes.push(h("h3", null, "Contact"),
    card.contacts.map((c) => h("div", { class: "small" }, `${c.channel}: ${c.value}`)));
  if (card.gifts.length) nodes.push(h("h3", null, "Gifts"),
    card.gifts.map((g) => h("div", { class: "small" },
      `${g.direction === "given" ? "🎁 gave" : "🎁 got"} ${g.item}` +
      (g.occasion ? ` (${g.occasion})` : "") + (g.event_date ? ` @${g.event_date}` : ""))));
  if (graph.edges.length) nodes.push(h("h3", null, "Connections"),
    graph.edges.map((e) => {
      const other = e.a === id ? [e.b, e.b_name] : [e.a, e.a_name];
      return h("div", { class: "row tap", onclick: () => go("person", other[0]) },
        h("div", { class: "grow small" }, `${e.a_name} — ${e.relation.replace(/_/g, " ")} — ${e.b_name}`));
    }));
  nodes.push(h("h3", null, "Timeline"), timeline, more,
    h("h3", null, "Also known as"),
    h("div", { class: "bar" }, alias, h("button", { class: "chip", onclick: guard(async () => {
      if (!alias.value.trim()) return;
      await api("POST", "/alias", { name: "#" + id, alias: alias.value.trim() });
      toast("✎ saved"); alias.value = "";
    }) }, "add")));
  show(nodes);
}
// ---- You: the note-taker's own card (/facts?person=me) — the computed
// profile, and the grounded summary when the server has one switched on.
const CATEGORY = { wrk: "Work", int: "Interests", fam: "Family", hea: "Health", pre: "Preferences", evt: "Events" };
async function you() {
  const card = await api("GET", "/facts?person=me&limit=20");
  const p = card.profile, nodes = [h("h2", null, "You"),
    ...photoStrip(card, () => go("you", undefined, false))];
  if (card.summary) nodes.push(h("div", { class: "card" },
    card.summary.sentences.map((s) => h("div", { class: "hl" }, s.text))));
  const byCat = {};
  for (const f of p.about) (byCat[f.category] = byCat[f.category] || []).push(f.text);
  nodes.push(h("h3", null, "About you"));
  if (!p.about.length) nodes.push(h("p", { class: "muted" }, "Nothing yet — tell me about yourself in a note (\"I work at…\", \"I love hiking\")."));
  for (const [cat, texts] of Object.entries(byCat))
    nodes.push(h("div", { class: "small" }, `${CATEGORY[cat] || cat}: ${texts.join("; ")}`));
  if (p.relationships.length) nodes.push(h("h3", null, "Your people"),
    p.relationships.map((e) => h("div", { class: "row tap", onclick: () => go("person", e.entity_id) },
      h("div", { class: "grow small" }, e.direction === "out"
        ? `${e.relation.replace(/_/g, " ")} ${e.name}` : `your ${e.relation.replace(/_/g, " ")} ${e.name}`))));
  const pat = p.pattern;
  nodes.push(h("h3", null, `Last ${pat.days} days`), h("div", { class: "small muted" }, pat.people
    ? `${pat.people} people · ` + Object.entries(pat.channels).map(([c, n]) => `${n} ${c}`).join(", ")
    : "No conversations logged."));
  nodes.push(pat.top.map((t) => h("div", { class: "row tap", onclick: () => go("person", t.entity_id) },
    h("div", { class: "grow small" }, `${t.name} — ${t.days} day(s)`))));
  if (p.slipping.length) nodes.push(h("h3", null, "Slipping"),
    p.slipping.map((s) => h("div", { class: "row tap", onclick: () => go("person", s.entity_id) },
      h("div", { class: "grow small" }, `☕ ${s.name} — ${s.days} days (you aim for ${s.phrase})`))));
  show(nodes);
}
function factRow(f, name, top, reload) {
  const acts = h("div", { class: "acts" });
  if (f.is_loop) acts.append(h("button", { onclick: guard(async () => {
    await api("POST", `/loops/${f.fact_id}/resolve`); toast("✅ done"); reload();
  }) }, "done"));
  acts.append(
    h("button", { onclick: guard(async () => {
      if (!confirm(`Forget “${f.text}”? It stays in history, but I'll stop using it.`)) return;
      await api("POST", `/forget/${f.fact_id}`); toast("🗑 forgotten"); reload();
    }) }, "forget"),
    h("button", { onclick: guard(async () => {
      if (!confirm(`Was this about a different ${name}? Everything that note said moves to a new namesake.`)) return;
      await api("POST", `/split/${f.fact_id}`); toast("✂️ moved to a new namesake"); reload();
    }) }, "different person?"));
  return h("div", { class: "fact" + (top.has(f.fact_id) ? " hl" : "") },
    h("div", null, (f.is_loop ? "⏳ " : "") + f.text + when(f),
      f.entity !== name ? h("span", { class: "muted small" }, ` · ${f.entity}`) : null),
    acts);
}

// ---- Review: notes waiting on "which X did you mean?".
async function review() {
  const r = await api("GET", "/references");
  badge(r.references.length);
  if (!r.references.length) return show(h("p", { class: "muted" }, "Nothing waiting on you. 🎉"));
  show(r.references.map((ref) => {
    const choose = (candidateId) => guard(async () => {
      const out = await api("POST", `/references/${ref.id}/select`, { candidate_id: candidateId });
      toast(out.pending_references && out.pending_references.length
        ? "one more question about that note" : "✓ saved");
      go("review", undefined, false);
    });
    return h("div", { class: "card" },
      h("div", { class: "small muted" }, "“" + ref.transcript + "”"),
      h("div", { class: "lead" }, `Which ${ref.reference} did you mean?`),
      h("div", { class: "chips" },
        ref.candidates.map((c) => h("button", { onclick: choose(c.id) },
          c.name + (c.kind_word ? ` (${c.kind_word})` : "") + (c.hint ? ` — ${c.hint}` : ""))),
        ref.allow_new ? h("button", { onclick: choose(null) }, "someone else") : null));
  }));
}
function badge(n) { document.getElementById("review-count").textContent = n ? `(${n})` : ""; }

// ---- Note: anything you'd tell the bot — the server classifies it.
async function note() {
  const text = h("textarea", { placeholder: "Met Arjun — his daughter got into med school…" });
  const out = h("div");
  const save = h("button", { class: "big", onclick: guard(async () => {
    if (!text.value.trim()) return;
    const r = await api("POST", "/message", { text: text.value.trim() }, newKey());
    out.replaceChildren(...result(r));
    if (r.intent !== "question") text.value = "";
  }) }, "Save");
  show(text, save, out);
  text.focus();
}
function result(r) {
  if (r.intent === "question") return [h("div", { class: "card" }, r.answer)];
  if (r.pending_references && r.pending_references.length) {
    badge(1);
    return [h("p", null, "Hold on — I need one thing. "),
      h("button", { class: "chip", onclick: () => go("review") }, "answer in Review")];
  }
  if (r.intent === "note") {
    const who = (p) => p.name + (p.hint ? ` — ${p.hint}` : "");
    const lines = [...(r.facts || []).map((f) => "• " + f.text),
                   ...(r.named || []).map((p) => "✎ " + who(p)),
                   ...(r.edges || []).map((e) => `↔ ${e.a_name} ${e.relation.replace(/_/g, " ")} ${e.b_name}`),
                   ...(r.known || []).map((p) => "👍 I already have " + who(p))];
    const out = [h("div", { class: "card" }, lines.length ? lines.map((l) => h("div", null, l))
      : "nothing worth saving from that")];
    // A completion may have finished an open loop: offered, closed only by the tap.
    for (const o of r.loop_offers || [])
      out.push(h("div", { class: "card" },
        h("div", null, `🔁 [${o.canonical_name}] ${o.text}`),
        h("button", { class: "primary", onclick: guard(async (ev) => {
          await api("POST", `/loops/${o.fact_id}/resolve`);
          ev.target.closest(".card").remove(); toast("✅ done");
        }) }, "✅ done")));
    return out;
  }
  if (r.intent === "correction") return correction(r);
  if (r.intent === "photo") return [photosOf(r.person)];
  return [h("p", null, r.reply || "👋")];
}

// What a correction took back, and what replaced it.
function correction(c) {
  const removed = (c.retired_names || []).map((n) => n.name);
  const lines = [
    ...(c.retracted_facts || []).map((f) => "🚫 " + f.text),
    ...(removed.length ? ["🚫 Removed: " + removed.join(", ")] : []),
    ...(c.facts || []).map((f) => "✓ " + f.text)];
  return [h("p", null, c.hint || (lines.length ? "✓ corrected" : "I couldn't tell what to fix.")),
    ...(lines.length ? [h("div", { class: "card" }, lines.map((l) => h("div", null, l)))] : [])];
}

const VIEWS = { today, week, routines, people: peopleView, person, review, note, you };

function start() {
  if (tg) { tg.ready(); tg.expand(); tg.BackButton.onClick(back); }
  if (!AUTH) return show(h("p", { class: "muted" }, "Open this from the relationOs bot's menu button."));
  for (const b of document.querySelectorAll("#tabs button"))
    b.addEventListener("click", () => { stack.length = 0; go(b.dataset.view); });
  api("GET", "/references").then((r) => badge(r.references.length)).catch(() => {});
  go("today");
}
start();
