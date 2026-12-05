"use strict";

/* ---------- several scenes at once, copy and paste, the right-click menu ----------

   One scene could be selected, and every edit was to that one. Here several
   are chosen the way they are everywhere: Ctrl+click adds or removes one,
   Shift+click takes everything up to it, Ctrl+A takes all, Escape lets go.
   Delete, Duplicate, dragging to another place, and Ctrl+C / Ctrl+V then act
   on all of them, and each is one step to undo.

   `state.selected` stays the scene the right-hand panel is about. The chosen
   ones are kept by id in `state.picked`, since a scene's number changes as
   soon as another is moved or deleted.

   The same keys copy a piece of the direction when one is open in the panel,
   and paste it at the playhead. Right-click on a scene, a narration line or
   a piece of direction offers what can be done to it.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/** The numbers of the chosen scenes, in timeline order. With nothing chosen
    by hand it is the selected scene alone. */
function pickedIndexes() {
  const picked = state.picked || new Set();
  const found = [];
  state.scenes.forEach((scene, index) => { if (picked.has(scene.id)) found.push(index); });
  if (found.length) return found;
  return state.selected >= 0 && state.selected < state.scenes.length ? [state.selected] : [];
}

function pickedIds() {
  return pickedIndexes().map((index) => state.scenes[index].id);
}

function clearPicked() {
  state.picked = new Set();
  markPicked();
}

/** Show which scenes are chosen. Only a class: the clips are not rebuilt. */
function markPicked() {
  const picked = state.picked || new Set();
  const several = picked.size > 1;
  for (const node of ui.videoTrack.querySelectorAll(".clip[data-index]")) {
    const scene = state.scenes[Number(node.dataset.index)];
    node.classList.toggle("picked", several && !!scene && picked.has(scene.id));
  }
  if (ui.deleteScene) {
    const count = pickedIndexes().length;
    ui.deleteScene.textContent = count > 1 ? `Delete ${count}` : "Delete";
    ui.duplicate.textContent = count > 1 ? `Duplicate ${count}` : "Duplicate";
  }
}

/** A press on a clip. Returns true when it only changed what is chosen
    (Ctrl or Shift held), so the press does not also start a drag. */
function pickClip(event, index) {
  const scene = state.scenes[index];
  if (!scene) return false;
  if (!state.picked) state.picked = new Set();
  const picked = state.picked;
  if (event.ctrlKey || event.metaKey) {
    // The scene already selected is part of what is chosen from here on.
    const current = state.scenes[state.selected];
    if (!picked.size && current) picked.add(current.id);
    if (picked.has(scene.id) && picked.size > 1) picked.delete(scene.id);
    else picked.add(scene.id);
    if (!picked.has((state.scenes[state.selected] || {}).id)) {
      state.selected = pickedIndexes()[0];
    }
    selectionChanged();
    return true;
  }
  if (event.shiftKey && state.selected >= 0) {
    const from = Math.min(state.selected, index);
    const to = Math.max(state.selected, index);
    picked.clear();
    for (let at = from; at <= to; at += 1) picked.add(state.scenes[at].id);
    selectionChanged();
    return true;
  }
  // A plain press on one of several chosen keeps them, so they can be
  // dragged together; on any other scene it lets go of them.
  if (!(picked.size > 1 && picked.has(scene.id))) picked.clear();
  return false;
}

/** The panel and the marks follow what is chosen. */
function selectionChanged() {
  savePromptEdit();
  state.adding = false;
  state.line = -1;
  state.card = null;
  state.dirItem = null;
  markLine();
  drawInspector();
  markSelection();
  drawEditBar();
}

function selectAllScenes() {
  // With a narration line in the panel, "all" is all the lines.
  if (state.line >= 0 && selectAllLines()) return;
  if (!state.scenes.length) return;
  state.picked = new Set(state.scenes.map((scene) => scene.id));
  if (state.selected < 0) state.selected = 0;
  selectionChanged();
}

/** The order of the scenes after the dragged one is dropped at `target`.
    With several chosen and the dragged one among them, they move together
    and keep their order. Also sets which scene is selected afterwards. */
function movedOrder(index, target) {
  const order = state.scenes.map((_, at) => at);
  const block = pickedIndexes();
  if (block.length < 2 || !block.includes(index)) {
    order.splice(target, 0, order.splice(index, 1)[0]);
    state.selected = target;
    return order;
  }
  const rest = order.filter((at) => !block.includes(at));
  // Dropped to the right, a scene lands after the one it was dropped on,
  // as a single scene does.
  const before = rest.filter((at) => (target > block[0] ? at <= target : at < target)).length;
  state.selected = before + block.indexOf(index);
  return [...rest.slice(0, before), ...block, ...rest.slice(before)];
}

function scenesPath(what) {
  return `/tasks/${encodeURIComponent(state.taskId)}/scenes/${what}`;
}

/** Delete the chosen scenes when there are several. Returns false with one
    or none, which the single-scene delete handles. */
function deletePicked() {
  const ids = pickedIds();
  if (ids.length < 2 || !canEdit()) return false;
  if (ids.length >= state.scenes.length) {
    say("A video needs at least one scene.", "warn");
    return true;
  }
  const first = pickedIndexes()[0];
  run(`Deleting ${ids.length} scenes`, async () => {
    await call("POST", scenesPath("delete"), { ids });
    state.picked = new Set();
    state.selected = Math.max(0, first - 1);
  });
  return true;
}

/** Copy the chosen scenes right after the last of them, when several. */
function duplicatePicked() {
  const ids = pickedIds();
  if (ids.length < 2 || !canEdit()) return false;
  run(`Duplicating ${ids.length} scenes`, () => call("POST", scenesPath("copy"), { ids }));
  return true;
}

/** Ctrl+C: remember the chosen scenes, or the piece of direction that is
    open. Returns false when there is nothing of the timeline to copy, so the
    browser copies selected text as usual. */
function copyPicked() {
  if (String(window.getSelection ? window.getSelection() : "").length) return false;
  if (state.dirItem && !state.dirItem.fresh) {
    const item = directionItem(state.dirItem.id) || state.dirItem;
    state.clipboard = { direction: { ...item } };
    say(`Copied the ${DIRECTION_KINDS[item.kind].name.toLowerCase()}. `
      + "Ctrl+V puts a copy at the playhead.");
    return true;
  }
  const ids = pickedIds();
  if (!ids.length) return false;
  state.clipboard = { task: state.taskId, scenes: ids };
  say(ids.length > 1 ? `Copied ${ids.length} scenes. Ctrl+V puts them after the selected scene.`
    : "Copied the scene. Ctrl+V puts it after the selected scene.");
  return true;
}

/** Ctrl+V: put what was copied back. Scenes go after the selected scene; a
    piece of direction goes at the playhead. */
function pasteCopied() {
  const copied = state.clipboard;
  if (!copied) return false;
  if (copied.direction) {
    const item = copied.direction;
    if (item.kind === "title") {
      say("A video has one title, so it cannot be pasted. Move the one it has.", "warn");
      return true;
    }
    const blocked = directionBlocked();
    if (blocked) { say(blocked, "warn"); return true; }
    const time = Number(Math.max(0, state.playhead).toFixed(3));
    const body = { kind: item.kind, time };
    if (item.end !== null && item.end !== undefined) {
      body.end = Number((time + (item.end - item.start)).toFixed(3));
    }
    for (const key of ["figure", "caption", "sound"]) {
      if (item[key] !== undefined) body[key] = item[key];
    }
    addDirectionItem(body);
    return true;
  }
  if (!canEdit()) return true;
  if (copied.task !== state.taskId) {
    say("Those scenes were copied from another video.", "warn");
    return true;
  }
  const ids = copied.scenes.filter((id) => state.scenes.some((scene) => scene.id === id));
  if (!ids.length) {
    say("The copied scenes are not on the timeline any more.", "warn");
    return true;
  }
  const anchor = state.scenes[Math.max(...pickedIndexes(), 0)];
  run(ids.length > 1 ? `Pasting ${ids.length} scenes` : "Pasting the scene",
    () => call("POST", scenesPath("copy"), { ids, after: anchor ? anchor.id : null }));
  return true;
}

/* ---------- the right-click menu ---------- */

function closeContextMenu() {
  ui.contextMenu.hidden = true;
}

/** Show `rows` (`[label, action, disabled?]`, or null for a line) at the pointer. */
function openContextMenu(event, title, rows) {
  const menu = ui.contextMenu;
  menu.innerHTML = "";
  const head = document.createElement("div");
  head.className = "dir-menu-head";
  head.textContent = title;
  menu.appendChild(head);
  for (const row of rows) {
    if (!row) {
      const line = document.createElement("div");
      line.className = "menu-line";
      menu.appendChild(line);
      continue;
    }
    const [label, action, disabled] = row;
    const item = document.createElement("button");
    item.className = "dir-menu-row";
    item.textContent = label;
    item.disabled = !!disabled;
    item.addEventListener("click", () => { closeContextMenu(); action(); });
    menu.appendChild(item);
  }
  menu.hidden = false;
  // Kept inside the window: the timeline is at its bottom edge.
  const box = menu.getBoundingClientRect();
  menu.style.left = Math.max(4, Math.min(event.clientX, window.innerWidth - box.width - 4)) + "px";
  menu.style.top = Math.max(4, Math.min(event.clientY, window.innerHeight - box.height - 4)) + "px";
}

function timelineContextMenu(event) {
  if (!state.taskId || !state.scenes.length) return;
  const clip = event.target.closest(".clip[data-index]");
  const piece = event.target.closest(".dir-item");
  const line = event.target.closest(".voice-bar.line");
  const copied = state.clipboard || {};
  if (clip) {
    event.preventDefault();
    const index = Number(clip.dataset.index);
    const scene = state.scenes[index];
    // Right-click on a scene outside what is chosen chooses that one.
    if (!(state.picked && state.picked.size > 1 && state.picked.has(scene.id))) {
      state.picked = new Set();
      state.selected = index;
      selectionChanged();
    }
    const count = pickedIndexes().length;
    const these = count > 1 ? `${count} scenes` : `Scene ${index + 1}`;
    openContextMenu(event, these, [
      ["Split at the playhead", splitAtPlayhead, count > 1],
      [count > 1 ? `Duplicate ${count}` : "Duplicate", duplicateSelected],
      ["Copy", copyPicked],
      ["Paste after it", pasteCopied, !copied.scenes],
      [count > 1 ? `Delete ${count}` : "Delete", deleteSelected, state.scenes.length <= count],
      null,
      ["Select all scenes", selectAllScenes],
    ]);
  } else if (piece) {
    event.preventDefault();
    const item = directionItem(piece.dataset.item);
    if (!item) return;
    openDirectionItem(item);
    openContextMenu(event, DIRECTION_KINDS[item.kind].name, [
      ["Change it…", () => openDirectionItem(item)],
      ["Copy", copyPicked, item.kind === "title"],
      ["Put it at the playhead",
        () => changeDirectionItem(item.id, { time: Number(state.playhead.toFixed(3)) }, "")],
      ["Delete", () => deleteDirectionItem(item.id)],
    ]);
  } else if (line) {
    event.preventDefault();
    const index = Number(line.dataset.line);
    const segment = ((state.data && state.data.narration_segments) || [])[index];
    if (!segment) return;
    const found = { ...segment, index };
    const open = () => {
      savePromptEdit();
      state.line = index;
      state.card = null;
      state.dirItem = null;
      state.adding = false;
      drawInspector();
      markLine();
    };
    const part = pickedVoicePart();
    openContextMenu(event, `Narration line ${index + 1}`, [
      ["Cut the voice at the playhead", cutVoiceAtPlayhead],
      ["Delete the chosen part of the voice", deleteVoicePart, !part],
      null,
      ["Play this line", () => playLine(found)],
      ["Select all lines", () => { open(); selectAllLines(); }],
      ["Pause after it…", open],
      ["Record it again…", open],
      ["Add a title card here", () => openCard(null, segment.start)],
      ["Edit the caption…", () => openCaption(index)],
    ]);
  } else if (event.target.closest("#audio-track")) {
    // The Voice track outside a line: the silence between two.
    event.preventDefault();
    const part = pickedVoicePart();
    openContextMenu(event, "Voice", [
      ["Cut the voice at the playhead", cutVoiceAtPlayhead],
      ["Delete the chosen part", deleteVoicePart, !part],
      ["Remove all cuts", removeVoiceCuts, !voiceCuts().length],
    ]);
  } else if (event.target.closest("#direction-lane")) {
    event.preventDefault();
    openContextMenu(event, "Direction", [
      // After this click is over: the menu it opens closes on a click elsewhere.
      ["Add at the playhead…", () => setTimeout(toggleDirectionMenu, 0)],
      ["Paste", pasteCopied, !copied.direction],
    ]);
  }
}

/** Called once by editor.js when its `ui` is ready. */
function initSelecting() {
  state.picked = new Set();
  state.clipboard = null;
  ui.scroll.addEventListener("contextmenu", timelineContextMenu);
  document.addEventListener("pointerdown", (event) => {
    if (!ui.contextMenu.hidden && !ui.contextMenu.contains(event.target)) closeContextMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeContextMenu();
  });
  window.addEventListener("blur", closeContextMenu);
}
