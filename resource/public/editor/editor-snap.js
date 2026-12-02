"use strict";

/* ---------- snapping ----------

   What is dragged on the timeline catches on the edges of what is already
   there: where a picture changes, where a narration line starts and ends,
   the playhead, the pieces of the direction, the length limit. So a music
   dropout can be ended exactly where a sentence ends, and a picture trimmed
   exactly to the line it shows, without zooming in and nudging.

   It is a matter of pixels, not seconds: within SNAP_PIXELS of an edge it
   lands on it, at any zoom. The "Snap" button turns it off; holding Alt lets
   go of it for one drag. A thin line shows the edge that was caught.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

const SNAP_PIXELS = 8;
const SNAP_KEY = "editor.snap";

/** Every edge something can catch on, in seconds. `options.scenes === false`
    leaves the pictures out (a picture being trimmed moves the ones after it);
    `options.item` leaves out that piece of direction (it is the one moving);
    `options.playhead === false` leaves the playhead out. */
function snapPoints(options) {
  const wanted = options || {};
  const points = [0];
  if (wanted.scenes !== false) {
    const offsets = sceneOffsets();
    for (let at = 0; at < offsets.length; at += 1) {
      points.push(offsets[at], offsets[at] + screenDuration(state.scenes[at]));
    }
  }
  for (const line of (state.data && state.data.narration_segments) || []) {
    points.push(line.start, line.end);
  }
  if (wanted.playhead !== false) points.push(state.playhead);
  if (state.limit) points.push(state.limit);
  const found = state.direction && state.direction.state === "ready" ? state.direction : null;
  for (const item of (found && found.items) || []) {
    if (item.id === wanted.item || item.start === null || item.start === undefined) continue;
    points.push(item.start);
    if (item.end !== null && item.end !== undefined) points.push(item.end);
  }
  for (const card of (found && found.cards) || []) points.push(card.start, card.end);
  const total = projectTotal();
  return points.filter((at) => Number.isFinite(at) && at >= 0 && at <= total + 0.001);
}

/** The edge nearest to `time` and how far it is, in seconds. */
function nearestSnap(time, options) {
  let best = null;
  let gap = Infinity;
  for (const at of snapPoints(options)) {
    const away = Math.abs(at - time);
    if (away < gap) { gap = away; best = at; }
  }
  return { at: best, gap };
}

/** `time`, or the edge it is within reach of. `event` is the pointer event
    of the drag: Alt held lets go. Shows the guide on the edge it caught. */
function snapTime(time, event, options) {
  if (!state.snap || (event && event.altKey)) { hideSnapGuide(); return time; }
  const near = nearestSnap(time, options);
  if (near.at === null || near.gap > SNAP_PIXELS / state.pxPerSecond) {
    hideSnapGuide();
    return time;
  }
  showSnapGuide(near.at);
  return near.at;
}

/** Where something `length` seconds long that starts at `start` should start:
    whichever of its two ends is nearer an edge is put on it. */
function snapSpan(start, length, event, options) {
  if (!state.snap || (event && event.altKey)) { hideSnapGuide(); return start; }
  const reach = SNAP_PIXELS / state.pxPerSecond;
  const head = nearestSnap(start, options);
  const tail = length > 0 ? nearestSnap(start + length, options) : { at: null, gap: Infinity };
  if (head.at !== null && head.gap <= reach && head.gap <= tail.gap) {
    showSnapGuide(head.at);
    return head.at;
  }
  if (tail.at !== null && tail.gap <= reach) {
    showSnapGuide(tail.at);
    return tail.at - length;
  }
  hideSnapGuide();
  return start;
}

/** The playhead dragged along the ruler: it catches on everything but itself. */
function snapScrub(time, event) {
  const at = snapTime(time, event, { playhead: false });
  // No line for the playhead: it is a line itself.
  hideSnapGuide();
  return at;
}

function showSnapGuide(at) {
  ui.snapGuide.style.left = at * state.pxPerSecond + "px";
  ui.snapGuide.hidden = false;
}

function hideSnapGuide() {
  ui.snapGuide.hidden = true;
}

function drawSnapButton() {
  ui.snap.classList.toggle("on", !!state.snap);
  ui.snap.setAttribute("aria-pressed", state.snap ? "true" : "false");
  ui.snap.title = (state.snap ? "Snapping is on" : "Snapping is off")
    + ": what you drag catches on the edges of pictures, narration lines, the "
    + "playhead and the direction. Click to turn it "
    + (state.snap ? "off" : "on") + "; hold Alt while dragging to let go of it once.";
}

/** Called once by editor.js when its `ui` is ready. */
function initSnapping() {
  let saved = null;
  try { saved = localStorage.getItem(SNAP_KEY); } catch { /* private window */ }
  state.snap = saved !== "off";
  drawSnapButton();
  ui.snap.addEventListener("click", () => {
    state.snap = !state.snap;
    try { localStorage.setItem(SNAP_KEY, state.snap ? "on" : "off"); } catch { /* same */ }
    drawSnapButton();
  });
}
