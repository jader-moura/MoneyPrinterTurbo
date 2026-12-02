"use strict";

/* ---------- effects on a moment of the picture ----------

   A flash on the reveal, a shake on the impact, a glitch, a stretch in black
   and white. Each is a clip on the Direction track, like a sound effect:
   chosen from a list, dragged, stretched, made weaker or stronger. The
   finishing pass carries them out with ffmpeg (moment_effects.py).

   This preview draws them with CSS, from the same lengths and strengths:
   a filter on the picture, a sheet laid over it, a nudge of the frame. It is
   close, not exact (a browser has no film grain or colour-channel split to
   offer), and the list says so. The captions are not touched, as in the
   finished video.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/* name, label, group, what it is. The same list, in the same order, as
   moment_effects.EFFECTS. */
const FX_EFFECTS = [
  ["flash", "Flash", "Moments", "A white flash that fades: a camera, a reveal."],
  ["dip", "Blink to black", "Moments", "The picture goes dark and comes back."],
  ["shake", "Shake", "Moments", "The frame shakes and settles: an impact."],
  ["punch", "Zoom punch", "Moments", "A quick jolt in and back: emphasis on a word."],
  ["glitch", "Glitch", "Moments", "Colours split and jump, as a broken signal does."],
  ["bw", "Black and white", "Stretches", "No colour: a memory, an old record."],
  ["blur", "Blur", "Stretches", "Out of focus: something not yet known."],
  ["vhs", "Old tape", "Stretches", "Colour fringes and noise, as on a worn tape."],
  ["grain", "Heavy grain", "Stretches", "Coarse film grain."],
  ["vignette", "Dark edges", "Stretches", "The edges fall off to black: closing in."],
  ["negative", "Negative", "Stretches", "Light and dark swapped: an X-ray, a shock."],
];
const FX_STRENGTHS = [[0.5, "Light"], [1, "Usual"], [1.5, "Strong"]];
/* How long each lasts when it is tried from the list, in seconds. */
const FX_TRY_SECONDS = { flash: 0.45, dip: 0.5, shake: 0.6, punch: 0.4, glitch: 0.5 };
const FX_SHAKE_ZOOM = 0.07;
const FX_PUNCH_ZOOM = 0.12;

/* An effect being tried from the list: played once on the picture. */
const fxTrial = { name: "", strength: 1, since: 0, seconds: 0, frame: 0 };

function fxLabel(name) {
  const found = FX_EFFECTS.find(([key]) => key === name);
  return found ? found[1] : "effect";
}

/** What one effect does to the picture `along` (0 to 1) its length:
    `{filters: [...], sheet: {...} | null, move: [dx%, dy%, scale] | null}`. */
function fxLook(name, strength, along, since) {
  const k = Number(strength) || 1;
  const out = { filters: [], sheet: null, move: null };
  if (name === "flash") {
    out.sheet = { background: "#fff", opacity: unit(0.8 * k * (1 - along)) };
  } else if (name === "dip") {
    out.sheet = { background: "#000", opacity: unit(0.9 * k * Math.sin(Math.PI * along)) };
  } else if (name === "shake") {
    // The same waves as the render: a share of the room the zoom leaves.
    const zoom = FX_SHAKE_ZOOM * k * (1 - along);
    const room = (zoom / (1 + zoom)) / 2 * 100;
    out.move = [
      room * 0.9 * Math.sin(2 * Math.PI * 17 * since) * Math.cos(2 * Math.PI * 5.3 * since),
      room * 0.9 * Math.sin(2 * Math.PI * 13 * since + 1) * Math.cos(2 * Math.PI * 7.1 * since),
      1 + zoom,
    ];
  } else if (name === "punch") {
    out.move = [0, 0, 1 + FX_PUNCH_ZOOM * k * (1 - along) ** 2];
  } else if (name === "glitch") {
    const slice = Math.floor(since / 0.1) % 5;
    const jump = [1, -0.6, 0.35, -1, 0.7][slice];
    out.filters.push(`hue-rotate(${Math.round(60 * jump * k)}deg)`, "saturate(1.8)", "contrast(1.2)");
    out.move = [1.2 * jump * k, 0, 1];
  } else if (name === "bw") {
    out.filters.push(`grayscale(${unit(k)})`);
  } else if (name === "blur") {
    const wide = ui.frame.clientWidth || 300;
    out.filters.push(`blur(${(11 * k * wide / 1080).toFixed(2)}px)`);
  } else if (name === "vhs") {
    out.filters.push("saturate(0.75)", "contrast(1.08)");
    out.sheet = { className: "fx-lines", opacity: unit(0.5 * k) };
  } else if (name === "grain") {
    out.sheet = { className: "fx-grain", opacity: unit(0.45 * k) };
  } else if (name === "vignette") {
    out.sheet = { className: "fx-edges", opacity: unit(0.85 * k) };
  } else if (name === "negative") {
    out.filters.push("invert(1)");
  }
  return out;
}

/** The effects on the picture at this moment: the ones the playhead is in,
    and one being tried from the list. */
function fxActive() {
  const found = [];
  const at = state.playhead;
  const ready = state.direction && state.direction.state === "ready" ? state.direction : null;
  for (const effect of (ready && ready.fx) || []) {
    if (at >= effect.start && at < effect.end) {
      found.push([effect.name, effect.strength,
        (at - effect.start) / Math.max(0.001, effect.end - effect.start), at - effect.start]);
    }
  }
  if (fxTrial.name) {
    const since = (performance.now() - fxTrial.since) / 1000;
    if (since < fxTrial.seconds) {
      found.push([fxTrial.name, fxTrial.strength, since / fxTrial.seconds, since]);
    }
  }
  return found;
}

/** Put the picture's transform together: the effects' nudge over the camera
    move's window (editor-camera.js), which is the order the render has. */
function composePreviewTransform() {
  const wanted = `${state.fxTransform || ""} ${state.cameraTransform || ""}`.trim();
  if (ui.preview.style.transform !== wanted) {
    ui.preview.style.transformOrigin = "0 0";
    ui.preview.style.transform = wanted;
  }
}

/** Draw the effects of this moment on the preview. Called on every frame. */
function applyFxPreview() {
  const filters = [];
  const sheets = [];
  let dx = 0;
  let dy = 0;
  let scale = 1;
  for (const [name, strength, along, since] of fxActive()) {
    const look = fxLook(name, strength, along, since);
    filters.push(...look.filters);
    if (look.sheet) sheets.push(look.sheet);
    if (look.move) { dx += look.move[0]; dy += look.move[1]; scale *= look.move[2]; }
  }
  const filter = filters.join(" ");
  if (ui.preview.style.filter !== filter) ui.preview.style.filter = filter;
  // Scaled about its middle, with the origin at the top left corner.
  const middle = (1 - scale) * 50;
  state.fxTransform = scale !== 1 || dx || dy
    ? `translate(${(middle + dx).toFixed(3)}%, ${(middle + dy).toFixed(3)}%) scale(${scale.toFixed(5)})`
    : "";
  composePreviewTransform();

  const holder = ui.fxSheets;
  while (holder.children.length > sheets.length) holder.lastChild.remove();
  while (holder.children.length < sheets.length) {
    holder.appendChild(document.createElement("div"));
  }
  sheets.forEach((sheet, number) => {
    const node = holder.children[number];
    node.className = `fx-sheet ${sheet.className || ""}`;
    node.style.background = sheet.background || "";
    node.style.opacity = String(sheet.opacity);
  });
}

/** Play an effect once on the picture, so that it can be seen before it is
    used. A stretch (black and white, blur) is shown for a second and a half. */
function tryFx(name, strength) {
  cancelAnimationFrame(fxTrial.frame);
  Object.assign(fxTrial, {
    name, strength: Number(strength) || 1, since: performance.now(),
    seconds: FX_TRY_SECONDS[name] || 1.5,
  });
  const step = () => {
    applyFxPreview();
    if ((performance.now() - fxTrial.since) / 1000 < fxTrial.seconds) {
      fxTrial.frame = requestAnimationFrame(step);
    } else {
      fxTrial.name = "";
      applyFxPreview();
    }
  };
  step();
}

/** The list an effect is chosen from, in a piece's panel. */
function drawFxPicker(box, item, changed) {
  const list = document.createElement("div");
  list.className = "sfx-list";
  box.appendChild(list);
  const draw = () => {
    list.innerHTML = "";
    let group = "";
    for (const [name, label, heading, what] of FX_EFFECTS) {
      if (heading !== group) {
        group = heading;
        const head = document.createElement("div");
        head.className = "sfx-group";
        head.textContent = heading;
        list.appendChild(head);
      }
      const row = document.createElement("div");
      row.className = "sfx-row" + (name === item.fx ? " chosen" : "");
      const see = button("▶", "small sfx-hear", (event) => {
        event.stopPropagation();
        tryFx(name, item.strength || 1);
      });
      see.title = "See it on the picture";
      const title = document.createElement("span");
      title.className = "sfx-name";
      title.textContent = label;
      row.title = what;
      row.append(see, title);
      row.addEventListener("click", () => {
        item.fx = name;
        item.label = label;
        draw();
        changed();
        tryFx(name, item.strength || 1);
      });
      list.appendChild(row);
    }
  };
  draw();

  const wrap = document.createElement("div");
  wrap.className = "field";
  const caption = document.createElement("label");
  caption.textContent = "How strong";
  const select = document.createElement("select");
  for (const [value, text] of FX_STRENGTHS) {
    const option = document.createElement("option");
    option.value = String(value);
    option.textContent = text;
    select.appendChild(option);
  }
  select.value = String(Number(item.strength) || 1);
  select.addEventListener("change", () => {
    item.strength = Number(select.value);
    if (item.fx) tryFx(item.fx, item.strength);
  });
  wrap.append(caption, select);
  box.appendChild(wrap);

  const note = document.createElement("p");
  note.className = "hint";
  note.textContent = "The preview here is close to the finished video, not "
    + "exact: grain, the old-tape look and the glitch are drawn more simply.";
  box.appendChild(note);
}

/** Called once by editor.js when its `ui` is ready. */
function initFx() {
  // The sheets laid over the picture (a flash, dark edges): above the video
  // and its held frame, under the captions and cards.
  const holder = document.createElement("div");
  holder.id = "fx-sheets";
  holder.className = "fx-sheets";
  ui.hold.insertAdjacentElement("afterend", holder);
  ui.fxSheets = holder;
  state.fxTransform = "";
}
