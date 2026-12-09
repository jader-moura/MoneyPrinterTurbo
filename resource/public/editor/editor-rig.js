"use strict";

/* ---------- the rig of a cast member (cutout videos) ----------

   A person of a cutout video's cast is cut into parts Blender moves: the
   head, the two arms and the body. The server proposes three cuts (neck and
   shoulders) and the pivots; here the user corrects them on the picture:

   * a cut is a polyline: click on the picture to add a point at its end,
     drag a point to move it, double-click a point to take it out. It goes
     around what lies over the body (a beard, a wide sleeve);
   * a pivot is where a part turns: pick "Pivot" and click.

   Saving splits the picture again and shows each part tinted. "Fill hidden
   parts" asks the image server for the picture without the head and arms
   (what they hide), and "Rig test" renders each part turned ±30°. Both are
   queued, like a picture. The server side is app/services/cutout/rig.py.

   Loaded before editor.js and only declares functions (see editor-cast.js). */

const RIG_PARTS = { head: "Head", arm_l: "Left arm", arm_r: "Right arm", body: "Body (feet)" };
const RIG_COLOURS = { head: "#ffbe28", arm_l: "#50dc78", arm_r: "#f05ac8", body: "#5aa0ff" };
const CUTOUT_ACTIONS = {
  fill: "Filling hidden parts", test: "Rig test", blink: "Blinks",
  near: "Foreground", place_test: "Background test",
  pose_lying: "Drawing lying", pose_sitting: "Drawing sitting", pose_kneeling: "Drawing kneeling",
  plan: "Writing the plan", backdrop: "Drawing the background", preview: "Quick preview",
  render: "Rendering the scene", scene: "Writing the scene",
};

const RIG_POSES = { lying: "Lying asleep", sitting: "Sitting", kneeling: "Kneeling" };

const rigView = { member: null, data: null, cuts: {}, pivots: {}, part: "head",
  mode: "cut", dirty: false, busy: false, drag: null };

function cutoutJobLabel(job) {
  return CUTOUT_ACTIONS[job.direction] || job.direction || "Cutout";
}

function rigEl(id) { return document.getElementById(id); }

function rigPath(suffix) {
  return `/tasks/${encodeURIComponent(state.taskId)}/cutout/rig/`
    + `${encodeURIComponent(rigView.member.id)}${suffix || ""}`;
}

/** Whether a member can be rigged: a person, approved, in a cutout video. */
function rigOffered(member) {
  const data = castData();
  return !!data.cutout && member.kind === "character" && member.approved;
}

function rigJobs() {
  return (state.queue.jobs || []).filter((job) => job.kind === "cutout"
    && rigView.member && job.scene_id === rigView.member.id
    && (job.state === "queued" || job.state === "running"));
}

async function openRig(member) {
  rigView.member = member;
  rigView.data = null;
  rigView.dirty = false;
  rigView.part = "head";
  rigView.mode = "cut";
  rigEl("rig-title").textContent = `Rig ${member.name} for Blender`;
  rigEl("rig-modal").hidden = false;
  rigNote("Reading the rig…", "pending");
  try {
    let data = await call("GET", rigPath());
    if (!data.ready) data = await call("POST", rigPath("/prepare"), { again: false });
    rigTake(data);
    rigNote(data.error ? data.error : "", data.error ? "error" : "");
  } catch (error) {
    rigNote(String(error.message || error), "error");
  }
  drawRig();
}

function closeRig() {
  rigEl("rig-modal").hidden = true;
  rigView.member = null;
}

function rigTake(data) {
  rigView.data = data;
  rigView.cuts = JSON.parse(JSON.stringify(data.cuts || {}));
  rigView.pivots = JSON.parse(JSON.stringify(data.pivots || {}));
  rigView.dirty = false;
}

function rigNote(text, kind) {
  const note = rigEl("rig-status");
  note.textContent = text || "";
  note.className = "hint" + (kind ? " " + kind : "");
}

async function rigDo(label, work) {
  if (rigView.busy) return;
  rigView.busy = true;
  rigNote(`${label}…`, "pending");
  let said = "";
  let kind = "";
  try {
    said = (await work()) || "";
  } catch (error) {
    said = String(error.message || error);
    kind = "error";
  } finally {
    rigView.busy = false;
    drawRig();
    rigNote(said, kind);
  }
}

function rigSave() {
  return rigDo("Saving and splitting", async () => {
    const data = await call("PUT", rigPath(), { cuts: rigView.cuts, pivots: rigView.pivots });
    rigTake(data);
    return data.error ? data.error : "Split. Check the colours: each part is one colour.";
  });
}

function rigPropose() {
  return rigDo("Proposing the cuts again", async () => {
    rigTake(await call("POST", rigPath("/prepare"), { again: true }));
    return "Proposed from the picture again.";
  });
}

function rigQueue(action) {
  return rigDo(CUTOUT_ACTIONS[action], async () => {
    if (rigView.dirty) rigTake(await call("PUT", rigPath(), { cuts: rigView.cuts, pivots: rigView.pivots }));
    const job = await call("POST", `/tasks/${encodeURIComponent(state.taskId)}/cutout/jobs`,
      { anchor: rigView.member.id, action, label: rigView.member.name });
    await fetchQueue();
    watchQueue();
    const ahead = job && job.position > 1 ? ` ${job.position - 1} ahead of it.` : "";
    return `Queued.${ahead} This window shows the result when it is done.`;
  });
}

function rigForgetFill() {
  return rigDo("Building without the fill", async () => {
    rigTake(await call("DELETE", rigPath("/fill")));
    return "Built without the fill: the body is stretched into what the parts covered.";
  });
}

/** editor.js's ``refresh``: a queued job may have finished. */
async function rigRefreshed() {
  const modal = rigEl("rig-modal");
  if (!modal || modal.hidden || !rigView.member || rigView.busy || rigView.dirty) return;
  try {
    const data = await call("GET", rigPath());
    const changed = !rigView.data || data.preview !== rigView.data.preview
      || data.test !== rigView.data.test || data.blink_preview !== rigView.data.blink_preview
      || JSON.stringify(data.poses) !== JSON.stringify(rigView.data.poses);
    if (changed) { rigTake(data); drawRig(); }
  } catch { /* the next refresh tries again */ }
}

/* ---------- drawing ---------- */

function drawRig() {
  const data = rigView.data;
  const stage = rigEl("rig-stage");
  stage.innerHTML = "";
  if (!data || !data.canvas) return;
  const [width, height] = data.canvas;
  const picture = document.createElement("img");
  picture.src = data.picture;
  picture.alt = "";
  picture.draggable = false;
  stage.appendChild(picture);

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.classList.add("rig-overlay");
  svg.addEventListener("click", (event) => rigClick(event, svg));
  stage.appendChild(svg);
  const radius = Math.max(6, width / 90);
  for (const [part, line] of Object.entries(rigView.cuts)) {
    const chosen = part === rigView.part;
    const poly = document.createElementNS(svg.namespaceURI, "polyline");
    poly.setAttribute("points", line.map((p) => p.join(",")).join(" "));
    poly.setAttribute("class", "rig-cut" + (chosen ? " chosen" : ""));
    poly.style.stroke = RIG_COLOURS[part];
    svg.appendChild(poly);
    line.forEach((point, at) => {
      const dot = document.createElementNS(svg.namespaceURI, "circle");
      dot.setAttribute("cx", point[0]);
      dot.setAttribute("cy", point[1]);
      dot.setAttribute("r", chosen ? radius : radius * 0.6);
      dot.setAttribute("class", "rig-point");
      dot.style.fill = RIG_COLOURS[part];
      dot.addEventListener("mousedown", (event) => rigGrab(event, svg, "cut", part, at));
      dot.addEventListener("dblclick", (event) => {
        event.stopPropagation();
        if (line.length > 2) { line.splice(at, 1); rigView.dirty = true; drawRig(); }
      });
      svg.appendChild(dot);
    });
  }
  for (const [part, point] of Object.entries(rigView.pivots)) {
    const ring = document.createElementNS(svg.namespaceURI, "rect");
    const size = radius * 2.4;
    ring.setAttribute("x", point[0] - size / 2);
    ring.setAttribute("y", point[1] - size / 2);
    ring.setAttribute("width", size);
    ring.setAttribute("height", size);
    ring.setAttribute("transform", `rotate(45 ${point[0]} ${point[1]})`);
    ring.setAttribute("class", "rig-pivot" + (part === rigView.part ? " chosen" : ""));
    ring.style.fill = RIG_COLOURS[part];
    ring.addEventListener("mousedown", (event) => rigGrab(event, svg, "pivot", part));
    svg.appendChild(ring);
  }

  const parts = rigEl("rig-parts");
  parts.innerHTML = "";
  for (const [part, label] of Object.entries(RIG_PARTS)) {
    const pick = button(label, "small" + (part === rigView.part ? " primary" : ""), () => {
      rigView.part = part;
      if (part === "body") rigView.mode = "pivot";
      drawRig();
    });
    pick.style.borderColor = RIG_COLOURS[part];
    parts.appendChild(pick);
  }
  for (const [mode, label] of [["cut", "Cut"], ["pivot", "Pivot"]]) {
    const pick = button(label, "small" + (mode === rigView.mode ? " primary" : ""), () => {
      rigView.mode = mode;
      drawRig();
    });
    pick.disabled = mode === "cut" && rigView.part === "body";
    pick.title = mode === "cut"
      ? "Click on the picture to add a point at the end of this part's cut; drag a point to move it; double-click it to take it out."
      : "Click on the picture where this part turns.";
    parts.appendChild(pick);
  }
  const clear = button("New cut", "small", () => {
    rigView.cuts[rigView.part] = [];
    rigView.mode = "cut";
    rigView.dirty = true;
    drawRig();
  });
  clear.disabled = rigView.part === "body";
  clear.title = "Start this part's cut again: click its points from one side of the figure to the other.";
  parts.appendChild(clear);

  const preview = rigEl("rig-preview");
  preview.innerHTML = "";
  if (data.preview) {
    const shot = document.createElement("img");
    shot.src = data.preview;
    shot.alt = "The parts, each in its own colour";
    preview.appendChild(shot);
  }
  if (data.blink_preview) {
    const blinkShot = document.createElement("img");
    blinkShot.src = data.blink_preview;
    blinkShot.alt = "The eyes open and closed";
    blinkShot.className = "rig-blink";
    blinkShot.title = data.blink
      ? `Eyes open and closed: ${(data.blink.changed * 100).toFixed(1)}% of the picture changed`
      : "";
    preview.appendChild(blinkShot);
  }
  const video = rigEl("rig-test");
  video.innerHTML = "";
  if (data.test) {
    const player = document.createElement("video");
    player.src = data.test;
    player.controls = true;
    player.loop = true;
    video.appendChild(player);
  }
  const jobs = rigJobs();
  const posesBox = rigEl("rig-poses");
  posesBox.innerHTML = "";
  for (const one of data.poses || []) {
    const card = document.createElement("div");
    card.className = "rig-pose";
    if (one.picture) {
      const shot = document.createElement("img");
      shot.src = one.picture;
      shot.alt = one.pose;
      card.appendChild(shot);
    }
    const label = RIG_POSES[one.pose] || one.pose;
    const draw = button(one.picture ? `${label} again` : `Draw ${label.toLowerCase()}`, "small",
      () => rigQueue(`pose_${one.pose}`));
    draw.disabled = rigView.busy || !data.built || jobs.length > 0;
    draw.title = "The image server draws this person in this pose from the approved picture. Queued; about a minute.";
    card.appendChild(draw);
    posesBox.appendChild(card);
  }
  rigEl("rig-state").textContent = jobs.length
    ? jobs.map((job) => `${cutoutJobLabel(job)}: ${job.state}`).join(" · ")
    : (data.built ? "Split" : "Not split yet")
      + (data.filled ? " · hidden parts filled" : " · hidden parts stretched")
      + (data.face ? ` · Blender face: ${data.face}` : " · face as drawn")
      + (rigView.dirty ? " · changes not saved" : "");
  rigEl("rig-save").disabled = rigView.busy;
  rigEl("rig-fill").disabled = rigView.busy || !data.built || jobs.length > 0;
  rigEl("rig-unfill").hidden = !data.filled;
  rigEl("rig-run-test").disabled = rigView.busy || !data.built || jobs.length > 0;
  rigEl("rig-blink").disabled = rigView.busy || !data.built || jobs.length > 0;
  rigEl("rig-blink").textContent = data.blink ? "Blinks again" : "Blinks";
}

/* ---------- pointing ---------- */

function rigPoint(event, svg) {
  const box = svg.getBoundingClientRect();
  const [width, height] = rigView.data.canvas;
  return [Math.round((event.clientX - box.left) / box.width * width),
    Math.round((event.clientY - box.top) / box.height * height)];
}

function rigClick(event, svg) {
  if (rigView.drag || !rigView.data) return;
  const point = rigPoint(event, svg);
  if (rigView.mode === "pivot") {
    rigView.pivots[rigView.part] = point;
  } else if (rigView.part !== "body") {
    (rigView.cuts[rigView.part] = rigView.cuts[rigView.part] || []).push(point);
  }
  rigView.dirty = true;
  drawRig();
}

function rigGrab(event, svg, what, part, at) {
  event.preventDefault();
  event.stopPropagation();
  rigView.part = part;
  rigView.drag = { what, part, at };
  const move = (moved) => {
    const point = rigPoint(moved, svg);
    if (what === "pivot") rigView.pivots[part] = point;
    else rigView.cuts[part][at] = point;
    rigView.dirty = true;
    drawRig();
  };
  const drop = () => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", drop);
    // The click that ends a drag must not add a point.
    setTimeout(() => { rigView.drag = null; }, 0);
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", drop);
}

/** Wiring that needs the page: called once by editor.js. */
function setUpRig() {
  rigEl("rig-close").addEventListener("click", closeRig);
  rigEl("rig-save").addEventListener("click", rigSave);
  rigEl("rig-propose").addEventListener("click", rigPropose);
  rigEl("rig-fill").addEventListener("click", () => rigQueue("fill"));
  rigEl("rig-unfill").addEventListener("click", rigForgetFill);
  rigEl("rig-run-test").addEventListener("click", () => rigQueue("test"));
  rigEl("rig-blink").addEventListener("click", () => rigQueue("blink"));
  rigEl("rig-modal").addEventListener("click", (event) => {
    if (event.target === rigEl("rig-modal")) closeRig();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !rigEl("rig-modal").hidden) closeRig();
  });
}
