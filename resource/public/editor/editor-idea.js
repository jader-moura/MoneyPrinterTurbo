"use strict";

/* ---------- a video planned in Video Idea Lab ----------

   Video Idea Lab (a page on claude.ai) exports everything it planned for a
   video as one JSON package: subject, script, scene plan, YouTube title,
   description and tags, thumbnail words. It cannot reach this app, so the
   package arrives as text: copied there, or as a .idea.json file.

     - the new-video form: "Import from Idea Lab" opens the Ideas window,
       the list of every package that has reached this computer, filtered
       by channel. A package can also be pasted (Ctrl+V) or chosen as a
       file there. The server reads the package and
       says what the form is filled with; every field stays editable. The
       package itself goes along when the video is created, so the video
       knows which idea it is.
     - the YouTube panel: says which idea the video is, offers the other
       titles the package came with, reminds of the thumbnail words, and
       copies the result Video Idea Lab will read.

   Loaded after editor.js: it uses `call`, `el`, `ui`, `fresh`, `state`,
   `load`, `fillNewVideo` and `closeNewVideo`. editor.js calls
   `drawPublishIdea` and `forgetIdea`, both only once the page is loaded. */

const ideaUi = {
  bring: el("idea-import"), fileOpen: el("ideas-file-open"), file: el("idea-file"),
  modal: el("ideas-modal"), channel: el("ideas-channel"), search: el("ideas-search"),
  hideMade: el("ideas-hide-made"), list: el("ideas-list"), where: el("ideas-where"),
  paste: el("ideas-paste"), listNote: el("ideas-note"), close: el("ideas-close"),
  note: el("idea-note"), open: el("idea-open"), forget: el("idea-forget"),
  about: el("publish-idea"), options: el("publish-title-options"),
  resultRow: el("idea-result-row"), result: el("idea-result"),
  resultNote: el("idea-result-note"),
};

/** The video already made from the package just imported, if there is one. */
let ideaExisting = "";

function ideaSay(text, kind) {
  ideaUi.note.className = kind ? `hint ${kind}` : "hint";
  ideaUi.note.textContent = text || "";
}

/** Whether a text is worth sending to the server as a package. The server
    decides for good; this only tells the clipboard's ordinary contents (a
    link, a sentence) from a package, to go on to the file instead. */
function looksLikeIdea(text) {
  try {
    const parsed = JSON.parse(text);
    return Boolean(parsed) && parsed.kind === "video-idea-lab.package";
  } catch {
    return false;
  }
}

/** Fill the form from a package's text. Whether it did. */
async function importIdea(text) {
  if (!fresh.form) {
    ideaSay("The form is still loading; try again in a moment.", "warn");
    return false;
  }
  ideaSay("Reading the package…", "pending");
  let data;
  try {
    data = await call("POST", "/idea-package", { text });
  } catch (error) {
    ideaSay(String(error.message || error), "warn");
    return false;
  }
  const values = data.values || {};
  fresh.idea = text;
  ui.newSubject.value = values.video_subject || "";
  ui.newScript.value = values.video_script || "";
  // The scene plan goes in the box it is pasted in by hand, as its text.
  fresh.values.scene_plan = values.scene_plan || "";
  if (values.video_language) fresh.values.video_language = values.video_language;
  if (values.video_aspect) {
    fresh.values.video_aspect = values.video_aspect;
    fresh.aspectTouched = true;
  }
  fillNewVideo();
  // The plan sits under "More script settings": open, so it is seen.
  if (values.scene_plan) ui.newScriptMore.open = true;
  const channel = el("new-channel");
  if (values.youtube_channel_id
      && [...channel.options].some((option) => option.value === values.youtube_channel_id)) {
    channel.value = values.youtube_channel_id;
  }

  const made = (data.existing || [])[0];
  ideaExisting = made ? made.task_id : "";
  ideaUi.open.hidden = !made;
  ideaUi.forget.hidden = false;
  ideaSay(data.summary + (made
    ? " You already made a video from this idea in this language: open it, "
      + "or carry on here to make another."
    : ""), made ? "warn" : "");
  return true;
}

/** Drop the tie to the idea. The form keeps what was filled in. */
function forgetIdea(quietly) {
  fresh.idea = "";
  ideaExisting = "";
  ideaUi.open.hidden = true;
  ideaUi.forget.hidden = true;
  ideaSay(quietly ? "" : "Unlinked: the new video will not be tied to the idea.");
}

/* ---------- the Ideas window ----------

   "Import from Idea Lab" opens the list of ideas that have reached this
   computer: the .idea.json files Video Idea Lab downloaded (the server looks
   in the download folder each time the window opens) and every package
   pasted or chosen here. Choosing one fills the form. */

const ideas = { rows: [], channels: [], folder: "" };
const IDEAS_CHANNEL_KEY = "editor.ideas.channel";

function ideasSay(text, kind) {
  ideaUi.listNote.className = kind ? `hint ${kind}` : "hint";
  ideaUi.listNote.textContent = text || "";
}

function ideasShown() {
  const channel = ideaUi.channel.value;
  const words = ideaUi.search.value.trim().toLowerCase();
  const hideMade = ideaUi.hideMade.checked;
  return ideas.rows.filter((row) => (!channel || row.channel === channel)
    && (!words || `${row.title} ${row.channel}`.toLowerCase().includes(words))
    && (!hideMade || !(row.made || []).length));
}

function ideaCard(row) {
  const card = document.createElement("div");
  card.className = "idea-card";
  card.title = "Fill the new-video form from this idea";

  const what = document.createElement("div");
  what.className = "what";
  const title = document.createElement("b");
  title.textContent = row.title || row.id;
  const meta = document.createElement("span");
  const missing = [];
  if (!row.has_script) missing.push("no script");
  if (!row.has_plan) missing.push("no scene plan");
  meta.textContent = [
    row.channel, row.language,
    row.format === "short" ? "Short" : row.format === "long" ? "Long" : "",
    row.minutes ? `${row.minutes} min` : "", row.status,
    row.exported_at ? `exported ${row.exported_at.slice(0, 10)}` : "",
    ...missing,
  ].filter(Boolean).join(" · ");
  what.append(title, meta);
  card.appendChild(what);

  const made = (row.made || []).length;
  if (made) {
    const tag = document.createElement("span");
    tag.className = "made";
    tag.textContent = made === 1 ? "already made" : `made ${made} times`;
    card.appendChild(tag);
  }

  const remove = document.createElement("button");
  remove.className = "btn small";
  remove.textContent = "Remove";
  remove.title = "Takes it off this list. Videos made from it keep their link "
    + "to the idea. If its file is still in the download folder it comes back.";
  remove.addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      ideasTake(await call("DELETE", `/ideas/${encodeURIComponent(row.key)}`));
    } catch (error) {
      ideasSay(String(error.message || error), "warn");
    }
  });
  card.appendChild(remove);

  card.addEventListener("click", async () => {
    ideasSay("Reading the package…", "pending");
    try {
      const data = await call("GET", `/ideas/${encodeURIComponent(row.key)}`);
      await ideasUse(data.text);
    } catch (error) {
      ideasSay(String(error.message || error), "warn");
    }
  });
  return card;
}

function drawIdeas() {
  const shown = ideasShown();
  ideaUi.list.innerHTML = "";
  for (const row of shown) ideaUi.list.appendChild(ideaCard(row));
  if (!shown.length) {
    const empty = document.createElement("p");
    empty.className = "hint";
    empty.textContent = ideas.rows.length
      ? "No idea matches the channel and search above."
      : "No ideas yet. In Video Idea Lab, download an idea's package (its "
        + ".idea.json file) and it appears here; or copy it there and press "
        + "“Paste the one I copied”.";
    ideaUi.list.appendChild(empty);
  }
  ideaUi.where.textContent = `${ideas.rows.length} idea`
    + `${ideas.rows.length === 1 ? "" : "s"}. New .idea.json files are picked `
    + `up from ${ideas.folder} each time this window opens.`;
}

function ideasTake(data) {
  ideas.rows = data.ideas || [];
  ideas.channels = data.channels || [];
  ideas.folder = data.folder || "";
  const wanted = ideaUi.channel.value || localStorage.getItem(IDEAS_CHANNEL_KEY) || "";
  ideaUi.channel.innerHTML = "";
  ideaUi.channel.appendChild(option("", "All channels"));
  for (const name of ideas.channels) ideaUi.channel.appendChild(option(name, name));
  ideaUi.channel.value = ideas.channels.includes(wanted) ? wanted : "";
  drawIdeas();
}

async function openIdeas() {
  ideaUi.modal.hidden = false;
  ideasSay("");
  ideaUi.list.innerHTML = "";
  ideaUi.where.textContent = "Looking for ideas…";
  try {
    ideasTake(await call("GET", "/ideas"));
  } catch (error) {
    ideaUi.where.textContent = "";
    ideasSay(String(error.message || error), "warn");
  }
}

function closeIdeas() {
  ideaUi.modal.hidden = true;
}

/** Fill the form from a package and close the window; on a package that
    cannot be used, the window stays and says why. */
async function ideasUse(text) {
  if (await importIdea(text)) {
    closeIdeas();
  } else {
    ideasSay(ideaUi.note.textContent, "warn");
    ideaSay("");
  }
}

ideaUi.bring.addEventListener("click", openIdeas);
ideaUi.close.addEventListener("click", closeIdeas);
ideaUi.modal.addEventListener("mousedown", (event) => {
  if (event.target === ideaUi.modal) closeIdeas();
});
// Before editor.js's own Escape, which would close the form underneath.
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || ideaUi.modal.hidden) return;
  event.stopImmediatePropagation();
  event.preventDefault();
  closeIdeas();
}, true);

ideaUi.channel.addEventListener("change", () => {
  localStorage.setItem(IDEAS_CHANNEL_KEY, ideaUi.channel.value);
  drawIdeas();
});
ideaUi.search.addEventListener("input", drawIdeas);
ideaUi.hideMade.addEventListener("change", drawIdeas);

ideaUi.paste.addEventListener("click", async () => {
  let text = "";
  let readable = true;
  try {
    text = await navigator.clipboard.readText();
  } catch {
    // The browser did not allow it, or this page is not one it lets read
    // the clipboard (it has to be opened as localhost or 127.0.0.1).
    readable = false;
  }
  if (looksLikeIdea(text)) {
    ideasUse(text);
  } else if (!readable) {
    ideasSay("The browser did not let this page read the clipboard. Press "
      + "Ctrl+V here instead.", "warn");
  } else {
    ideasSay("The clipboard does not hold a package. In Video Idea Lab, press "
      + "“Copy everything for my video app” first.", "warn");
  }
});

/* Ctrl+V anywhere in the new-video window or this one: a package is imported
   instead of being pasted into whichever box has the cursor. Anything else is
   pasted as usual. */
document.addEventListener("paste", (event) => {
  if (ui.newModal.hidden) return;
  const text = (event.clipboardData && event.clipboardData.getData("text")) || "";
  if (!looksLikeIdea(text)) return;
  event.preventDefault();
  ideasUse(text);
});

ideaUi.fileOpen.addEventListener("click", () => ideaUi.file.click());

ideaUi.file.addEventListener("change", async () => {
  const file = ideaUi.file.files[0];
  ideaUi.file.value = "";  // the same file can be chosen again
  if (!file) return;
  try {
    ideasUse(await file.text());
  } catch (error) {
    ideasSay(`That file could not be read: ${error.message || error}`, "warn");
  }
});

ideaUi.open.addEventListener("click", () => {
  const task = ideaExisting;
  if (!task) return;
  forgetIdea(true);
  closeNewVideo();
  load(task);
});

ideaUi.forget.addEventListener("click", () => forgetIdea(false));

/* ---------- the YouTube panel ---------- */

/** Called by editor.js whenever the panel is filled. */
function drawPublishIdea(data) {
  const idea = data && data.idea;
  ideaUi.about.hidden = !idea;
  ideaUi.options.hidden = true;
  ideaUi.options.innerHTML = "";
  ideaUi.resultRow.hidden = !idea;
  ideaUi.resultNote.textContent = "";
  if (!idea) return;

  const who = [idea.channel, idea.language].filter(Boolean).join(", ");
  let text = `From Video Idea Lab: ${idea.title || idea.id}` + (who ? ` (${who})` : "")
    + ". The title, description and tags below started from it.";
  if ((idea.thumbnail_lines || []).length) {
    text += ` Thumbnail words: ${idea.thumbnail_lines.join(" / ")}.`;
  }
  ideaUi.about.textContent = text;

  const others = idea.title_options || [];
  if (others.length) {
    ideaUi.options.hidden = false;
    const label = document.createElement("span");
    label.className = "hint";
    label.textContent = "Other titles from the idea — click one to use it:";
    ideaUi.options.appendChild(label);
    for (const option of others) {
      const pick = document.createElement("button");
      pick.className = "btn small";
      pick.textContent = option;
      pick.addEventListener("click", () => {
        ui.publishTitle.value = option;
        drawPublishCounts();
      });
      ideaUi.options.appendChild(pick);
    }
  }
}

ideaUi.result.addEventListener("click", async () => {
  ideaUi.resultNote.className = "hint pending";
  ideaUi.resultNote.textContent = "Reading…";
  try {
    const result = await call("GET",
      `/tasks/${encodeURIComponent(state.taskId)}/idea/result`);
    const text = JSON.stringify(result, null, 2);
    let copied = true;
    try { await navigator.clipboard.writeText(text); } catch { copied = false; }
    ideaUi.resultNote.className = "hint";
    ideaUi.resultNote.textContent = (copied ? "Copied" : "Saved as idea-result.json "
      + "in the video's folder (the browser would not let it be copied)")
      + (result.youtube ? ": rendered and sent to YouTube." : ": rendered, not sent yet.");
  } catch (error) {
    ideaUi.resultNote.className = "hint warn";
    ideaUi.resultNote.textContent = String(error.message || error);
  }
});
