"use strict";

/* ---------- media clips: a video of your own on the timeline ----------

   "+ Video" uploads a video file and puts it on the pictures' track as a clip
   of its own, between two scenes (or before the first, or after the last). A
   file dropped on the track does the same. It plays with its own picture and
   its own sound; it is dragged to another cut and removed with Delete, like
   any clip. It is not part of a scene, and there is nothing to set up first.

   The render cuts the finished video there and plays the clip: the narration
   and the music wait for it, and the video gets longer by its length
   (media_clip.py). So the timeline is drawn the same way: everything after a
   media clip is moved along by its length (`tx`), on every track.
   `state.playhead` and every time the server knows stay what they were, the
   narration's time; only where things are drawn changes. With no media clip,
   `tx(t)` is exactly `t * state.pxPerSecond`.

   The server keeps a clip on the scene next to its cut (`scene.media`, "at"
   before or after), which is how it follows the cut when scenes move.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

const media = {
  // How long each of this task's clips is: { file: seconds }, read once.
  task: "", lengths: null, loading: false,
  // The clip playing over the preview: its node, and the media clip of the
  // timeline it is (null when it is only being looked at).
  node: null, clip: null,
  // The media clip chosen on the timeline: `${file}@${slot}`.
  picked: null,
};

function mediaPath(rest) {
  return `/tasks/${encodeURIComponent(state.taskId)}/media${rest || ""}`;
}

function mediaUrl(file) {
  return API + mediaPath("/" + encodeURIComponent(file));
}

/** Read how long this task's clips are, then draw again with it. */
function loadMedia() {
  if (media.loading || !state.taskId) return;
  media.loading = true;
  const task = state.taskId;
  call("GET", mediaPath())
    .then((found) => {
      media.lengths = {};
      for (const one of (found && found.media) || []) {
        media.lengths[one.file] = Number(one.seconds) || 0;
      }
    })
    .catch(() => { media.lengths = {}; })
    .finally(() => {
      media.loading = false;
      media.task = task;
      if (state.scenes.length) draw();
    });
}

/* ---------- where things are on the timeline ---------- */

/** The media clips of the video, in order. `time` is the cut each is at, in
    the narration's time; `start` is where it starts in the finished video;
    `slot` is how many scenes play before it. */
function mediaClips() {
  if (!state.scenes.some((scene) => scene.media && scene.media.file)) return [];
  const known = media.task === state.taskId && media.lengths ? media.lengths : null;
  const offsets = sceneOffsets();
  const last = state.scenes.length - 1;
  const clips = [];
  let missing = !known;
  state.scenes.forEach((scene, index) => {
    if (!scene.media || !scene.media.file) return;
    const file = scene.media.file;
    const after = scene.media.at === "after";
    const closing = after && index === last;
    let time = offsets[index] + (after ? screenDuration(scene) : 0);
    // After the last scene is the end of the video, narration included.
    if (closing) time = Math.max(time, narrationLength());
    const slot = index + (after ? 1 : 0);
    if (known && !(file in known)) missing = true;
    clips.push({
      time, file, seconds: (known && known[file]) || 0,
      scene: index, after, closing, slot, key: `${file}@${slot}`,
    });
  });
  // A clip whose length is not known yet (another task was open, or it was
  // just added): ask once more.
  if (missing && !media.loading) {
    if (!known || media.asked !== state.taskId + clips.map((clip) => clip.file).join("|")) {
      media.asked = state.taskId + clips.map((clip) => clip.file).join("|");
      loadMedia();
    }
  }
  let shift = 0;
  for (const clip of clips) {
    clip.start = clip.time + shift;
    shift += clip.seconds;
  }
  return clips;
}

/** How much longer than the timeline's own time the media clips make it. */
function mediaSeconds() {
  return mediaClips().reduce((sum, clip) => sum + clip.seconds, 0);
}

/** Where the narration's `time` is drawn, in pixels. A media clip at exactly
    that time is after it when `ending` (the end of a scene, of a line), and
    before it otherwise (the start of one). */
function tx(time, ending, clips) {
  let shift = 0;
  for (const clip of clips || mediaClips()) {
    if (clip.time < time - 1e-6
        || (!ending && !clip.closing && clip.time <= time + 1e-6)) {
      shift += clip.seconds;
    }
  }
  return (time + shift) * state.pxPerSecond;
}

/** How wide what runs from `start` to `end` is drawn. */
function tw(start, end, clips) {
  const all = clips || mediaClips();
  return tx(end, true, all) - tx(start, false, all);
}

/** The narration's time drawn at `x` pixels. Inside a media clip it is the
    cut that clip is at. */
function timeAtX(x, clips) {
  const at = x / state.pxPerSecond;
  let shift = 0;
  for (const clip of clips || mediaClips()) {
    if (at <= clip.start) break;
    if (at < clip.start + clip.seconds) return clip.time;
    shift += clip.seconds;
  }
  return at - shift;
}

/** True when `x` pixels is inside a media clip. */
function insideMedia(x, clips) {
  const at = x / state.pxPerSecond;
  return (clips || mediaClips()).some(
    (clip) => at > clip.start && at < clip.start + clip.seconds);
}

/** How wide the whole timeline is drawn. */
function timelineWidth() {
  return (projectTotal() + mediaSeconds()) * state.pxPerSecond;
}

/** Where the playhead is drawn. Stopped on a cut that has a media clip it is
    in front of the clip (playing on plays it); while the clip plays it walks
    through it. */
function playheadX() {
  const node = media.node;
  if (node && media.clip) {
    const inside = Math.min(node.currentTime || 0, media.clip.seconds);
    return (media.clip.start + inside) * state.pxPerSecond;
  }
  return tx(state.playhead, true);
}

/** The time in the finished video where the playhead is, and its length. */
function finalClock() {
  return `${fmt(playheadX() / state.pxPerSecond)} / ${fmt(projectTotal() + mediaSeconds())}`;
}

/** The cuts a media clip can be at: the narration's time of each slot. */
function mediaCuts() {
  const offsets = sceneOffsets();
  const last = state.scenes.length - 1;
  const end = last >= 0
    ? Math.max(offsets[last] + screenDuration(state.scenes[last]), narrationLength()) : 0;
  return [...offsets, end];
}

/** The slot whose cut is drawn nearest `x` pixels. */
function slotAtX(x) {
  let slot = 0;
  let best = Infinity;
  mediaCuts().forEach((time, at) => {
    const away = Math.abs(tx(time, true) - x);
    if (away < best) { best = away; slot = at; }
  });
  return slot;
}

function slotName(slot) {
  if (slot <= 0) return "At the start of the video";
  if (slot >= state.scenes.length) return "At the end of the video";
  return `Between scenes ${slot} and ${slot + 1}`;
}

/* ---------- playing one over the preview ---------- */

/** Take the clip off the preview. When it was playing at a cut, the playhead
    is put just past that cut, so that playing on does not start it again. */
function closeMediaPlayer() {
  const node = media.node;
  if (!node) return false;
  const clip = media.clip;
  media.node = null;
  media.clip = null;
  node.pause();
  node.remove();
  if (clip && !clip.closing) state.playhead = clip.time + 0.02;
  return true;
}

/** Play a clip over the picture. `clip` is the media clip of the timeline it
    is, or null when a file is only being looked at; `resume` plays the video
    on after it. */
function showMedia(file, clip, resume) {
  closeMediaPlayer();
  if (state.playing) stop();
  const node = document.createElement("video");
  node.className = "media-player";
  node.playsInline = true;
  node.src = mediaUrl(file);
  node.playbackRate = state.rate || 1;
  node.title = "Your video clip. Click to skip it.";
  media.node = node;
  media.clip = clip || null;
  const finished = (playOn) => {
    if (media.node !== node) return;
    const was = media.clip;
    closeMediaPlayer();
    if (!was) return;
    if (was.closing) {
      // It closed the video: back to the start, as when a video plays out.
      state.playhead = 0;
      state.loadedClip = -1;
      syncPreview(true);
      movePlayhead();
      followPlayhead(true);
    } else if (playOn) {
      play();
    } else {
      syncPreview(true);
      movePlayhead();
    }
  };
  node.addEventListener("ended", () => finished(resume));
  node.addEventListener("error", () => {
    say("The clip could not be played here; it is still put in the video.", "warn");
    finished(resume);
  });
  node.addEventListener("click", () => finished(false));
  ui.frame.classList.add("ready");
  ui.frame.appendChild(node);
  node.play().catch(() => {});
  // The playhead walks through the clip's block while it plays.
  const walk = () => {
    if (media.node !== node) return;
    movePlayhead();
    if (clip) followPlayhead();
    requestAnimationFrame(walk);
  };
  requestAnimationFrame(walk);
}

/** Called by `tick` with where the playhead was and where it is now: true
    when a media clip plays between the two, and has taken over the preview. */
function mediaDue(before, now) {
  if (media.node) return true;
  const total = projectTotal();
  for (const clip of mediaClips()) {
    const reached = now > clip.time || (clip.time >= total - 1e-6 && now >= total - 1e-6);
    if (before <= clip.time + 1e-6 && reached) {
      state.playhead = clip.time;
      showMedia(clip.file, clip, true);
      return true;
    }
  }
  return false;
}

/* ---------- on the timeline ---------- */

function pickedMedia() {
  if (!media.picked) return null;
  return mediaClips().find((clip) => clip.key === media.picked) || null;
}

function pickMedia(clip) {
  savePromptEdit();
  media.picked = clip.key;
  state.selected = -1;
  state.adding = false;
  state.line = -1;
  state.card = null;
  state.dirItem = null;
  if (typeof clearPicked === "function" && state.picked && state.picked.size) clearPicked();
  markLine();
  markSelection();
  markMedia();
  drawInspector();
  drawEditBar();
}

function markMedia() {
  for (const node of ui.videoTrack.querySelectorAll(".media-clip")) {
    node.classList.toggle("selected", node.dataset.key === media.picked);
  }
}

/** The media clips, drawn on the pictures' track. Called by `drawClips`. */
function drawMediaClips() {
  const px = state.pxPerSecond;
  for (const clip of mediaClips()) {
    const block = document.createElement("div");
    block.className = "clip media-clip" + (clip.key === media.picked ? " selected" : "");
    block.dataset.key = clip.key;
    block.style.left = clip.start * px + "px";
    block.style.width = Math.max(14, clip.seconds * px - 2) + "px";
    block.title = `Your video ${clip.file}`
      + (clip.seconds ? ` (${clip.seconds.toFixed(1)}s)` : "")
      + ". It plays here with its own picture and sound. Drag it to another cut; "
      + "Delete removes it.";
    const thumb = document.createElement("video");
    thumb.className = "clip-thumb";
    thumb.muted = true;
    thumb.preload = "metadata";
    thumb.src = mediaUrl(clip.file) + "#t=" + Math.min(1, clip.seconds / 2).toFixed(2);
    block.appendChild(thumb);
    const text = document.createElement("div");
    text.className = "clip-text";
    text.textContent = clip.file.replace(/\.[^.]+$/, "")
      + (clip.seconds ? ` · ${clip.seconds.toFixed(1)}s` : "");
    block.appendChild(text);
    const badge = document.createElement("div");
    badge.className = "clip-badge video";
    badge.textContent = "your video · own sound";
    block.appendChild(badge);
    block.addEventListener("pointerdown", (event) => startMediaDrag(event, clip, block));
    ui.videoTrack.appendChild(block);
  }
}

/** A press on a media clip chooses it; dragged, it goes to the cut nearest
    where it is let go. */
function startMediaDrag(event, clip, block) {
  if (event.button !== 0) return;
  event.stopPropagation();
  pickMedia(clip);
  if (!media.node) {
    state.playhead = clip.time;
    if (ui.narration.src) {
      try { ui.narration.currentTime = clip.time; } catch { /* not ready */ }
    }
    syncPreview(true);
    movePlayhead();
  }
  if (!canEdit() || state.busy) return;
  block = ui.videoTrack.querySelector(".media-clip.selected") || block;
  const cuts = mediaCuts();
  const startX = event.clientX;
  let slot = clip.slot;
  let moved = false;
  let marker = null;

  const onMove = (move) => {
    if (!moved && Math.abs(move.clientX - startX) < 4) return;
    if (!moved) {
      moved = true;
      block.classList.add("dragging");
      marker = document.createElement("div");
      marker.className = "drop-marker";
      ui.videoTrack.appendChild(marker);
    }
    const rect = ui.videoTrack.getBoundingClientRect();
    slot = slotAtX(move.clientX - rect.left);
    marker.style.left = tx(cuts[slot], true) + "px";
  };
  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    block.classList.remove("dragging");
    if (marker) marker.remove();
    if (moved && slot !== clip.slot) moveMedia(clip, slot);
  };
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

function moveMedia(clip, slot) {
  run("Moving the clip", async () => {
    await call("POST", mediaPath("/place"), { slot, source: clip.scene });
    media.picked = `${clip.file}@${slot}`;
    return "";
  });
}

function removeMedia(clip) {
  run("Removing the clip", async () => {
    await call("PUT", scenePath(clip.scene) + "/media", { file: "", at: "before" });
    media.picked = null;
    return "";
  });
}

/** Delete pressed: true when a media clip was chosen, and is now removed. */
function deleteSelectedMedia() {
  const clip = pickedMedia();
  if (!clip) return false;
  if (canEdit() && !state.busy) removeMedia(clip);
  return true;
}

/** Upload a video file and put it on the timeline, `slot` scenes in. */
function uploadMedia(file, slot) {
  if (!canEdit()) {
    say("Wait until this video is not busy to add a clip to it.", "warn");
    return;
  }
  if (!/^video\//.test(file.type || "") && !/\.(mp4|mov|webm|mkv|m4v)$/i.test(file.name)) {
    say(`${file.name} is not a video file.`, "warn");
    return;
  }
  run(`Uploading ${file.name}`, async () => {
    const body = new FormData();
    body.append("file", file);
    body.append("slot", String(slot));
    const headers = {};
    const key = apiKey();
    if (key) headers["x-api-key"] = key;
    const response = await fetch(API + mediaPath(), { method: "POST", headers, body });
    let payload = null;
    try { payload = await response.json(); } catch { /* an empty answer */ }
    if (!response.ok) {
      throw new Error((payload && (payload.message || payload.detail)) || response.statusText);
    }
    const stored = (payload && payload.data) || {};
    media.lengths = {};
    for (const one of stored.media || []) media.lengths[one.file] = Number(one.seconds) || 0;
    media.task = state.taskId;
    media.picked = `${stored.file}@${slot}`;
    state.selected = -1;
    state.adding = false;
    scheduleHistorySync();
    return "";
  });
}

/** "+ Video": choose a file; it goes to the cut nearest the playhead. */
function addMediaFromDisk() {
  if (!canEdit()) return;
  const cuts = mediaCuts();
  let slot = 0;
  let best = Infinity;
  cuts.forEach((time, at) => {
    const away = Math.abs(time - state.playhead);
    if (away < best) { best = away; slot = at; }
  });
  pickFile("video/*", (chosen) => uploadMedia(chosen, slot));
}

/* ---------- the panel of a chosen media clip ---------- */

/** Draws the panel of the chosen media clip and returns true, or returns
    false when none is chosen. Called by `drawInspector`. */
function drawMediaPanel() {
  const clip = pickedMedia();
  if (!clip) { media.picked = null; return false; }
  ui.inspTitle.textContent = "Your video clip";
  const locked = !canEdit() || !!state.busy;
  const box = inspectorGroup(clip.file);

  const wrap = document.createElement("div");
  wrap.className = "field";
  const caption = document.createElement("label");
  caption.textContent = "Where";
  const where = document.createElement("select");
  mediaCuts().forEach((_, slot) => {
    const option = document.createElement("option");
    option.value = String(slot);
    option.textContent = slotName(slot);
    where.appendChild(option);
  });
  where.value = String(clip.slot);
  where.disabled = locked;
  where.addEventListener("change", () => moveMedia(clip, Number(where.value)));
  wrap.append(caption, where);
  box.appendChild(wrap);

  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = "It plays here with its own picture and sound while the narration "
    + "and the music wait"
    + (clip.seconds ? `, and makes the video ${clip.seconds.toFixed(1)}s longer. ` : ". ")
    + "Drag it along the timeline to move it to another cut.";
  box.appendChild(hint);

  const row = document.createElement("div");
  row.className = "row";
  const remove = button("Remove", "small danger", () => removeMedia(clip));
  remove.disabled = locked;
  row.append(button("Play it", "small", () => showMedia(clip.file, null, false)), remove);
  box.appendChild(row);
  ui.inspBody.appendChild(box);
  return true;
}

/** Called once by editor.js when its `ui` is ready. */
function initMedia() {
  const add = document.getElementById("add-media");
  if (add) add.addEventListener("click", addMediaFromDisk);

  // A video file dropped on the pictures' track goes to the cut nearest it.
  const track = ui.videoTrack;
  const carriesFile = (event) => event.dataTransfer
    && [...(event.dataTransfer.types || [])].includes("Files");
  let marker = null;
  const unmark = () => { if (marker) { marker.remove(); marker = null; } };
  track.addEventListener("dragover", (event) => {
    if (!carriesFile(event) || !state.scenes.length) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    if (!marker) {
      marker = document.createElement("div");
      marker.className = "drop-marker";
      track.appendChild(marker);
    }
    const x = event.clientX - track.getBoundingClientRect().left;
    marker.style.left = tx(mediaCuts()[slotAtX(x)], true) + "px";
  });
  track.addEventListener("dragleave", unmark);
  track.addEventListener("drop", (event) => {
    if (!carriesFile(event) || !state.scenes.length) return;
    event.preventDefault();
    unmark();
    const file = event.dataTransfer.files && event.dataTransfer.files[0];
    if (!file) return;
    uploadMedia(file, slotAtX(event.clientX - track.getBoundingClientRect().left));
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (media.node && closeMediaPlayer()) { syncPreview(true); movePlayhead(); }
  });
}
