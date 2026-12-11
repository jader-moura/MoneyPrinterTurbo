"use strict";

/* ---------- the cast ----------

   The people, places and things that come back in several scenes. Each one
   gets a picture of its own, and the user approves it. Only then are the
   scenes drawn, and every scene that shows somebody from the cast is drawn
   with their picture, by the model that keeps what reference pictures show:
   Maria has the same face, the same coat, in every scene. The server side is
   app/services/cast.py.

   Here: the Cast window (from the rail, the banner over the timeline and a
   scene's panel) and the "In this picture" box in a scene's panel.

   A prompt names a member, "@maria unlocking the door of @shop", and does
   not describe her: what she looks like is written once, in the cast, and
   put into the words the image model is sent when the picture is drawn.
   Typing "@" in a prompt offers the cast; naming a member puts it in the
   picture. The window can turn prompts that still describe the cast into
   ones that name it, and check every scene against the cast.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

const CAST_KINDS = { character: "Person", place: "Place", thing: "Thing" };
const CAST_HINTS = {
  character: "What they look like: sex, age, build, skin, face, hair, and "
    + "clothes with their colours",
  place: "What the place is: its kind, era, materials and colours",
  thing: "What it is: its shape, colours and materials",
};

/* What the window is doing: whose picture is being changed (the instruction
   box is open on that card), whether a redraw waited for typing to stop, a
   click that has to be made twice, and what the image server said. */
const castView = { changing: "", stale: false, busy: false, armed: "",
  armedTimer: 0, available: null };

function castEl(id) { return document.getElementById(id); }

/** The cast as the timeline carries it (``scene_editor.describe``). */
function castData() {
  return (state.data && state.data.cast)
    || { members: [], ready: true, waiting: [], approved: 0, most_per_scene: 3 };
}

function castPath(suffix) {
  return `/tasks/${encodeURIComponent(state.taskId)}/cast${suffix || ""}`;
}

function castMemberPath(member, suffix) {
  return castPath(`/${encodeURIComponent(member.id)}${suffix || ""}`);
}

/** Only videos whose pictures come from the local image server keep a cast:
    it is the one that draws with reference pictures. */
function castOffered() {
  return !!state.data && state.videoSource === "openai_image";
}

function castActive(job) {
  return job.state === "queued" || job.state === "running";
}

/** The queue's jobs for one member's picture. */
function castJobsFor(member) {
  return (state.queue.jobs || []).filter(
    (job) => job.kind === "cast" && job.scene_id === member.id && castActive(job));
}

function castFinding() {
  return (state.queue.jobs || []).some(
    (job) => job.kind === "cast_find" && castActive(job));
}

function castChecking() {
  return (state.queue.jobs || []).some(
    (job) => job.kind === "cast_check" && castActive(job));
}

/** The ids of the members a prompt names ("@maria"), in order, each once.
    The same reading as ``cast.named_in`` on the server. */
function castNamed(text, byId) {
  const found = [];
  const pattern = /(^|[^\w@])@([a-z0-9][a-z0-9-]{0,39})/gi;
  let hit;
  while ((hit = pattern.exec(String(text || "")))) {
    let word = hit[2].toLowerCase();
    while (word && !byId[word]) {
      const cut = word.lastIndexOf("-");
      word = cut > 0 ? word.slice(0, cut) : "";
    }
    if (word && !found.includes(word)) found.push(word);
  }
  return found;
}

/** "1-3, 7" out of scene numbers counted from 1. */
function castRuns(numbers) {
  const parts = [];
  let start = null;
  let last = null;
  for (const number of numbers) {
    if (start === null) { start = last = number; continue; }
    if (number === last + 1) { last = number; continue; }
    parts.push(start === last ? `${start}` : `${start}-${last}`);
    start = last = number;
  }
  if (start !== null) parts.push(start === last ? `${start}` : `${start}-${last}`);
  return parts.join(", ");
}

function castNames(names) {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/* ---------- the window ---------- */

async function openCast() {
  if (!castOffered()) return;
  castEl("cast-modal").hidden = false;
  castView.changing = "";
  drawCast();
  // The image server is asked only here: whether it can draw with references.
  try {
    const fresh = await call("GET", castPath());
    castView.available = fresh ? fresh.available || null : null;
    if (fresh && state.data) state.data.cast = fresh;
  } catch (error) {
    castNote(String(error.message || error), "error");
  }
  drawCast();
}

function closeCast() {
  castEl("cast-modal").hidden = true;
  castView.changing = "";
}

/** editor.js's ``refresh`` calls this: the timeline (and the cast with it)
    was read again, often because a picture of the cast was just drawn. Not
    while something in the window is being typed into: that would throw the
    typing away. It is drawn again once the field is left. */
function castRefreshed() {
  const modal = castEl("cast-modal");
  if (!modal || modal.hidden) return;
  const typing = document.activeElement;
  if (typing && modal.contains(typing) && typing.matches("input, textarea")) {
    castView.stale = true;
    return;
  }
  drawCast();
}

function castNote(text, kind) {
  const note = castEl("cast-status");
  if (!note) return;
  note.textContent = text || "";
  note.className = "hint" + (kind ? " " + kind : "");
}

/** Every change goes through here: the request, the timeline read again (it
    carries the cast), the window drawn again, and what happened said. */
async function castDo(label, work) {
  if (castView.busy) return;
  castView.busy = true;
  castNote(`${label}…`, "pending");
  let said = "";
  let kind = "";
  try {
    said = (await work()) || "";
    await refresh();
  } catch (error) {
    said = String(error.message || error);
    kind = "error";
  } finally {
    castView.busy = false;
    drawCast();
    castNote(typeof said === "string" ? said : "", kind);
  }
}

/** A click that has to be made twice, for what cannot be undone here. */
function castArmed(key, onSecond) {
  if (castView.armed === key) {
    clearTimeout(castView.armedTimer);
    castView.armed = "";
    onSecond();
    return true;
  }
  castView.armed = key;
  clearTimeout(castView.armedTimer);
  castView.armedTimer = setTimeout(() => { castView.armed = ""; drawCast(); }, 4000);
  drawCast();
  return false;
}

function castQueue(member, instruction) {
  return castDo(instruction ? `Changing ${member.name}` : `Drawing ${member.name}`,
    async () => {
      const job = await call("POST", castMemberPath(member, "/draw"),
        { instruction: instruction || "" });
      await fetchQueue();
      watchQueue();
      const ahead = job && job.position > 1 ? ` ${job.position - 1} ahead of it.` : "";
      return `${member.name} is queued.${ahead} A picture takes a minute or two; `
        + "look at it and approve it when it is right.";
    });
}

function castUpload(member) {
  pickFile("image/png,image/jpeg,image/webp,image/bmp", (file) => {
    castDo(`Uploading ${file.name}`, async () => {
      await upload(castMemberPath(member, "/upload"), file);
      return `${member.name} now has ${file.name}. Approve it if it is right.`;
    });
  });
}

function castAdd(kind) {
  const taken = new Set(castData().members.map((member) => member.name.toLowerCase()));
  const word = CAST_KINDS[kind];
  let number = 1;
  while (taken.has(`${word} ${number}`.toLowerCase())) number += 1;
  return castDo(`Adding a ${word.toLowerCase()}`, async () => {
    await call("POST", castPath(), { kind, name: `${word} ${number}`, description: "" });
    return `Added ${word} ${number}: name it, say what it looks like, then draw it.`
      + " Add it to its scenes from each scene's panel.";
  });
}

function castFind() {
  const members = castData().members;
  const drawn = members.filter((member) => member.file).length;
  const go = () => castDo("Asking who and what comes back", async () => {
    await call("POST", castPath("/find"));
    await fetchQueue();
    watchQueue();
    return "The language model is reading the scenes. The cast appears here when "
      + "it is done, with nobody approved.";
  });
  // Finding it again replaces it: say so first when there is something to lose.
  if (!members.length) return go();
  castArmed("find", go);
  if (castView.armed === "find") {
    castNote(`This replaces the cast of ${members.length}`
      + (drawn ? `, and ${drawn} picture${drawn === 1 ? "" : "s"} with it` : "")
      + ". Click the button once more to go on.", "warn");
  }
}

function castNameInPrompts() {
  const count = castData().pasted || 0;
  if (!count) return;
  return castDo("Naming the cast in the prompts", async () => {
    const done = await call("POST", castPath("/name"));
    const changed = done && done.scenes ? done.scenes : 0;
    return changed
      ? `${changed} prompt${changed === 1 ? " names" : "s name"} the cast now instead `
        + "of describing it. The pictures drawn stay as they are; Undo takes it back."
      : "No prompt describes the cast in the cast's own words.";
  });
}

function castCheck() {
  return castDo("Asking which scenes show the cast", async () => {
    await call("POST", castPath("/check"));
    await fetchQueue();
    watchQueue();
    return "The language model is reading the scenes against the cast. What it "
      + "finds is listed here; nothing changes until you add it.";
  });
}

/** Accept or dismiss what the check proposed: ``picks`` or, left out, all. */
function castSettle(way, picks) {
  const many = picks ? picks.length : (castData().proposals || []).length;
  const adding = way === "accept";
  return castDo(adding ? "Adding" : "Dismissing", async () => {
    const body = picks
      ? { proposals: picks.map((one) => ({ scene: one.scene, member: one.member })) }
      : {};
    await call("POST", castPath(`/proposals/${way}`), body);
    if (!adding) return "";
    const scenes = castRuns([...new Set((picks || castData().proposals || [])
      .map((one) => one.index + 1))].sort((a, b) => a - b));
    return `Added to ${many === 1 ? "scene" : "scenes"} ${scenes}. Draw `
      + `${many === 1 ? "it" : "them"} again to see the change.`;
  });
}

function castProposals() {
  const box = castEl("cast-proposals");
  if (!box) return;
  const found = castData().proposals || [];
  box.hidden = !found.length;
  box.innerHTML = "";
  if (!found.length) return;
  const head = document.createElement("div");
  head.className = "cast-proposals-head";
  const scenes = new Set(found.map((one) => one.scene)).size;
  const said = document.createElement("span");
  said.textContent = `${scenes} scene${scenes === 1 ? " shows" : "s show"} someone or `
    + "something from the cast that the prompt does not name:";
  const all = button(`Add all ${found.length}`, "small primary",
    () => castSettle("accept"));
  const none = button("Dismiss all", "small", () => castSettle("dismiss"));
  all.disabled = none.disabled = castView.busy;
  head.append(said, all, none);
  box.appendChild(head);
  const list = document.createElement("div");
  list.className = "cast-proposals-list";
  for (const one of found) {
    const row = document.createElement("div");
    row.className = "cast-proposal";
    const what = document.createElement("span");
    what.className = "cast-proposal-what";
    const where = document.createElement("b");
    where.textContent = `Scene ${one.index + 1} · ${one.name}`;
    what.appendChild(where);
    what.appendChild(document.createTextNode(one.quote
      ? ` — “${one.quote}” becomes @${one.member}`
      : " — shown, but not named in the prompt"));
    if (!one.pictured) {
      what.appendChild(document.createTextNode(
        " (the picture is already drawn with three: it will be described in words)"));
    }
    what.title = one.prompt || "";
    const add = button("Add", "small", () => castSettle("accept", [one]));
    const skip = button("No", "small", () => castSettle("dismiss", [one]));
    add.disabled = skip.disabled = castView.busy;
    row.append(what, add, skip);
    list.appendChild(row);
  }
  box.appendChild(list);
}

function castDrawAll() {
  const undrawn = castData().members.filter(
    (member) => !member.file && member.description && !castJobsFor(member).length);
  if (!undrawn.length) return;
  return castDo(`Queueing ${undrawn.length} picture${undrawn.length === 1 ? "" : "s"}`,
    async () => {
      for (const member of undrawn) {
        await call("POST", castMemberPath(member, "/draw"), { instruction: "" });
      }
      await fetchQueue();
      watchQueue();
      return `${undrawn.length} queued. Approve each one when it is right.`;
    });
}

function drawCast() {
  const grid = castEl("cast-grid");
  if (!grid) return;
  castView.stale = false;
  const data = castData();
  const members = data.members || [];
  const approved = members.filter((member) => member.approved).length;

  const available = castView.available;
  const warn = castEl("cast-warn");
  warn.hidden = !(available && available.ok !== true && available.reason);
  warn.textContent = available && available.reason
    ? `The scenes with the cast cannot be drawn yet: ${available.reason}.` : "";

  castEl("cast-summary").textContent = !members.length
    ? "Nobody yet. Find who and what comes back in this video's scenes, or add "
      + "them yourself."
    : approved === members.length
      ? `All ${members.length} approved: draw the pictures whenever you like.`
      : `${approved} of ${members.length} approved. The pictures are drawn once `
        + "every one is.";

  grid.innerHTML = "";
  for (const member of members) grid.appendChild(castCard(member));
  castProposals();

  const pasted = data.pasted || 0;
  const nameIt = castEl("cast-name");
  nameIt.hidden = !pasted;
  nameIt.disabled = castView.busy;
  nameIt.textContent = `Name the cast in ${pasted} prompt${pasted === 1 ? "" : "s"}`;
  const checking = castChecking();
  const checkIt = castEl("cast-check");
  checkIt.hidden = !members.length;
  checkIt.disabled = castView.busy || checking || castFinding();
  checkIt.textContent = checking ? "Checking the scenes…" : "Check the scenes";

  const finding = castFinding();
  const find = castEl("cast-find");
  find.disabled = castView.busy || finding;
  find.textContent = finding ? "Finding the cast…"
    : castView.armed === "find" ? "Click again to replace the cast"
      : members.length ? "Find the cast again" : "Find the cast";
  find.classList.toggle("danger", castView.armed === "find");
  const undrawn = members.filter(
    (member) => !member.file && member.description && !castJobsFor(member).length);
  const all = castEl("cast-draw-all");
  all.hidden = !undrawn.length;
  all.disabled = castView.busy;
  all.textContent = undrawn.length === members.length
    ? "Draw them all" : `Draw the ${undrawn.length} without a picture`;
  for (const kind of Object.keys(CAST_KINDS)) {
    castEl(`cast-add-${kind}`).disabled = castView.busy
      || members.length >= (data.most_members || 12);
  }
}

function castCard(member) {
  const card = document.createElement("div");
  card.className = "cast-card" + (member.approved ? " approved" : "");
  const jobs = castJobsFor(member);
  const running = jobs.find((job) => job.state === "running");
  const drawing = jobs.length > 0;

  const frame = document.createElement("div");
  frame.className = `cast-picture ${member.kind}` + (drawing ? " drawing" : "");
  if (member.picture) {
    const shot = document.createElement("img");
    shot.src = member.picture;
    shot.alt = member.name;
    shot.title = "Open it full size";
    shot.addEventListener("click", () => window.open(member.picture, "_blank", "noopener"));
    frame.appendChild(shot);
  } else {
    const empty = document.createElement("span");
    empty.textContent = drawing ? "Drawing…" : "No picture yet";
    frame.appendChild(empty);
  }
  card.appendChild(frame);

  const status = document.createElement("div");
  status.className = "cast-state "
    + (member.approved ? "ok" : member.file ? "waiting" : "none");
  status.textContent = running
    ? `${running.direction ? "Changing" : "Drawing"} the picture… ${fmt(running.elapsed)}`
    : drawing ? "Waiting in the queue"
      : member.approved ? "✓ Approved"
        : member.file ? "Waiting for your approval" : "No picture yet";
  card.appendChild(status);

  const row = document.createElement("div");
  row.className = "cast-row";
  const name = document.createElement("input");
  name.type = "text";
  name.maxLength = 60;
  name.value = member.name;
  name.title = "Its name, as the scenes are told it: “Maria”, “the farmhouse”";
  name.addEventListener("change", () => {
    if (!name.value.trim()) { name.value = member.name; return; }
    castDo("Renaming", () => call("PUT", castMemberPath(member), { name: name.value }));
  });
  name.addEventListener("blur", () => { if (castView.stale) setTimeout(drawCast, 0); });
  const kind = document.createElement("select");
  for (const [value, label] of Object.entries(CAST_KINDS)) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    kind.appendChild(option);
  }
  kind.value = member.kind;
  kind.addEventListener("change", () =>
    castDo("Saving", () => call("PUT", castMemberPath(member), { kind: kind.value })));
  row.append(name, kind);
  card.appendChild(row);

  const look = document.createElement("textarea");
  look.rows = 3;
  look.maxLength = 700;
  look.value = member.description || "";
  look.placeholder = CAST_HINTS[member.kind] || CAST_HINTS.thing;
  look.title = "The picture is drawn from this, in this video's style. Changing "
    + "it does not change the picture until you draw it again.";
  look.addEventListener("change", () => castDo("Saving the description",
    () => call("PUT", castMemberPath(member), { description: look.value })));
  look.addEventListener("blur", () => { if (castView.stale) setTimeout(drawCast, 0); });
  card.appendChild(look);

  const where = document.createElement("div");
  where.className = "cast-scenes";
  const scenes = member.scenes || [];
  where.textContent = scenes.length
    ? `In scene${scenes.length === 1 ? "" : "s"} ${castRuns(scenes.map((at) => at + 1))}`
    : "In no scene yet — add it from a scene's panel, under “In this picture”";
  card.appendChild(where);

  const actions = document.createElement("div");
  actions.className = "cast-actions";
  const drawIt = button(member.file ? "Draw again" : "Draw",
    member.file ? "small" : "small primary", () => castQueue(member, ""));
  drawIt.disabled = drawing || castView.busy || !look.value.trim();
  drawIt.title = !look.value.trim()
    ? "Say what it looks like first: the picture is drawn from that."
    : "A new picture from the description, in this video's style. The one it "
      + "has now is kept below, to go back to.";
  const change = button("Change…", "small", () => {
    castView.changing = castView.changing === member.id ? "" : member.id;
    drawCast();
  });
  change.disabled = drawing || castView.busy || !member.file;
  change.title = "Change one thing in this picture by saying what: “make her hair "
    + "grey”, “give him glasses”. Everything else stays as it is.";
  const own = button("Upload…", "small", () => castUpload(member));
  own.disabled = castView.busy;
  own.title = "Use a picture of your own: a photo of the actor, a drawing, a place "
    + "you know.";
  actions.append(drawIt, change, own);
  card.appendChild(actions);

  if (castView.changing === member.id) {
    const box = document.createElement("div");
    box.className = "cast-change";
    const what = document.createElement("input");
    what.type = "text";
    what.maxLength = 400;
    what.placeholder = "What to change, e.g. make her hair grey";
    const go = button("Change it", "small primary", () => {
      const text = what.value.trim();
      if (!text) return;
      castView.changing = "";
      castQueue(member, text);
    });
    what.addEventListener("keydown", (event) => {
      if (event.key === "Enter") go.click();
      if (event.key === "Escape") { event.stopPropagation(); castView.changing = ""; drawCast(); }
    });
    box.append(what, go);
    card.appendChild(box);
    setTimeout(() => what.focus(), 0);
  }

  const verdict = document.createElement("div");
  verdict.className = "cast-actions";
  const approve = button(member.approved ? "Take back the approval" : "Approve",
    member.approved ? "small" : "small primary", () =>
      castDo(member.approved ? `Taking back ${member.name}` : `Approving ${member.name}`,
        () => call("PUT", castMemberPath(member, "/approval"),
          { approved: !member.approved })));
  approve.disabled = !member.file || drawing || castView.busy;
  approve.title = member.file
    ? "Every scene that shows it is drawn with this picture."
    : "Draw or upload a picture first.";
  const armed = castView.armed === `remove:${member.id}`;
  const remove = button(armed ? "Click again to remove" : "Remove", "small danger", () =>
    castArmed(`remove:${member.id}`, () => castDo(`Removing ${member.name}`, async () => {
      await call("DELETE", castMemberPath(member));
      return `${member.name} is no longer in the cast, or in any scene.`;
    })));
  remove.disabled = castView.busy || drawing;
  remove.title = "Out of the cast and out of every scene. Its pictures stay on disk.";
  verdict.append(approve, remove);
  card.appendChild(verdict);

  const earlier = member.earlier || [];
  if (earlier.length) {
    const strip = document.createElement("div");
    strip.className = "cast-earlier";
    const label = document.createElement("span");
    label.textContent = "Earlier";
    strip.appendChild(label);
    for (const one of earlier) {
      const shot = document.createElement("img");
      shot.src = one.picture;
      shot.alt = "An earlier picture";
      shot.loading = "lazy";
      shot.title = "Use this picture again (it then needs approving again)";
      shot.addEventListener("click", () => {
        if (castView.busy || drawing) return;
        castDo("Putting it back", () =>
          call("PUT", castMemberPath(member, "/picture"), { file: one.file }));
      });
      strip.appendChild(shot);
    }
    card.appendChild(strip);
  }
  return card;
}

/* ---------- a scene's panel ---------- */

/** "In this picture": who of the cast a scene shows, in the order its picture
    is drawn with them, and a way to add or take one off. */
function castBox(scene, prompt) {
  const box = inspectorGroup("In this picture");
  box.classList.add("cast-in-picture");
  const inside = document.createElement("div");
  inside.className = "cast-in-picture-body";
  box.appendChild(inside);
  const fill = () => {
    inside.innerHTML = "";
    castBoxFill(inside, scene, prompt);
  };
  fill();
  if (prompt) {
    // Who the prompt names changes as it is typed.
    prompt.addEventListener("input", fill);
    castMentions(prompt);
  }
  // ``savePromptEdit`` (editor.js): the server put a newly named member in
  // the picture, and the scene it answered with says so.
  box.castRedraw = fill;
  return box;
}

function castChip(member, extra) {
  const chip = document.createElement("span");
  chip.className = "cast-chip" + (member.approved ? " approved" : "")
    + (extra ? ` ${extra}` : "");
  if (member.picture) {
    const face = document.createElement("img");
    face.src = member.picture;
    face.alt = "";
    chip.appendChild(face);
  }
  chip.appendChild(document.createTextNode(member.name));
  return chip;
}

function castChipButton(text, title, onClick) {
  const one = document.createElement("button");
  one.className = "cast-chip-off";
  one.textContent = text;
  one.title = title;
  one.addEventListener("click", onClick);
  return one;
}

/** Puts "@id" in the prompt where the cursor was, and leaves it selected so
    it is seen. The prompt saves itself (``trackPromptEdits``). */
function castInsert(prompt, member) {
  const text = prompt.value;
  const touched = prompt.dataset.castTouched === "1";
  const at = touched ? prompt.selectionStart : text.length;
  const end = touched ? prompt.selectionEnd : text.length;
  const before = text.slice(0, at);
  const after = text.slice(end);
  const word = `@${member.id}`;
  const lead = before && !/\s$/.test(before) ? " " : "";
  const trail = after && !/^[\s,.;:!?)']/.test(after) ? " " : "";
  prompt.value = before + lead + word + trail + after;
  prompt.focus();
  const start = before.length + lead.length;
  prompt.setSelectionRange(start, start + word.length);
  prompt.dataset.castTouched = "1";
  prompt.dispatchEvent(new Event("input", { bubbles: true }));
}

function castBoxFill(box, scene, prompt) {
  const data = castData();
  const members = data.members || [];
  const byId = Object.fromEntries(members.map((member) => [member.id, member]));
  const ids = (scene.cast || []).filter((id) => byId[id]);
  const most = data.most_per_scene || 3;
  const named = castNamed(prompt ? prompt.value : scene.keyword, byId);

  const chips = document.createElement("div");
  chips.className = "cast-chips";
  for (const id of ids) {
    const member = byId[id];
    const isNamed = named.includes(id);
    const chip = castChip(member, isNamed ? "" : "unnamed");
    chip.title = isNamed
      ? `The prompt names ${member.name} (@${id}); the picture is drawn with `
        + "its picture."
      : `Drawn with ${member.name}'s picture, but the prompt does not name it `
        + `(@${id}), so it has to describe it in its own words.`;
    if (!isNamed && prompt) {
      chip.appendChild(castChipButton("@",
        `Name ${member.name} in the prompt: puts @${id} where the cursor is, so `
        + "the prompt says what it does and need not say what it looks like",
        () => castInsert(prompt, member)));
    }
    chip.appendChild(castChipButton("×", `${member.name} is not in this picture`,
      () => castSetScene(scene, ids.filter((one) => one !== id))));
    chips.appendChild(chip);
  }
  // Named in the prompt, but its picture does not go with this one: the
  // image model is told what it looks like in the cast's words instead.
  for (const id of named.filter((one) => !ids.includes(one))) {
    const member = byId[id];
    const chip = castChip(member, "in-words");
    chip.title = `The prompt names ${member.name}, and its picture does not go `
      + "with this one: it is described in the cast's words instead.";
    if (ids.length < most) {
      chip.appendChild(castChipButton("+",
        `Draw this picture with ${member.name}'s picture`,
        () => castSetScene(scene, [...ids, id])));
    }
    chips.appendChild(chip);
  }
  if (!ids.length && !named.length) {
    const none = document.createElement("span");
    none.className = "hint";
    none.textContent = members.length ? "Nobody from the cast." : "This video has no cast yet.";
    chips.appendChild(none);
  }
  box.appendChild(chips);

  const others = members.filter((member) => !ids.includes(member.id));
  if (others.length && ids.length < most) {
    const pick = document.createElement("select");
    const first = document.createElement("option");
    first.value = "";
    first.textContent = "+ Add from the cast…";
    pick.appendChild(first);
    for (const member of others) {
      const option = document.createElement("option");
      option.value = member.id;
      option.textContent = `${member.name} (${CAST_KINDS[member.kind].toLowerCase()})`;
      pick.appendChild(option);
    }
    pick.addEventListener("change", () => {
      if (pick.value) castSetScene(scene, [...ids, pick.value]);
    });
    box.appendChild(pick);
  } else if (ids.length >= most) {
    const full = document.createElement("p");
    full.className = "hint";
    full.textContent = `${most} is the most one picture is drawn with.`;
    box.appendChild(full);
  }

  if (ids.length) {
    const how = document.createElement("p");
    how.className = "hint";
    const waiting = ids.filter((id) => !byId[id].approved).map((id) => byId[id].name);
    how.textContent = waiting.length
      ? `Drawn once ${castNames(waiting)} ${waiting.length === 1 ? "is" : "are"} approved.`
      : "Drawn with their pictures, so they look the same as in every other scene.";
    box.appendChild(how);
  }
  if (members.length && prompt) {
    const tip = document.createElement("p");
    tip.className = "hint";
    tip.textContent = "Type @ in the prompt to name someone from the cast: the "
      + "prompt then says what they do, and the cast says what they look like.";
    box.appendChild(tip);
  }
  const open = button("Open the cast…", "small", openCast);
  box.appendChild(open);
}

/* ---------- "@" in a prompt ---------- */

/** Offers the cast under a prompt while an "@word" is being typed in it. */
function castMentions(prompt) {
  const list = document.createElement("div");
  list.className = "cast-suggest";
  list.hidden = true;
  prompt.insertAdjacentElement("afterend", list);
  let shown = [];
  let chosen = 0;

  const typed = () => {
    const before = prompt.value.slice(0, prompt.selectionStart);
    const hit = /(^|[^\w@])@([a-z0-9-]*)$/i.exec(before);
    return hit ? hit[2].toLowerCase() : null;
  };
  const close = () => { list.hidden = true; shown = []; };
  const pick = (member) => {
    const at = prompt.selectionStart;
    const before = prompt.value.slice(0, at);
    const start = before.lastIndexOf("@");
    const after = prompt.value.slice(at);
    const trail = after && !/^[\s,.;:!?)']/.test(after) ? " " : "";
    prompt.value = `${before.slice(0, start)}@${member.id}${trail}${after}`;
    const caret = start + member.id.length + 1 + trail.length;
    prompt.setSelectionRange(caret, caret);
    close();
    prompt.dispatchEvent(new Event("input", { bubbles: true }));
  };
  const draw = () => {
    const word = typed();
    const members = castData().members || [];
    shown = word === null ? [] : members.filter((member) =>
      member.id.startsWith(word) || member.name.toLowerCase().includes(word)).slice(0, 8);
    list.hidden = !shown.length;
    list.innerHTML = "";
    chosen = Math.min(chosen, Math.max(shown.length - 1, 0));
    shown.forEach((member, at) => {
      const row = document.createElement("div");
      row.className = "cast-suggest-row" + (at === chosen ? " chosen" : "");
      if (member.picture) {
        const face = document.createElement("img");
        face.src = member.picture;
        face.alt = "";
        row.appendChild(face);
      }
      const name = document.createElement("span");
      name.textContent = member.name;
      const id = document.createElement("code");
      id.textContent = `@${member.id}`;
      row.append(name, id);
      // mousedown, not click: the prompt must not lose the cursor first.
      row.addEventListener("mousedown", (event) => { event.preventDefault(); pick(member); });
      list.appendChild(row);
    });
  };
  prompt.addEventListener("focus", () => { prompt.dataset.castTouched = "1"; });
  prompt.addEventListener("input", draw);
  prompt.addEventListener("click", draw);
  prompt.addEventListener("blur", close);
  prompt.addEventListener("keydown", (event) => {
    if (list.hidden || !shown.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      chosen = (chosen + (event.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length;
      draw();
    } else if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      event.stopPropagation();
      pick(shown[chosen]);
    } else if (event.key === "Escape") {
      event.stopPropagation();
      close();
    }
  });
}

function castSetScene(scene, ids) {
  return run("Saving who is in this picture", async () => {
    await call("PUT", `${scenePath(scene.index)}/cast`, { cast: ids });
  });
}

/* ---------- the banner over the timeline ---------- */

/** What the "draw the pictures" banner says about the cast, or null when
    there is nothing to wait for. */
function castGate() {
  const data = castData();
  const members = data.members || [];
  const waiting = members.filter((member) => !member.approved);
  if (!castOffered() || !waiting.length) return null;
  const drawing = (state.queue.jobs || []).some(
    (job) => (job.kind === "cast" || job.kind === "cast_find") && castActive(job));
  return {
    count: `First, the cast: ${members.length - waiting.length} of ${members.length} approved`,
    note: `${castNames(members.map((member) => member.name))} come back in several `
      + "scenes. Each gets a picture of its own: look at each one, draw it again "
      + "or change it until it is right, and approve it. Then draw the pictures "
      + "— every scene that shows them is drawn with those pictures, so they "
      + "look the same each time."
      + (drawing ? " Pictures of the cast are being drawn now." : ""),
  };
}

/** Wiring that needs the page: called once by editor.js. */
function setUpCast() {
  castEl("cast-close").addEventListener("click", closeCast);
  castEl("cast-find").addEventListener("click", castFind);
  castEl("cast-name").addEventListener("click", castNameInPrompts);
  castEl("cast-check").addEventListener("click", castCheck);
  castEl("cast-draw-all").addEventListener("click", castDrawAll);
  for (const kind of Object.keys(CAST_KINDS)) {
    castEl(`cast-add-${kind}`).addEventListener("click", () => castAdd(kind));
  }
  castEl("cast-modal").addEventListener("click", (event) => {
    if (event.target === castEl("cast-modal")) closeCast();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !castEl("cast-modal").hidden) closeCast();
  });
}
