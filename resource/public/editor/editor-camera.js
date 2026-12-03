"use strict";

/* ---------- camera moves ----------

   A scene can have a camera move on a point you choose: push in on a face,
   punch in on a detail, pull out to reveal, pan from one thing to another.
   It works on a still picture and on an animated clip alike, because the
   move is not baked into the scene's file: it is kept on the scene and
   applied when the video is rendered (camera_moves.py).

   This preview draws the same move with the same numbers. `cameraWindow`
   below is that file's `window`, line for line; a test compares the two.
   The preview's <video> is scaled and shifted inside its frame, which clips
   it, so what is seen is the window the render will cut out.

   The point is set by clicking on the picture. While that is being done the
   move is taken off the preview, so the click lands on the whole picture.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/* name, label, what it does, whether it goes from one point to another.
   The same list, in the same order, as camera_moves.MOVES. */
const CAMERA_MOVES = [
  ["push_in", "Push in", "Moves slowly in on the point, for the whole scene.", false],
  ["punch_in", "Punch in", "Jumps in on the point at the start and holds.", false],
  ["pull_out", "Pull out", "Starts close on the point and opens to the whole picture.", false],
  ["pan", "Pan", "Travels from the first point to the second.", true],
  ["drift", "Handheld drift", "Stays near the point, wandering a little.", false],
  ["hold_snap", "Hold, then snap", "Still until the end, then snaps in on the point.", false],
];
const CAMERA_AMOUNTS = [[0.15, "Subtle"], [0.3, "Medium"], [0.5, "Strong"], [0.8, "Extreme"]];
const CAMERA_DEFAULT_AMOUNT = 0.3;
const CAMERA_PUNCH_SECONDS = 0.35;
const CAMERA_SNAP_SECONDS = 0.45;
const CAMERA_PAN_ZOOM = 1.18;
const CAMERA_DRIFT_ZOOM = 1.1;

function cameraEase(progress) {
  const p = unit(progress);
  return p * p * (3 - 2 * p);
}

function cameraEaseOut(progress) {
  const p = unit(progress);
  return 1 - (1 - p) ** 3;
}

/** Where the zoomed window sits so that `point` stays where it is on the
    screen: a zoom is about its point, it does not slide the point to the
    middle (see camera_moves.py for why). */
function cameraPlaced(point, scale) {
  void scale;
  return unit(point);
}

/** `[scale, focusX, focusY]` at `at` seconds into a scene `seconds` long. */
function cameraWindow(camera, at, seconds) {
  const length = Math.max(Number(seconds) || 0, 1e-3);
  const time = Math.max(0, Number(at) || 0);
  const progress = unit(time / length);
  const amount = camera.amount === undefined ? CAMERA_DEFAULT_AMOUNT : Number(camera.amount);
  let x = camera.x === undefined ? 0.5 : Number(camera.x);
  let y = camera.y === undefined ? 0.5 : Number(camera.y);
  let scale;
  if (camera.move === "push_in") {
    scale = 1 + amount * cameraEase(progress);
  } else if (camera.move === "punch_in") {
    scale = 1 + amount * cameraEaseOut(time / Math.min(CAMERA_PUNCH_SECONDS, length));
  } else if (camera.move === "pull_out") {
    scale = 1 + amount * (1 - cameraEase(progress));
  } else if (camera.move === "hold_snap") {
    const snap = Math.min(CAMERA_SNAP_SECONDS, length);
    scale = 1 + amount * cameraEaseOut((time - (length - snap)) / snap);
  } else if (camera.move === "pan") {
    // Between where the window can sit at each end, not between the points:
    // see camera_moves.window.
    scale = Math.max(CAMERA_PAN_ZOOM, 1 + amount);
    const along = cameraEase(progress);
    const x2 = camera.x2 === undefined ? x : Number(camera.x2);
    const y2 = camera.y2 === undefined ? y : Number(camera.y2);
    const from = [cameraPlaced(x, scale), cameraPlaced(y, scale)];
    const to = [cameraPlaced(x2, scale), cameraPlaced(y2, scale)];
    return [scale, from[0] + (to[0] - from[0]) * along, from[1] + (to[1] - from[1]) * along];
  } else {
    scale = Math.max(CAMERA_DRIFT_ZOOM, 1 + amount * 0.5);
    const reach = 0.018;
    x += reach * (0.6 * Math.sin(time * 1.1) + 0.4 * Math.sin(time * 1.9 + 1.3));
    y += reach * (0.6 * Math.sin(time * 0.9 + 0.7) + 0.4 * Math.sin(time * 1.5 + 2.1));
    scale *= 1 + 0.006 * Math.sin(time * 0.6 + 0.4);
  }
  return [scale, cameraPlaced(x, scale), cameraPlaced(y, scale)];
}

/** Draw the move of the scene under the playhead on the preview. Called on
    every frame, with the playhead. */
function applyCameraPreview() {
  const at = clipAt(state.playhead);
  const scene = at.index >= 0 ? state.scenes[at.index] : null;
  const camera = scene && !state.cameraPick ? scene.camera : null;
  let wanted = "";
  if (camera && camera.move) {
    const [scale, fx, fy] = cameraWindow(camera, at.offset, screenDuration(scene));
    if (scale > 1.0005) {
      const left = fx * (1 - 1 / scale) * 100;
      const top = fy * (1 - 1 / scale) * 100;
      wanted = `scale(${scale.toFixed(5)}) translate(${(-left).toFixed(4)}%, ${(-top).toFixed(4)}%)`;
    }
  }
  // Put on the picture together with the nudge of an effect on this moment
  // (editor-fx.js): both scale it about its top left corner.
  ui.preview.style.transformOrigin = "0 0";
  state.cameraTransform = wanted;
  composePreviewTransform();
}

async function saveCamera(scene, camera, said) {
  let done = false;
  await run(camera.move ? "Setting the camera move" : "Taking the camera move off", async () => {
    await call("PUT", scenePath(scene.index) + "/camera", camera);
    done = true;
    return "";
  });
  if (done && said) say(said);
}

/** Leave the mode in which a click on the picture sets a point. */
function stopCameraPick() {
  state.cameraPick = null;
  ui.frame.classList.remove("picking");
  for (const mark of ui.frame.querySelectorAll(".camera-mark")) mark.remove();
  applyCameraPreview();
}

/** Show where the points are, on the whole picture. */
function drawCameraMarks(camera) {
  for (const mark of ui.frame.querySelectorAll(".camera-mark")) mark.remove();
  const points = [[camera.x, camera.y, "1"]];
  if (camera.move === "pan") points.push([camera.x2, camera.y2, "2"]);
  for (const [x, y, name] of points) {
    if (x === undefined || y === undefined) continue;
    const mark = document.createElement("div");
    mark.className = "camera-mark";
    mark.style.left = `${Number(x) * 100}%`;
    mark.style.top = `${Number(y) * 100}%`;
    mark.textContent = camera.move === "pan" ? name : "";
    ui.frame.appendChild(mark);
  }
}

/** Start choosing a point of this scene's move by clicking on the picture. */
function startCameraPick(scene, which) {
  if (state.playing) stop();
  // The playhead goes into the scene, so that it is its picture being shown.
  const offsets = sceneOffsets();
  const found = clipAt(state.playhead);
  if (found.index !== scene.index) scrubTo(offsets[scene.index] + 0.05);
  state.cameraPick = { index: scene.index, which };
  ui.frame.classList.add("picking");
  applyCameraPreview();
  drawCameraMarks(scene.camera || {});
  say(which === 2 ? "Click on the picture where the pan ends."
    : "Click on the picture where the camera should go.");
}

/** A click on the picture while a point is being chosen. */
function cameraPicked(event) {
  const pick = state.cameraPick;
  if (!pick) return;
  event.preventDefault();
  event.stopPropagation();
  const scene = state.scenes[pick.index];
  const box = ui.frame.getBoundingClientRect();
  const x = Number(unit((event.clientX - box.left) / box.width).toFixed(4));
  const y = Number(unit((event.clientY - box.top) / box.height).toFixed(4));
  stopCameraPick();
  if (!scene || !scene.camera) return;
  const camera = { ...scene.camera };
  if (pick.which === 2) { camera.x2 = x; camera.y2 = y; } else { camera.x = x; camera.y = y; }
  saveCamera(scene, camera, "The point was set. Play the scene to see the move.");
}

/** The "Camera move" part of a scene's panel. */
function cameraBox(scene) {
  const camera = scene.camera && scene.camera.move ? scene.camera : null;
  const box = inspectorGroup("Camera move");
  const field = (label, options, value, changed) => {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = label;
    const select = document.createElement("select");
    for (const [key, text] of options) {
      const option = document.createElement("option");
      option.value = String(key);
      option.textContent = text;
      select.appendChild(option);
    }
    select.value = String(value);
    select.disabled = !canEdit() || !!state.busy;
    select.addEventListener("change", () => changed(select.value));
    wrap.append(caption, select);
    box.appendChild(wrap);
    return select;
  };

  field("Move", [["", "None"], ...CAMERA_MOVES.map(([name, label]) => [name, label])],
    camera ? camera.move : "", (move) => {
      if (!move) { saveCamera(scene, { move: "" }, "The camera move was taken off."); return; }
      const next = { x: 0.5, y: 0.4, amount: CAMERA_DEFAULT_AMOUNT, ...(camera || {}), move };
      if (move === "pan" && next.x2 === undefined) {
        // A pan that starts and ends in the same place would not move.
        next.x = 0.25; next.x2 = 0.75; next.y2 = next.y;
      }
      saveCamera(scene, next, "The move is on. Click “Set the point” to say where it goes.");
    });

  const hint = document.createElement("p");
  hint.className = "hint";
  if (!camera) {
    hint.textContent = "Push in on a face, punch in on a detail, pull out to "
      + "reveal, or pan from one thing to another. Works on pictures and on "
      + "animated clips.";
    box.appendChild(hint);
    return box;
  }
  const move = CAMERA_MOVES.find(([name]) => name === camera.move);
  hint.textContent = move ? move[2] : "";
  box.appendChild(hint);
  // A picture's clip says in its name how it moves on its own. Under a
  // camera move it is baked as a still; when it could not be, say so.
  const own = String(scene.material || "").split(".").slice(-2, -1)[0] || "";
  if (/^(zoom|varied|zoom_out|pan_right|pan_left|zoom_top)-/.test(own)) {
    const both = document.createElement("p");
    both.className = "hint warn";
    both.textContent = "This picture keeps its own slow motion under the move: "
      + "its original image is not in the video's folder, so it could not be "
      + "made still.";
    box.appendChild(both);
  }

  const amounts = CAMERA_AMOUNTS.some(([value]) => Math.abs(value - camera.amount) < 0.005)
    ? CAMERA_AMOUNTS : [...CAMERA_AMOUNTS, [camera.amount, `${Math.round(camera.amount * 100)}%`]];
  field("How far", amounts, camera.amount,
    (amount) => saveCamera(scene, { ...camera, amount: Number(amount) }, ""));

  const percent = (value) => `${Math.round(Number(value) * 100)}%`;
  const where = document.createElement("p");
  where.className = "hint";
  where.textContent = camera.move === "pan"
    ? `From ${percent(camera.x)} across, ${percent(camera.y)} down, to `
      + `${percent(camera.x2)} across, ${percent(camera.y2)} down.`
    : `The point is ${percent(camera.x)} across and ${percent(camera.y)} down the picture.`;
  box.appendChild(where);

  const row = document.createElement("div");
  row.className = "row";
  const picking = state.cameraPick && state.cameraPick.index === scene.index;
  const first = button(camera.move === "pan" ? "Set where it starts" : "Set the point",
    "small", () => startCameraPick(scene, 1));
  first.disabled = !canEdit() || !!state.busy;
  row.append(first);
  if (camera.move === "pan") {
    const second = button("Set where it ends", "small", () => startCameraPick(scene, 2));
    second.disabled = !canEdit() || !!state.busy;
    row.append(second);
  }
  if (picking) row.append(button("Cancel", "small", () => { stopCameraPick(); say(""); }));
  box.appendChild(row);
  return box;
}

/** Called once by editor.js when its `ui` is ready. */
function initCamera() {
  state.cameraPick = null;
  // In the capture phase: a click on the picture otherwise selects a caption
  // or a title card under it.
  ui.frame.addEventListener("click", cameraPicked, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.cameraPick) stopCameraPick();
  });
}
