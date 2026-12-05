"use strict";

/* ---------- cutting the voice ----------

   A narration line could be taken out whole and nothing else: not a word
   said twice, not a breath, not the dead air before the first line. Here the
   voice is cut the way any clip is in an editor:

   * put the playhead where the cut goes and press Ctrl+B (or "Cut voice")
     while the voice is what is selected; the cut is a mark on the Voice track;
   * the cuts divide the voice into parts; click a part to choose it;
   * Delete takes the chosen part out: its sound and the captions and words
     in it. It leaves an empty space as long, as on any audio track: nothing
     after it moves. Ctrl+Z brings it back.

   A cut alone changes nothing in the video: it is where a part begins or
   ends, kept on this page until the narration is changed some other way.
   Only deleting a part writes anything (narration_cut.py).

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

const voiceCut = {
  // Which narration the cuts are on: they are dropped when it is another.
  key: "",
  // The cuts, in the narration's seconds, in order.
  times: [],
  // The chosen part: { start, end }, or null.
  part: null,
  // The narration was just written by a delete here: the cuts stay.
  adopt: false,
};

/* A cut this close to another, or to an end of the voice, makes a part too
   short to hear or to click. */
const CUT_APART = 0.05;

function voiceCutKey() {
  return `${state.taskId}|${ui.narration.getAttribute("src") || ""}|${narrationLength()}`;
}

/** The cuts on the narration that is open. A narration recorded again,
    paused or put back by undo is another one: its cuts are forgotten. */
function voiceCuts() {
  const key = voiceCutKey();
  if (voiceCut.key !== key) {
    if (!voiceCut.adopt) {
      voiceCut.times = [];
      voiceCut.part = null;
    }
    voiceCut.adopt = false;
    voiceCut.key = key;
  }
  return voiceCut.times;
}

function forgetVoiceCuts() {
  voiceCut.times = [];
  voiceCut.part = null;
  voiceCut.adopt = false;
  voiceCut.key = "";
}

/** The chosen part, or null. */
function pickedVoicePart() {
  voiceCuts();
  return voiceCut.part;
}

/** True when the voice is what Ctrl+B is about: a narration line or a part
    of the voice is selected. Otherwise it splits the scene. */
function voiceIsSelected() {
  return !!pickedVoicePart() || !!selectedLine();
}

/** The part of the voice the narration's `time` is in: from the cut before
    it to the cut after it. Null when the voice has no cut. */
function voicePartAt(time) {
  const cuts = voiceCuts();
  if (!cuts.length) return null;
  let start = 0;
  let end = narrationLength();
  for (const cut of cuts) {
    if (cut <= time + 1e-6) start = cut;
    else { end = cut; break; }
  }
  return end - start >= CUT_APART ? { start, end } : null;
}

/* ---------- on the track ---------- */

/** Draw the cuts and the chosen part on the Voice track. */
function drawVoiceCuts() {
  for (const old of ui.audioTrack.querySelectorAll(".voice-cut, .voice-part")) old.remove();
  const cuts = voiceCuts();
  if (!narrationLength()) return;
  const part = voiceCut.part;
  if (part) {
    const chosen = document.createElement("div");
    chosen.className = "voice-part";
    chosen.style.left = tx(part.start) + "px";
    chosen.style.width = Math.max(3, tw(part.start, part.end)) + "px";
    ui.audioTrack.appendChild(chosen);
  }
  for (const time of cuts) {
    const mark = document.createElement("div");
    mark.className = "voice-cut";
    mark.style.left = tx(time, true) + "px";
    ui.audioTrack.appendChild(mark);
  }
}

/** Choose the part at `time` (a press on the Voice track). Returns false
    when the voice has no cut, so there is no part to choose. */
function pickVoicePart(time) {
  const part = voicePartAt(time);
  voiceCut.part = part;
  drawVoiceCuts();
  return !!part;
}

function clearVoicePart() {
  if (!voiceCut.part) return;
  voiceCut.part = null;
  drawVoiceCuts();
  drawInspector();
}

/* ---------- cutting ---------- */

/** Cut the voice where the playhead is. */
function cutVoiceAtPlayhead() {
  if (!canEdit()) return;
  const length = narrationLength();
  if (!length) {
    say("This video has no narration to cut.", "warn");
    return;
  }
  const at = Math.round(state.playhead * 1000) / 1000;
  if (at < CUT_APART || at > length - CUT_APART) {
    say("Move the playhead inside the voice to cut it there.", "warn");
    return;
  }
  const cuts = voiceCuts();
  if (cuts.some((cut) => Math.abs(cut - at) < CUT_APART)) {
    say("The voice is already cut here.", "warn");
    return;
  }
  cuts.push(at);
  cuts.sort((a, b) => a - b);
  // The part that was chosen has just been divided: neither half is chosen.
  voiceCut.part = null;
  drawVoiceCuts();
  drawInspector();
  say(cuts.length > 1
    ? "The voice is cut here. Click a part on the Voice track and press Delete to take it out."
    : "The voice is cut here. Cut again where the part ends, then click the part "
      + "and press Delete to take it out.");
}

/** Take the cuts at the two ends of the chosen part away, so it is one
    with its neighbours again. */
function joinVoicePart() {
  const part = pickedVoicePart();
  if (!part) return;
  voiceCut.times = voiceCut.times.filter(
    (cut) => Math.abs(cut - part.start) > 1e-6 && Math.abs(cut - part.end) > 1e-6);
  voiceCut.part = null;
  drawVoiceCuts();
  drawInspector();
}

function removeVoiceCuts() {
  const key = voiceCut.key;
  forgetVoiceCuts();
  voiceCut.key = key;
  drawVoiceCuts();
  drawInspector();
}

/** Play the chosen part alone, to hear what Delete would take out. */
function playVoicePart() {
  const part = pickedVoicePart();
  if (!part) return;
  if (state.playing) stop();
  state.playhead = part.start;
  state.loadedClip = -1;
  syncPreview(true);
  movePlayhead();
  play();
  const watch = setInterval(() => {
    if (!state.playing) { clearInterval(watch); return; }
    if (state.playhead >= part.end) { clearInterval(watch); stop(); }
  }, 30);
}

/** Why a part cannot be taken out right now; "" when it can. */
function voiceCutRefusal() {
  if (state.data && state.data.audio_stale) {
    return "The script was changed since the narration was recorded, so the "
      + "lines no longer match it. Re-record the whole narration first.";
  }
  if (state.taskBusy) return "This video is busy. Wait for it to finish.";
  if ((state.video || {}).running) {
    return "Video scenes are being made. The part can be deleted when they are done.";
  }
  return "";
}

/** Take the chosen part out of the narration. Returns false when no part is
    chosen, so the Delete key goes to what else is selected. */
function deleteVoicePart() {
  const part = pickedVoicePart();
  if (!part) return false;
  const refusal = voiceCutRefusal();
  if (refusal || !canEdit()) {
    say(refusal || "This video cannot be edited right now.", "warn");
    return true;
  }
  let made = null;
  run("Cutting the voice", async () => {
    if (state.playing) stop();
    made = await call(
      "POST", `/tasks/${encodeURIComponent(state.taskId)}/narration/cut`,
      { start: Number(part.start.toFixed(3)), end: Number(part.end.toFixed(3)) });
    // Nothing moved: the cuts stay where they are, around the empty space.
    voiceCut.part = null;
    voiceCut.adopt = true;
    // The narration file was written again: the player must not keep the old one.
    const address = (state.data && state.data.audio_url) || "";
    if (address) {
      ui.narration.src = address + (address.includes("?") ? "&" : "?") + "take=" + Date.now();
    }
    // Line numbers may have changed; the panel goes back to the scene.
    state.line = -1;
    if (state.pickedLines) state.pickedLines.clear();
    return "";
  }).then(() => {
    if (!made) return;
    const by = Number(made.removed) || 0;
    const lines = Number(made.lines) || 0;
    say(`${by.toFixed(1)}s of the voice was deleted`
      + (lines ? `, with ${lines === 1 ? "1 caption" : `${lines} captions`}` : "")
      + ". It is an empty space now; nothing after it moved. Ctrl+Z brings it back.", "ok");
  });
  return true;
}

/* ---------- the panel ---------- */

/** The chosen part in the right-hand panel: above the narration line's
    panel when a line is open (`withLine`), alone otherwise. Returns false
    when no part is chosen. */
function drawVoicePartGroup(withLine) {
  const part = pickedVoicePart();
  if (!part) return false;
  if (!withLine) ui.inspTitle.textContent = "Part of the voice";
  const box = inspectorGroup("This part of the voice");
  const when = document.createElement("p");
  when.className = "hint";
  when.textContent = `${part.start.toFixed(2)}s – ${part.end.toFixed(2)}s · `
    + `${(part.end - part.start).toFixed(2)}s long, between two cuts.`;
  const note = document.createElement("p");
  note.className = "hint";
  note.textContent = "Delete takes its sound out of the narration, with the "
    + "captions and the words in it, and leaves an empty space as long: "
    + "nothing after it moves, and the pictures stay as they are. Nothing is "
    + "recorded again, and Ctrl+Z brings it back.";
  const refusal = voiceCutRefusal();
  const row = document.createElement("div");
  row.className = "row";
  const remove = button("Delete this part", "small", deleteVoicePart);
  remove.title = "Delete";
  remove.disabled = !!refusal || !!state.busy;
  row.append(button("Play it", "small", playVoicePart), remove);
  const cuts = document.createElement("div");
  cuts.className = "row";
  const join = button("Remove its cuts", "small", joinVoicePart);
  join.title = "Takes the cut at each end of this part away. Nothing in the video changes.";
  const none = button("Remove all cuts", "small", removeVoiceCuts);
  none.title = "Takes every cut off the Voice track. Nothing in the video changes.";
  cuts.append(join, none);
  box.append(when, note, row, cuts);
  if (refusal) {
    const why = document.createElement("p");
    why.className = "hint warn";
    why.textContent = refusal;
    box.appendChild(why);
  }
  ui.inspBody.prepend(box);
  return true;
}

/** Called once by editor.js when its `ui` is ready. */
function initVoiceCuts() {
  const cutButton = document.getElementById("cut-voice");
  if (cutButton) cutButton.addEventListener("click", cutVoiceAtPlayhead);
  // A press on the Voice track outside a line (the silence between two, the
  // end past the last caption) chooses the part there too. The lines' own
  // press does it for itself, and does not reach here.
  ui.audioTrack.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const rect = ui.audioTrack.getBoundingClientRect();
    if (!voiceCuts().length && !voiceCut.part) return;
    savePromptEdit();
    pickVoicePart(timeAtX(event.clientX - rect.left));
    state.line = -1;
    state.card = null;
    state.dirItem = null;
    state.adding = false;
    markLine();
    drawInspector();
  });
  // Choosing something on another track lets go of the part: Delete is then
  // about that. The ruler only moves the playhead, so it does not.
  document.addEventListener("pointerdown", (event) => {
    if (!voiceCut.part) return;
    const node = event.target;
    if (ui.scroll.contains(node) && !ui.audioTrack.contains(node)
        && !ui.ruler.contains(node)) {
      clearVoicePart();
    }
  }, true);
}
