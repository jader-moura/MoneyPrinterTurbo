"use strict";

/* ---------- narration lines: several at once, and another narrator ----------

   A narration line could be recorded again one at a time, and only with the
   video's own voice. Here lines are chosen the way scenes are (Ctrl+click
   adds or removes one, Shift+click takes everything up to it, Ctrl+A takes
   them all while a line is selected), and one, several or all of them are
   recorded again with the video's voice or with another narrator.

   Another narrator says only the lines it is given: the video's own voice is
   not changed, so the rest of the narration, and any later "Re-record
   narration", stay with it.

   Each line goes in the queue the pictures use, one at a time, and
   everything timed to the voice moves with each new take, as with one line.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/* The narrator being chosen. Kept while the panel is redrawn. */
const narratorPick = {
  task: "", info: null, server: "", voice: "", groups: [], notes: [], loading: "",
  sample: null,
};

/** The numbers of the chosen lines, in order. With none chosen by hand it is
    the line the panel is about. */
function pickedLines() {
  const total = ((state.data && state.data.narration_segments) || []).length;
  const picked = [...(state.pickedLines || [])]
    .filter((index) => index >= 0 && index < total).sort((a, b) => a - b);
  if (picked.length) return picked;
  return Number.isInteger(state.line) && state.line >= 0 && state.line < total
    ? [state.line] : [];
}

/** Show which lines are chosen. Only a class: the bars are not rebuilt. */
function markPickedLines() {
  const picked = state.pickedLines || new Set();
  const several = picked.size > 1;
  for (const bar of ui.audioTrack.querySelectorAll(".voice-bar.line")) {
    bar.classList.toggle("picked", several && picked.has(Number(bar.dataset.line)));
  }
}

/** A press on a narration line. Returns true when it only changed what is
    chosen (Ctrl or Shift held), so the press does not also move the playhead. */
function pickLine(event, index) {
  if (!state.pickedLines) state.pickedLines = new Set();
  const picked = state.pickedLines;
  if (event.ctrlKey || event.metaKey) {
    if (!picked.size && state.line >= 0) picked.add(state.line);
    if (picked.has(index) && picked.size > 1) picked.delete(index);
    else picked.add(index);
    if (!picked.has(state.line)) state.line = [...picked].sort((a, b) => a - b)[0];
    linesChanged();
    return true;
  }
  if (event.shiftKey && state.line >= 0) {
    picked.clear();
    for (let at = Math.min(state.line, index); at <= Math.max(state.line, index); at += 1) {
      picked.add(at);
    }
    linesChanged();
    return true;
  }
  picked.clear();
  return false;
}

/** The panel and the marks follow the lines that are chosen. */
function linesChanged() {
  savePromptEdit();
  state.card = null;
  state.dirItem = null;
  state.adding = false;
  drawInspector();
  markLine();
}

/** Choose every narration line. Returns false when there is none. */
function selectAllLines() {
  const total = ((state.data && state.data.narration_segments) || []).length;
  if (!total) return false;
  state.pickedLines = new Set(Array.from({ length: total }, (_, index) => index));
  if (!(state.line >= 0)) state.line = 0;
  linesChanged();
  return true;
}

function clearPickedLines() {
  if (state.pickedLines) state.pickedLines.clear();
  linesChanged();
}

/* ---------- the narrator ---------- */

/** Read which voice this video has and which services there are, once for
    each video; then the voices of the service that is chosen. */
async function loadNarrator(redraw) {
  if (narratorPick.task !== state.taskId) {
    Object.assign(narratorPick, {
      task: state.taskId, info: null, server: "", voice: "", groups: [], notes: [], loading: "",
    });
  }
  if (!narratorPick.info && narratorPick.loading !== "info") {
    narratorPick.loading = "info";
    try {
      narratorPick.info = await call(
        "GET", `/tasks/${encodeURIComponent(state.taskId)}/narration/voice`);
      narratorPick.server = narratorPick.info.server
        || ((narratorPick.info.servers || [])[0] || {}).id || "";
    } catch {
      // An older server: the video's own voice is the only one offered.
      narratorPick.info = { voice: "", server: "", servers: [], language: "" };
    }
    narratorPick.loading = "";
    await loadNarratorVoices();
    redraw();
  }
}

async function loadNarratorVoices() {
  const server = narratorPick.server;
  if (!server) { narratorPick.groups = []; return; }
  narratorPick.loading = server;
  try {
    const query = new URLSearchParams({
      server, language: (narratorPick.info && narratorPick.info.language) || "",
    });
    const found = await call("GET", `/new-video/voices?${query}`);
    if (narratorPick.server !== server) return;
    narratorPick.groups = (found && found.groups) || [];
    narratorPick.notes = (found && found.notes) || [];
  } catch (error) {
    narratorPick.groups = [];
    narratorPick.notes = [String(error.message || error)];
  } finally {
    if (narratorPick.loading === server) narratorPick.loading = "";
  }
}

/** Read a short sample in the chosen voice. */
async function hearNarrator(button, text) {
  if (!narratorPick.voice) return;
  if (narratorPick.sample) { narratorPick.sample.pause(); narratorPick.sample = null; }
  if (state.playing) stop();
  button.disabled = true;
  const label = button.textContent;
  button.textContent = "Reading…";
  try {
    const headers = { "Content-Type": "application/json" };
    const key = apiKey();
    if (key) headers["x-api-key"] = key;
    const response = await fetch(API + "/new-video/voice-preview", {
      method: "POST",
      headers,
      body: JSON.stringify({
        voice_name: narratorPick.voice,
        voice_rate: (narratorPick.info && narratorPick.info.rate) || 1,
        voice_volume: 1,
        // The line itself: what is heard is this voice saying these words.
        text: String(text || "").slice(0, 240),
      }),
    });
    if (!response.ok) {
      let payload = null;
      try { payload = await response.json(); } catch { /* not JSON */ }
      throw new Error((payload && payload.message) || response.statusText);
    }
    narratorPick.sample = new Audio(URL.createObjectURL(await response.blob()));
    await narratorPick.sample.play();
  } catch (error) {
    say(String(error.message || error), "error");
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

/** Queue these lines to be recorded again, with `voice` or the video's own. */
async function retakeLines(lines, voice) {
  try {
    const made = await call(
      "POST", `/tasks/${encodeURIComponent(state.taskId)}/narration/retake`,
      { lines, voice: voice || "" });
    const queued = ((made && made.queued) || []).length;
    const waiting = ((made && made.waiting) || []).length;
    say((queued === 1 ? "1 line" : `${queued} lines`) + " queued to be recorded again"
      + (voice ? ` with ${narratorLabel(voice)}` : "")
      + (waiting ? `; ${waiting} already waiting.` : ".")
      + " They are recorded one at a time; keep editing.");
    await fetchQueue();
    drawInspector();
    watchQueue();
  } catch (error) {
    say(String(error.message || error), "error");
  }
}

/** A voice's name as the list shows it. */
function narratorLabel(voice) {
  for (const group of narratorPick.groups) {
    const row = (group.voices || []).find((one) => one.id === voice);
    if (row) return row.label || voice;
  }
  return voice;
}

/** The part of a panel where the narrator is chosen and the lines sent.
    `lines` are the line numbers; `sample` is words to read as a sample. */
function drawNarratorGroup(lines, sample) {
  const many = lines.length > 1;
  const box = inspectorGroup(many ? "Record them again" : "Another narrator");
  const redraw = () => { if (box.isConnected) drawInspector(); };
  loadNarrator(redraw);

  const note = document.createElement("p");
  note.className = "hint";
  note.textContent = many
    ? `These ${lines.length} lines are recorded again, with the same words, one at `
      + "a time. Choose who says them."
    : "Another voice says this line, with the same words. The video's own "
      + "voice is not changed, so the rest of the narration stays with it.";
  box.appendChild(note);

  const info = narratorPick.info;
  const field = (label, options, value, changed) => {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = label;
    const select = document.createElement("select");
    for (const option of options) select.appendChild(option);
    select.value = value;
    select.addEventListener("change", () => changed(select.value));
    wrap.append(caption, select);
    box.appendChild(wrap);
    return select;
  };
  const option = (value, text) => {
    const node = document.createElement("option");
    node.value = value;
    node.textContent = text;
    return node;
  };

  if (info && (info.servers || []).length) {
    field("Voice service", info.servers.map((one) => option(one.id, one.label)),
      narratorPick.server, async (server) => {
        narratorPick.server = server;
        narratorPick.voice = "";
        narratorPick.groups = [];
        drawInspector();
        await loadNarratorVoices();
        redraw();
      });
    const voices = [];
    // With several lines the video's own voice is a choice; with one, the
    // "Record it again" part above already is that.
    voices.push(option("", many
      ? `This video's voice${info.voice ? ` (${narratorLabel(info.voice)})` : ""}`
      : "Choose a voice…"));
    for (const group of narratorPick.groups) {
      const heading = document.createElement("optgroup");
      heading.label = group.label || "";
      for (const row of group.voices || []) {
        heading.appendChild(option(row.id, row.label || row.id));
      }
      voices.push(heading);
    }
    field("Narrator", voices, narratorPick.voice, (voice) => {
      narratorPick.voice = voice;
      drawInspector();
    });
    if (narratorPick.loading) {
      const wait = document.createElement("p");
      wait.className = "hint";
      wait.textContent = "Reading the voices…";
      box.appendChild(wait);
    }
    for (const said of narratorPick.notes) {
      const problem = document.createElement("p");
      problem.className = "hint warn";
      problem.textContent = said;
      box.appendChild(problem);
    }
  }

  const refusal = retakeRefusal();
  const row = document.createElement("div");
  row.className = "row";
  const hear = button("Hear this voice", "small", () => hearNarrator(hear, sample));
  hear.disabled = !narratorPick.voice;
  hear.title = "Reads the line in the chosen voice, without recording anything.";
  const record = button(
    many ? `Record these ${lines.length} lines` : "Record this line with it", "small",
    () => retakeLines(lines, narratorPick.voice));
  // One line needs another voice chosen: with its own voice it is the
  // button above. Several can be recorded with either.
  record.disabled = !!refusal || !!state.busy || (!many && !narratorPick.voice);
  row.append(hear, record);
  box.appendChild(row);
  if (refusal) {
    const why = document.createElement("p");
    why.className = "hint warn";
    why.textContent = refusal;
    box.appendChild(why);
  }
  ui.inspBody.appendChild(box);
}

/** The buttons that choose lines, under a line's panel. */
function drawLineChoosing(count) {
  const total = ((state.data && state.data.narration_segments) || []).length;
  const row = document.createElement("div");
  row.className = "row";
  if (count < total) {
    const all = button(`Select all ${total} lines`, "small", selectAllLines);
    all.title = "Ctrl+A does the same while a line is selected. Ctrl+click and "
      + "Shift+click on the Voice track choose some of them.";
    row.append(all);
  }
  if (count > 1) row.append(button("Back to one line", "small", clearPickedLines));
  ui.inspBody.appendChild(row);
}

/** The panel when several narration lines are chosen. Returns false with
    one or none, which the single line's panel handles. */
function drawLinesPanel() {
  const lines = pickedLines();
  if (lines.length < 2) return false;
  const segments = (state.data && state.data.narration_segments) || [];
  ui.inspTitle.textContent = `${lines.length} narration lines`;

  const said = inspectorGroup("The lines");
  const list = document.createElement("div");
  list.className = "line-list";
  for (const index of lines) {
    const row = document.createElement("div");
    row.className = "line-list-row";
    const waiting = lineJob({ index });
    row.textContent = `${index + 1}. ${segments[index].text}`
      + (waiting ? (waiting.state === "running" ? "  (recording now)" : "  (in the queue)") : "");
    list.appendChild(row);
  }
  said.appendChild(list);
  ui.inspBody.appendChild(said);

  drawNarratorGroup(lines, segments[lines[0]].text);
  drawLineChoosing(lines.length);
  return true;
}
