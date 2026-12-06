"use strict";

/* ---------- the direction, by hand ----------

   The Direction track used to be something to look at: the title, the stats,
   the impacts and the stretches of ambience or of no music all came from the
   scene plan, and changing one meant writing a file and running a script.
   Here each of them is a clip on that track, as in any editor: drag it to
   move it, drag an end to stretch it, click it to reword it, Delete to take
   it out, and "+ Direction" to add one at the playhead.

   Nothing is kept as a number of seconds. The server ties each piece to the
   words the narration says where it was dropped (see direction_items.py) and
   answers every change with the whole direction, placed again, which is what
   gets drawn. So a piece dropped between two words may settle a hair away
   from the pointer; it is then where the render will put it.

   This file is loaded before editor.js and only declares functions: `ui`,
   `state`, `call`, `say` and the rest are editor.js's, used when called.
   Title cards keep their own panel there (openCard); the menu here opens it. */

const DIRECTION_HINT = "Nothing directed yet. \"+ Direction\" adds a title, "
  + "a stat, an impact, ambience or a stretch without music at the playhead.";
/* Most letters each takes. The server checks the same numbers. */
const DIRECTION_CHARS = { text: 40, tagline: 60, figure: 16, caption: 48 };
/* The shortest a piece that lasts can be dragged to, in seconds. */
const DIRECTION_SHORTEST = 1;
/* A pointer that moved less than this many pixels clicked; it did not drag. */
const DIRECTION_SLOP = 3;
// A sound effect is not cut shorter than this (finishing.EFFECT_SHORTEST).
const EFFECT_SHORTEST = 0.2;

const DIRECTION_KINDS = {
  title: { name: "Title", row: "row-a", css: "title", lasts: true },
  stat: { name: "Stat", row: "row-a", css: "stat", lasts: true },
  impact: { name: "Impact", lasts: false },
  music_off: { name: "Music off", row: "row-b", css: "music-off", lasts: true },
  ambience: { name: "Ambience", row: "row-b", css: "bed", lasts: true },
  // A sound from the catalogue (editor-audio.js). It is put by its point: a
  // riser ends there, a boom starts there. The clip shows its whole length.
  effect: { name: "Sound effect", row: "row-c", css: "sfx", lasts: false },
  // An effect on a moment of the picture (editor-fx.js): a flash, a shake.
  fx: { name: "Effect", row: "row-d", css: "fx", lasts: true },
};

/* What "+ Direction" offers. A title card is the one piece that is not an
   item of direction.json: it has its own file, and its own panel. */
const DIRECTION_MENU = [
  { label: "Title", hint: "the video's name, once", kind: "title" },
  { label: "Title card", hint: "a date or a place, top left", card: true },
  { label: "Stat", hint: "a figure and what it counts", kind: "stat" },
  { label: "Impact", hint: "one low hit", kind: "impact" },
  { label: "Sound effect…", hint: "whoosh, riser, heartbeat…", kind: "effect" },
  { label: "Effect…", hint: "flash, shake, glitch, black and white…", kind: "fx" },
  { label: "Music off", hint: "the music drops out", kind: "music_off" },
  { label: "Ambience: wind", hint: "wind under the picture", kind: "ambience", sound: "wind" },
  { label: "Ambience: room", hint: "room tone under the picture", kind: "ambience", sound: "room" },
];

function directionItemsPath(id) {
  return `/tasks/${encodeURIComponent(state.taskId)}/direction/items`
    + (id ? `/${encodeURIComponent(id)}` : "");
}

/** Why direction cannot be added to this video right now; "" when it can. */
function directionBlocked() {
  if (!canEdit()) return "Wait for the video to finish what it is doing.";
  const found = state.direction;
  if (!found) return "The direction is still loading.";
  if (found.state === "listening") {
    return "The narration is being timed. Direction can be added when that is done.";
  }
  if (found.cannot_direct) return found.cannot_direct;
  if (found.can_direct === false) return found.note || "This video cannot be directed.";
  return "";
}

function directionItemLabel(item) {
  if (item.kind === "title") return item.text || "title";
  if (item.kind === "stat") return item.figure || "stat";
  if (item.kind === "music_off") return "music off";
  if (item.kind === "ambience") return item.sound || "ambience";
  if (item.kind === "effect") return item.label || "sound";
  if (item.kind === "fx") return item.label || "effect";
  return "impact";
}

function directionItemTip(item) {
  const kind = DIRECTION_KINDS[item.kind];
  const said = item.kind === "title"
    ? `: ${item.text}${item.tagline ? " — " + item.tagline : ""}`
    : item.kind === "stat"
      ? `: ${item.figure}${item.caption ? " — " + item.caption : ""}`
      : item.kind === "ambience" ? `: ${item.sound}`
        : item.kind === "effect" || item.kind === "fx" ? `: ${item.label || ""}` : "";
  const when = kind.lasts ? `${fmt(item.start)}–${fmt(item.end)}` : fmt(item.start);
  return `${kind.name}${said} · ${when}\n`
    + (kind.lasts ? "Drag to move it, drag an end to stretch it" : "Drag to move it")
    + ", click to change it.";
}

/** Draw the pieces made by hand (or the ones the scene plan places, which
    become the file on the first change) on the Direction track. Returns
    false when the server did not send them, so the caller draws the old,
    look-only marks instead. */
function drawDirectionItems(lane, ready, px) {
  if (!Array.isArray(ready.items)) return false;
  const chosen = state.dirItem ? state.dirItem.id : "";
  for (const item of ready.items) {
    const kind = DIRECTION_KINDS[item.kind];
    if (!kind || item.start === null || item.start === undefined) continue;
    const mark = document.createElement("div");
    mark.dataset.item = item.id;
    mark.title = directionItemTip(item);
    mark.style.left = tx(item.start) + "px";
    if (kind.lasts) {
      mark.className = `dir-mark dir-item ${kind.css} ${kind.row}`;
      mark.style.width = Math.max(6, tw(item.start, item.end)) + "px";
      mark.textContent = directionItemLabel(item);
      for (const side of ["left", "right"]) {
        const grip = document.createElement("span");
        grip.className = `dir-grip ${side}`;
        grip.addEventListener("pointerdown",
          (event) => startDirectionDrag(event, item, side === "left" ? "start" : "end"));
        mark.appendChild(grip);
      }
    } else if (item.kind === "effect") {
      // As long as the sound is, starting before its point by as much as
      // the sound leads up to it. A tick marks the point.
      const lead = Number(item.lands) || 0;
      mark.className = `dir-mark dir-item ${kind.css} ${kind.row}`
        + (item.missing ? " missing" : "");
      mark.dataset.lead = String(lead);
      mark.style.left = tx(item.start - lead) + "px";
      mark.style.width = Math.max(10, effectHeard(item) * px) + "px";
      mark.textContent = directionItemLabel(item);
      const point = document.createElement("span");
      point.className = "sfx-point";
      point.style.left = lead * px + "px";
      mark.appendChild(point);
      // Its end can be dragged in to cut it shorter, and out again as far
      // as the sound goes.
      if (!item.missing) {
        const grip = document.createElement("span");
        grip.className = "dir-grip right";
        grip.title = "Drag to cut the sound shorter";
        grip.addEventListener("pointerdown", (event) => startEffectCut(event, item));
        mark.appendChild(grip);
      }
    } else {
      mark.className = "dir-hit dir-item";
    }
    mark.classList.toggle("selected", item.id === chosen);
    mark.addEventListener("pointerdown", (event) => startDirectionDrag(event, item, "move"));
    lane.appendChild(mark);
  }
  layoutDirectionRows();
  return true;
}

/** The track is only as tall as the rows in use. The first two (the title,
    cards and stats; the music and ambience) are always there. Sound effects
    and picture effects each get a row of their own when there is one, so a
    video with neither keeps the timeline short. */
function layoutDirectionRows() {
  const lane = ui.directionLane;
  let top = 34;
  for (const row of ["row-c", "row-d"]) {
    const marks = lane.querySelectorAll(`.dir-mark.${row}`);
    if (!marks.length) continue;
    for (const mark of marks) mark.style.top = top + "px";
    top += 16;
  }
  const height = (top > 34 ? top + 2 : 34) + "px";
  lane.style.height = height;
  ui.directionCell.style.height = height;
}

/** Move a piece (`mode` "move"), or one of its ends ("start", "end"), with
    the pointer. The mark follows the pointer; the server is asked once, on
    release. A press that does not move selects the piece. */
function startDirectionDrag(event, item, mode) {
  if (event.button !== 0) return;
  event.stopPropagation();
  event.preventDefault();
  const mark = event.currentTarget.closest(".dir-item");
  const kind = DIRECTION_KINDS[item.kind];
  const px = state.pxPerSecond;
  const total = projectTotal();
  const startX = event.clientX;
  const length = kind.lasts ? item.end - item.start : 0;
  let start = item.start;
  let end = kind.lasts ? item.end : item.start;
  let dragged = false;
  let refused = "";

  const onMove = (move) => {
    const by = move.clientX - startX;
    if (!dragged && Math.abs(by) < DIRECTION_SLOP) return;
    if (!dragged) refused = directionBlocked();
    if (refused) return;
    dragged = true;
    const seconds = by / px;
    // Each edge that moves catches on what is on the timeline (editor-snap.js).
    const others = { item: item.id };
    if (mode === "move") {
      start = snapSpan(item.start + seconds, length, move, others);
      start = Math.max(0, Math.min(total - length, start));
      end = start + length;
    } else if (mode === "start") {
      start = snapTime(item.start + seconds, move, others);
      start = Math.max(0, Math.min(item.end - DIRECTION_SHORTEST, start));
    } else {
      end = snapTime(item.end + seconds, move, others);
      end = Math.max(item.start + DIRECTION_SHORTEST, Math.min(total, end));
    }
    mark.classList.add("dragging");
    mark.style.left = tx(start - (Number(mark.dataset.lead) || 0)) + "px";
    if (kind.lasts) mark.style.width = Math.max(6, tw(start, end)) + "px";
  };

  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    hideSnapGuide();
    if (!dragged) {
      if (refused) say(refused, "warn");
      openDirectionItem(item);
      scrubTo(item.start);
      return;
    }
    const body = {};
    if (mode !== "end") body.time = Number(start.toFixed(3));
    // A moved piece keeps its length on the server; an end is sent only when
    // an end was dragged.
    if (mode !== "move") body.end = Number(end.toFixed(3));
    changeDirectionItem(item.id, body, "");
  };

  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

/** How many seconds of a sound effect are heard: all of it, or as much as
    it was cut to. */
function effectHeard(item) {
  const whole = Number(item.seconds) || 1;
  const heard = Number(item.heard) || whole;
  return Math.min(whole, heard);
}

/** Cut a sound effect shorter (or let it out again) by its right end. The
    sound keeps starting where it did; what is past the end is not heard, and
    the end fades for a moment so it does not click. */
function startEffectCut(event, item) {
  if (event.button !== 0) return;
  event.stopPropagation();
  event.preventDefault();
  const mark = event.currentTarget.closest(".dir-item");
  const px = state.pxPerSecond;
  const whole = Number(item.seconds) || 1;
  const from = item.start - (Number(item.lands) || 0);
  const startX = event.clientX;
  const was = effectHeard(item);
  let heard = was;
  let dragged = false;
  let refused = "";

  const onMove = (move) => {
    const by = move.clientX - startX;
    if (!dragged && Math.abs(by) < DIRECTION_SLOP) return;
    if (!dragged) refused = directionBlocked();
    if (refused) return;
    dragged = true;
    const end = snapTime(from + was + by / px, move, { item: item.id });
    heard = Math.max(EFFECT_SHORTEST, Math.min(whole, end - from));
    mark.classList.add("dragging");
    mark.style.width = Math.max(10, heard * px) + "px";
    mark.title = `${heard.toFixed(1)}s of ${whole.toFixed(1)}s`;
  };

  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    hideSnapGuide();
    if (!dragged) {
      if (refused) say(refused, "warn");
      openDirectionItem(item);
      return;
    }
    // Its whole length again is no cut at all.
    changeDirectionItem(item.id,
      { length: heard >= whole - 0.01 ? 0 : Number(heard.toFixed(3)) }, "");
  };

  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

/** The length of a sound effect in its panel: how much of it is heard. */
function drawEffectLengthField(group, item) {
  const whole = Number(item.seconds) || 0;
  if (!item.sound || !whole) return;
  const wrap = document.createElement("div");
  wrap.className = "field";
  const caption = document.createElement("label");
  caption.textContent = "Length (seconds)";
  const input = document.createElement("input");
  input.type = "number";
  input.min = String(EFFECT_SHORTEST);
  input.max = whole.toFixed(1);
  input.step = "0.1";
  input.value = effectHeard(item).toFixed(1);
  input.addEventListener("input", () => {
    const asked = Number(input.value);
    item.length = asked > 0 && asked < whole - 0.01 ? Math.max(EFFECT_SHORTEST, asked) : 0;
  });
  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = `The whole sound is ${whole.toFixed(1)}s. A shorter length cuts `
    + "its end off, on a short fade. On the Direction track, drag its right "
    + "edge to do the same.";
  wrap.append(caption, input);
  group.append(wrap, hint);
}

/** The piece with this id as the direction now has it, or null. */
function directionItem(id) {
  const found = state.direction;
  return ((found && found.items) || []).find((one) => one.id === id) || null;
}

/** Open the panel on a piece of the direction. */
function openDirectionItem(item) {
  savePromptEdit();
  state.dirItem = { ...item, fresh: false };
  state.card = null;
  state.line = -1;
  state.adding = false;
  markLine();
  drawInspector();
  drawDirectionTrack();
}

function closeDirectionItem() {
  state.dirItem = null;
  drawInspector();
  drawDirectionTrack();
}

/** Take what the server answered and keep the panel on the same piece. */
function shownDirection(found, id) {
  showDirection(found);
  const placed = id ? directionItem(id) : null;
  if (placed) {
    state.dirItem = { ...placed, fresh: false };
  } else if (state.dirItem && (!id || state.dirItem.id === id)) {
    state.dirItem = null;
  }
  drawInspector();
  drawDirectionTrack();
}

async function changeDirectionItem(id, body, said) {
  try {
    shownDirection(await call("PUT", directionItemsPath(id), body), id);
    if (said) say(said);
  } catch (error) {
    // The mark was left where the pointer dropped it: put it back.
    drawDirectionTrack();
    say(String(error.message || error), "error");
  }
}

async function addDirectionItem(body) {
  const before = new Set(((state.direction && state.direction.items) || [])
    .map((one) => one.id));
  try {
    const found = await call("POST", directionItemsPath(), body);
    const made = ((found && found.items) || []).find((one) => !before.has(one.id));
    shownDirection(found, made ? made.id : "");
    say(found && found.state === "listening"
      ? "Added. The narration is being timed to place it; it shows in a few minutes."
      : "Added. It is in the finished video when it is rendered.");
  } catch (error) {
    say(String(error.message || error), "error");
  }
}

async function deleteDirectionItem(id) {
  try {
    const found = await call("DELETE", directionItemsPath(id));
    state.dirItem = null;
    shownDirection(found, "");
    say("Deleted. Ctrl+Z brings it back.");
  } catch (error) {
    say(String(error.message || error), "error");
  }
}

/** Delete whichever piece of direction the panel is on. Returns false when
    it is on none, so the key goes to the selected scene instead. */
function deleteSelectedDirection() {
  if (state.dirItem && !state.dirItem.fresh) {
    deleteDirectionItem(state.dirItem.id);
    return true;
  }
  if (state.card && state.card.start !== null) {
    deleteCard(state.card);
    return true;
  }
  return false;
}

/** "+ Direction" chose this: add it at the playhead. The ones with words
    open the panel first, since they cannot be added empty. */
function newDirectionItem(choice) {
  closeDirectionMenu();
  const blocked = directionBlocked();
  if (blocked) { say(blocked, "warn"); return; }
  const at = Math.max(0, state.playhead);
  if (choice.card) { openCard(null, at); return; }
  if (["title", "stat", "effect", "fx"].includes(choice.kind)) {
    const existing = choice.kind === "title"
      && ((state.direction && state.direction.items) || []).find((one) => one.kind === "title");
    if (existing) {
      openDirectionItem(existing);
      say("This video already has a title. Change it here.", "warn");
      return;
    }
    savePromptEdit();
    state.dirItem = {
      id: "", kind: choice.kind, fresh: true, start: at, end: null,
      text: "", tagline: "", on: "picture", score: false, figure: "", caption: "",
      sound: "", level: 0, fx: "", strength: 1,
    };
    state.card = null;
    state.line = -1;
    state.adding = false;
    markLine();
    drawInspector();
    drawDirectionTrack();
    return;
  }
  const body = { kind: choice.kind, time: Number(at.toFixed(3)) };
  if (choice.sound) body.sound = choice.sound;
  addDirectionItem(body);
}

function saveDirectionItem(item) {
  const body = item.kind === "title"
    ? { text: item.text, tagline: item.tagline, on: item.on, score: !!item.score }
    : item.kind === "stat" ? { figure: item.figure, caption: item.caption }
      : item.kind === "ambience" ? { sound: item.sound, level: Number(item.level) || 0 }
        : item.kind === "impact" ? { level: Number(item.level) || 0 }
          : item.kind === "effect" ? {
            sound: item.sound, level: Number(item.level) || 0,
            // Only when it was typed: another sound starts whole again.
            ...(item.length === undefined || item.length === null
              ? {} : { length: Number(item.length) || 0 }),
          }
            : item.kind === "fx" ? { fx: item.fx, strength: Number(item.strength) || 1 }
              : {};
  if (item.fresh) {
    addDirectionItem({ ...body, kind: item.kind, time: Number(item.start.toFixed(3)) });
  } else {
    changeDirectionItem(item.id, body, "Saved.");
  }
}

function drawDirectionItemPanel(item) {
  const kind = DIRECTION_KINDS[item.kind];
  ui.inspTitle.textContent = item.fresh ? `New ${kind.name.toLowerCase()}` : kind.name;
  let save = null;
  const complete = () => (item.kind === "title" ? !!item.text.trim()
    : item.kind === "stat" ? !!item.figure.trim()
      : item.kind === "effect" ? !!item.sound
        : item.kind === "fx" ? !!item.fx : true);

  const says = inspectorGroup(
    item.kind === "ambience" || item.kind === "effect" ? "What is heard"
      : item.kind === "fx" ? "What it does" : "What it says");
  const field = (label, key, hint) => {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = label;
    const input = document.createElement("input");
    input.type = "text";
    input.maxLength = DIRECTION_CHARS[key];
    input.value = item[key] || "";
    input.placeholder = hint;
    input.addEventListener("input", () => {
      item[key] = input.value;
      if (save) save.disabled = !complete();
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && complete()) saveDirectionItem(item);
    });
    wrap.append(caption, input);
    says.appendChild(wrap);
    return input;
  };
  const choice = (label, key, options) => {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = label;
    const select = document.createElement("select");
    for (const [value, text] of options) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = text;
      select.appendChild(option);
    }
    select.value = String(item[key]);
    select.addEventListener("change", () => { item[key] = select.value; });
    wrap.append(caption, select);
    says.appendChild(wrap);
  };

  let first = null;
  if (item.kind === "title") {
    first = field("Title", "text", "The Cadaver Synod");
    field("Tagline (optional)", "tagline", "Rome, 897");
    choice("Shown", "on", [
      ["picture", "Over the picture, darkened"],
      ["black", "Alone on a black frame"],
    ]);
    const scored = document.createElement("label");
    scored.className = "dir-check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = !!item.score;
    box.addEventListener("change", () => { item.score = box.checked; });
    scored.append(box, document.createTextNode(
      " Cold-open score: music made for this video from the first frame up "
      + "to the title (the title must come at least 12 seconds in)"));
    says.appendChild(scored);
    drawDesignField(says);
  } else if (item.kind === "stat") {
    first = field("Figure", "figure", "7 bodies");
    field("What it counts (optional)", "caption", "found in her garden in three days");
    drawDesignField(says);
  } else if (item.kind === "ambience") {
    choice("Sound", "sound", [["wind", "Wind"], ["room", "Room tone"]]);
    drawLevelField(says, item);
  } else if (item.kind === "effect") {
    drawSoundPicker(says, item, () => {
      // Another sound has another length: its cut does not carry over.
      item.length = undefined;
      if (save) save.disabled = !complete();
    });
    drawLevelField(says, item);
    if (!item.fresh) drawEffectLengthField(says, item);
  } else if (item.kind === "fx") {
    drawFxPicker(says, item, () => { if (save) save.disabled = !complete(); });
  } else {
    const what = document.createElement("p");
    what.className = "hint";
    what.textContent = item.kind === "impact"
      ? "One low hit, landing exactly here."
      : "The music fades out a moment before this stretch and comes back after it.";
    says.appendChild(what);
    if (item.kind === "impact") drawLevelField(says, item);
  }
  ui.inspBody.appendChild(says);

  const when = inspectorGroup("When");
  const at = document.createElement("p");
  at.className = "hint";
  at.textContent = (kind.lasts && item.end !== null
    ? `From ${fmt(item.start)} to ${fmt(item.end)}.` : `At ${fmt(item.start)}.`)
    + " It is tied to the words said there and follows them if the narration "
    + "changes. Drag it on the Direction track to move it"
    + (kind.lasts ? ", or drag one of its ends to stretch it." : ".");
  when.appendChild(at);
  const moves = document.createElement("div");
  moves.className = "row";
  moves.append(button("Put it at the playhead", "small", () => {
    const time = Number(Math.max(0, state.playhead).toFixed(3));
    if (item.fresh) { item.start = time; drawInspector(); return; }
    changeDirectionItem(item.id, { time }, "");
  }));
  if (kind.lasts && !item.fresh) {
    moves.append(button("End it at the playhead", "small", () => {
      changeDirectionItem(item.id, { end: Number(state.playhead.toFixed(3)) }, "");
    }));
  }
  when.appendChild(moves);
  ui.inspBody.appendChild(when);

  const row = document.createElement("div");
  row.className = "row";
  if (item.fresh || item.kind !== "music_off") {
    save = button(item.fresh ? `Add the ${kind.name.toLowerCase()}` : "Save", "small",
      () => saveDirectionItem(item));
    save.disabled = !complete();
    row.append(save);
  }
  if (!item.fresh) {
    row.append(button("Delete", "small", () => deleteDirectionItem(item.id)));
  }
  row.append(button("Back to the scene", "small", closeDirectionItem));
  ui.inspBody.appendChild(row);
  if (item.fresh && first) first.focus();
}

/* ---------- the "+ Direction" menu ---------- */

function closeDirectionMenu() {
  ui.directionMenu.hidden = true;
}

function toggleDirectionMenu() {
  const menu = ui.directionMenu;
  if (!menu.hidden) { closeDirectionMenu(); return; }
  const blocked = directionBlocked();
  if (blocked) { say(blocked, "warn"); return; }
  menu.innerHTML = "";
  const head = document.createElement("div");
  head.className = "dir-menu-head";
  head.textContent = `Add at ${fmt(Math.max(0, state.playhead))}`;
  menu.appendChild(head);
  for (const choice of DIRECTION_MENU) {
    const row = document.createElement("button");
    row.className = "dir-menu-row";
    const name = document.createElement("span");
    name.textContent = choice.label;
    const hint = document.createElement("span");
    hint.className = "dir-menu-hint";
    hint.textContent = choice.hint;
    row.append(name, hint);
    row.addEventListener("click", () => newDirectionItem(choice));
    menu.appendChild(row);
  }
  const box = ui.addDirection.getBoundingClientRect();
  menu.style.left = box.left + "px";
  menu.style.bottom = (window.innerHeight - box.top + 4) + "px";
  menu.hidden = false;
}

/** Called once by editor.js when its `ui` is ready. */
function initDirectionEditing() {
  ui.addDirection.addEventListener("click", (event) => {
    event.stopPropagation();
    toggleDirectionMenu();
  });
  document.addEventListener("click", (event) => {
    if (!ui.directionMenu.hidden && !ui.directionMenu.contains(event.target)) {
      closeDirectionMenu();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDirectionMenu();
  });
}

/* ---------- pauses in the narration ----------

   A pause is real silence spliced into the recorded voice after a narration
   line: nothing is recorded again, and the captions, the direction and the
   picture on screen at that moment all move with it. It is set in the panel
   of the line it follows, and shows on the Voice track as a mark in the gap
   after that line. A pause the voice was recorded with is shown too, but it
   is part of the recording and cannot be taken out. */

async function loadPauses() {
  const taskId = state.taskId;
  if (!taskId) return;
  let found = null;
  try {
    found = await call("GET", `/tasks/${encodeURIComponent(taskId)}/pauses`);
  } catch { /* an older server: no pauses to show or set */ }
  if (taskId !== state.taskId) return;
  state.pauses = found;
  drawPauseMarks();
  if (state.line >= 0 && !state.card && !state.dirItem) drawInspector();
}

/** The pause after this narration line as the server has it, or null. */
function pauseAfter(index) {
  const found = state.pauses;
  return ((found && found.pauses) || []).find((one) => one.line === index) || null;
}

/** Mark, on the Voice track, the gap after each line that has a pause. */
function drawPauseMarks() {
  for (const old of ui.audioTrack.querySelectorAll(".pause-mark")) old.remove();
  const segments = (state.data && state.data.narration_segments) || [];
  const px = state.pxPerSecond;
  for (const pause of (state.pauses && state.pauses.pauses) || []) {
    const line = segments[pause.line];
    const next = segments[pause.line + 1];
    const whole = pause.seconds + pause.recorded;
    if (!line || !next || whole <= 0) continue;
    const mark = document.createElement("div");
    mark.className = "pause-mark" + (pause.seconds > 0 ? "" : " recorded");
    // The silence sits at the end of the gap's own length, before the next line.
    const start = Math.max(line.end, next.start - whole);
    mark.style.left = tx(start) + "px";
    mark.style.width = Math.max(4, tw(start, next.start) - 2) + "px";
    mark.textContent = `${whole.toFixed(1)}s`;
    mark.title = `Pause after line ${pause.line + 1}: `
      + (pause.seconds > 0 ? `${pause.seconds.toFixed(1)}s added here` : "")
      + (pause.seconds > 0 && pause.recorded > 0 ? ", " : "")
      + (pause.recorded > 0 ? `${pause.recorded.toFixed(1)}s recorded with the voice` : "")
      + ".\nClick to change it.";
    mark.addEventListener("pointerdown", (event) => {
      event.stopPropagation();
      savePromptEdit();
      state.line = pause.line;
      state.card = null;
      state.dirItem = null;
      state.adding = false;
      drawInspector();
      markLine();
    });
    ui.audioTrack.appendChild(mark);
  }
}

/** Splice `seconds` of silence in after this line (0 takes it out). */
async function setPause(line, seconds) {
  let done = false;
  await run(seconds > 0 ? "Adding the pause" : "Taking the pause out", async () => {
    if (state.playing) stop();
    state.pauses = await call(
      "PUT", `/tasks/${encodeURIComponent(state.taskId)}/pauses/${line.index}`,
      { seconds });
    // The narration file was written again: the player must not keep the old one.
    const address = (state.data && state.data.audio_url) || "";
    if (address) {
      ui.narration.src = address + (address.includes("?") ? "&" : "?") + "take=" + Date.now();
    }
    done = true;
    return "";
  });
  if (done) {
    say(seconds > 0
      ? `Line ${line.index + 1} is now followed by ${seconds.toFixed(1)}s of silence. `
        + "Everything after it comes that much later."
      : `The pause after line ${line.index + 1} was taken out.`);
  }
}

/** The "Pause after it" part of a narration line's panel. */
function drawLinePause(line) {
  const found = state.pauses;
  if (!found) return;
  const last = line.index >= ((state.data && state.data.narration_segments) || []).length - 1;
  const pause = pauseAfter(line.index) || { seconds: 0, recorded: 0 };
  const box = inspectorGroup("Pause after it");
  const note = document.createElement("p");
  note.className = "hint";
  note.textContent = last
    ? "This is the last line: a pause goes between two lines."
    : "Silence is spliced into the recorded voice after this line. Nothing is "
      + "recorded again; the picture on screen holds, and the captions, the "
      + "direction and everything after it come later by as much.";
  box.appendChild(note);
  if (!last) {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = `Seconds of silence (${found.shortest || 0.2} to ${found.longest || 4})`;
    const input = document.createElement("input");
    input.type = "number";
    input.min = "0";
    input.max = String(found.longest || 4);
    input.step = "0.1";
    input.value = pause.seconds > 0 ? String(pause.seconds) : "1";
    wrap.append(caption, input);
    box.appendChild(wrap);
    const why = found.can === false ? found.why : retakeRefusal();
    const row = document.createElement("div");
    row.className = "row";
    const set = button(pause.seconds > 0 ? "Change the pause" : "Add the pause", "small",
      () => {
        const seconds = Number(input.value);
        if (!Number.isFinite(seconds) || seconds <= 0) {
          say("Give the pause a length in seconds.", "warn");
          return;
        }
        setPause(line, seconds);
      });
    set.disabled = !!why || !!state.busy;
    row.append(set);
    if (pause.seconds > 0) {
      const out = button("Take it out", "small", () => setPause(line, 0));
      out.disabled = !!why || !!state.busy;
      row.append(out);
    }
    box.appendChild(row);
    if (pause.recorded > 0) {
      const kept = document.createElement("p");
      kept.className = "hint";
      kept.textContent = `The voice was recorded with ${pause.recorded.toFixed(1)}s `
        + "of pause here. That part is in the recording and stays; what is "
        + "added above comes on top of it.";
      box.appendChild(kept);
    }
    if (why) {
      const refused = document.createElement("p");
      refused.className = "hint warn";
      refused.textContent = why;
      box.appendChild(refused);
    }
  }
  ui.inspBody.appendChild(box);
}
