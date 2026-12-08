"use strict";

/* ---------- the same video again in another language ----------

   A finished video is most of the way to the same video in another language:
   the pictures stay, what is said and what is written changes. This panel
   does it in the order the work is done:

     1. the script, the titles and the YouTube text are translated by the
        model, and shown beside the original to be corrected;
     2. the translated script is recorded somewhere else and the recording is
        uploaded here;
     3. the video is made: a video of its own in "My videos", with each
        picture, title and card put on its own words in the new narration.

   The translation is kept with the video (by the server), so the panel can be
   closed between the steps and come back to days later. Translating and
   making take minutes and run on the server; the panel only watches.

   Loaded before editor.js and only declares functions, plus the listeners of
   its own panel (see editor-direction.js). */

const lang = {
  task: "",      // the video the panel was last filled for
  info: null,    // GET /languages
  code: "",      // the language being worked on
  draft: null,   // GET /languages/<code>
  timer: 0,
  made: null,    // what the last "make" answered: {task_id, name, notes}
};

const langEl = (id) => document.getElementById(id);

function langPath(rest) {
  return `/tasks/${encodeURIComponent(state.taskId)}/languages${rest || ""}`;
}

function langSay(message, kind) {
  const note = langEl("lang-note");
  note.textContent = message || "";
  note.className = "hint" + (kind ? " " + kind : "");
}

function langBusy() {
  return !!(lang.info && lang.info.job && lang.info.job.state === "running");
}

async function openLanguages() {
  langEl("languages-panel").hidden = false;
  if (lang.task !== state.taskId) {
    lang.task = state.taskId;
    lang.code = "";
    lang.draft = null;
    lang.made = null;
    // What is on the panel is another video's: take it off before asking.
    drawLanguageDraft();
  }
  langSay("");
  await loadLanguages();
}

function closeLanguages() {
  langEl("languages-panel").hidden = true;
  clearTimeout(lang.timer);
  lang.timer = 0;
}

async function loadLanguages() {
  try {
    lang.info = await call("GET", langPath());
  } catch (error) {
    langSay(String(error.message || error), "error");
    return;
  }
  if (!lang.code) {
    const job = lang.info.job;
    lang.code = (job && job.state === "running" && job.language)
      || (lang.info.versions[0] && lang.info.versions[0].language) || "";
  }
  drawLanguages();
  if (lang.code && !lang.draft) await loadLanguageDraft();
  if (langBusy()) watchLanguageJob();
}

/** The languages there are, the ones this video has, and where it came from. */
function drawLanguages() {
  const info = lang.info || { languages: [], versions: [] };
  const origin = langEl("lang-origin");
  origin.hidden = !info.of;
  origin.textContent = "";
  if (info.of) {
    origin.append(`This video is the ${info.of.name || info.of.language} version of another video. `);
    if (info.of.task_id) {
      const back = document.createElement("a");
      back.href = "#";
      back.textContent = "Open the original";
      back.addEventListener("click", (event) => {
        event.preventDefault();
        closeLanguages();
        load(info.of.task_id);
      });
      origin.append(back);
    }
  }

  const pick = langEl("lang-pick");
  if (pick.options.length !== info.languages.length + 1) {
    pick.innerHTML = "";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "Choose a language…";
    pick.appendChild(none);
    for (const one of info.languages) {
      const option = document.createElement("option");
      option.value = one.code;
      option.textContent = one.name;
      pick.appendChild(option);
    }
  }
  pick.value = lang.code;

  const chips = langEl("lang-versions");
  chips.innerHTML = "";
  for (const version of info.versions) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "lang-chip" + (version.language === lang.code ? " on" : "");
    chip.textContent = version.name;
    if (version.task_id) {
      const made = document.createElement("span");
      made.className = "made";
      made.textContent = "✓ made";
      chip.appendChild(made);
    }
    chip.title = version.task_id
      ? `The ${version.name} video has been made. Click to see its translation.`
      : `The ${version.name} translation is kept here. Click to go on with it.`;
    chip.addEventListener("click", () => chooseLanguage(version.language));
    chips.appendChild(chip);
  }
  drawLanguageJob();
}

async function chooseLanguage(code) {
  lang.code = code;
  lang.draft = null;
  lang.made = null;
  langSay("");
  drawLanguages();
  drawLanguageDraft();
  if (code) await loadLanguageDraft();
}

async function loadLanguageDraft() {
  const code = lang.code;
  try {
    const draft = await call("GET", langPath(`/${encodeURIComponent(code)}`));
    if (code !== lang.code) return;
    lang.draft = draft;
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
  drawLanguageDraft();
}

/** One row: the original on the left, its translation to correct on the
    right. A correction is saved when the box is left. */
function languageRow(kind, row) {
  const node = document.createElement("div");
  node.className = "lang-row";
  const from = document.createElement("div");
  from.className = "from";
  if (row.what) {
    const what = document.createElement("b");
    what.textContent = row.what;
    from.appendChild(what);
  }
  from.append(row.from);
  const side = document.createElement("div");
  const box = document.createElement("textarea");
  box.rows = Math.max(1, Math.min(8, Math.ceil(Math.max(row.from.length, row.to.length) / 46)
    + (row.from.match(/\n/g) || []).length));
  box.value = row.to;
  box.spellcheck = true;
  box.classList.toggle("missing", !row.to);
  side.appendChild(box);
  let count = null;
  if (row.most) {
    count = document.createElement("span");
    count.className = "count";
    side.appendChild(count);
  }
  const counted = () => {
    if (!count) return;
    count.textContent = `${box.value.trim().length} / ${row.most}`;
    count.classList.toggle("over", box.value.trim().length > row.most);
  };
  counted();
  box.addEventListener("input", counted);
  box.addEventListener("change", async () => {
    const to = box.value.trim();
    if (to === row.to) return;
    try {
      const draft = await call("PUT", langPath(`/${encodeURIComponent(lang.code)}`),
        { [kind]: [{ from: row.from, to }] });
      row.to = to;
      box.classList.toggle("missing", !to);
      // Only the numbers: redrawing the rows would take the box being typed in.
      if (lang.draft) {
        lang.draft.missing = draft.missing;
        lang.draft.script = draft.script;
      }
      drawLanguageSteps();
      langSay("Saved.");
    } catch (error) {
      langSay(String(error.message || error), "error");
    }
  });
  node.append(from, side);
  return node;
}

function drawLanguageDraft() {
  const draft = lang.draft;
  const box = langEl("lang-draft");
  const translated = !!draft && (draft.lines.some((row) => row.to)
    || draft.texts.some((row) => row.to));
  box.hidden = !translated;
  langEl("lang-translate").textContent = translated ? "Translate what is missing" : "Translate";
  if (!translated) {
    drawLanguageSteps();
    return;
  }
  const texts = langEl("lang-texts");
  const lines = langEl("lang-lines");
  texts.innerHTML = "";
  lines.innerHTML = "";
  for (const row of draft.texts) texts.appendChild(languageRow("texts", row));
  for (const row of draft.lines) lines.appendChild(languageRow("lines", row));
  // Opened by itself only when a sentence in it needs looking at.
  langEl("lang-script").open = draft.lines.some((row) => !row.to);
  langEl("lang-audio").value = "";
  drawLanguageSteps();
}

/** What each step says and which buttons can be pressed, from the draft. */
function drawLanguageSteps() {
  const draft = lang.draft;
  const busy = langBusy();
  langEl("lang-pick").disabled = busy;
  langEl("lang-translate").disabled = busy || !lang.code
    || (!!draft && draft.missing === 0 && draft.lines.length > 0);
  if (!draft) return;
  const name = draft.name;
  const missing = langEl("lang-missing");
  missing.textContent = draft.missing
    ? `${draft.missing} sentence(s) or title(s) are not translated yet (the boxes `
      + "outlined in yellow). Write them in, or press Translate what is missing."
    : `Everything is translated into ${name}. Read it through and correct what `
      + "you want; a correction is saved when you leave its box.";
  missing.className = "hint" + (draft.missing ? " warn" : "");
  langEl("lang-copy").disabled = !draft.script;
  langEl("lang-again").disabled = busy;
  const audio = langEl("lang-audio-note");
  audio.className = "hint";
  audio.textContent = draft.audio
    ? `Uploaded: ${draft.audio.name} (${fmt(draft.audio.seconds)}). Choose a file to replace it.`
    : "No recording uploaded yet.";
  const make = langEl("lang-make");
  make.textContent = draft.version ? `Make the ${name} video again` : `Make the ${name} video`;
  make.disabled = busy || !!draft.missing || !draft.audio;
  make.title = draft.missing ? "Translate everything first."
    : !draft.audio ? "Upload the narration first."
    : draft.version ? "Makes another video from this translation; the one made before stays."
    : "";
  const open = langEl("lang-open");
  open.hidden = !draft.version;
  open.textContent = `Open the ${name} video`;
  langEl("lang-forget").disabled = busy;
  const notes = langEl("lang-notes");
  const said = (lang.made && lang.made.language === lang.code && lang.made.notes) || [];
  notes.hidden = !said.length;
  notes.innerHTML = "";
  for (const note of said) {
    const item = document.createElement("li");
    item.textContent = note;
    notes.appendChild(item);
  }
}

/** The bar under the language box, while the server translates or makes. */
function drawLanguageJob() {
  const job = lang.info && lang.info.job;
  const running = !!job && job.state === "running";
  langEl("lang-progress").hidden = !running;
  if (running) {
    langEl("lang-bar").style.width = `${Math.round((job.progress || 0) * 100)}%`;
    langEl("lang-bar").classList.toggle("waiting", !job.progress);
    langEl("lang-step").textContent = `${job.step}…`;
  }
  drawLanguageSteps();
}

/** Ask every second until the work is done, then show what it made. */
function watchLanguageJob() {
  clearTimeout(lang.timer);
  const task = state.taskId;
  lang.timer = setTimeout(async () => {
    if (task !== state.taskId || langEl("languages-panel").hidden) return;
    try {
      lang.info = await call("GET", langPath());
    } catch {
      watchLanguageJob();  // the server may be busy; ask again
      return;
    }
    const job = lang.info.job;
    if (job && job.state === "running") {
      drawLanguageJob();
      watchLanguageJob();
      return;
    }
    drawLanguages();
    if (!job) return;
    if (job.state === "failed") {
      langSay(job.error || "It failed.", "error");
      return;
    }
    if (job.kind === "make" && job.result) {
      lang.made = job.result;
      langSay(`The ${job.name} video is made. It is in My videos.`);
    } else if (job.kind === "translate") {
      const left = job.result ? job.result.missing : 0;
      langSay(left ? `Translated; ${left} could not be and are left for you.` : "Translated.",
        left ? "warn" : "");
    }
    if (job.language === lang.code) await loadLanguageDraft();
  }, 1000);
}

async function startLanguageJob(path, body, saying) {
  if (!lang.code) {
    langSay("Choose a language first.", "warn");
    return;
  }
  langSay(saying);
  try {
    const job = await call("POST", langPath(`/${encodeURIComponent(lang.code)}${path}`), body);
    lang.info = { ...(lang.info || { languages: [], versions: [] }), job };
    langSay("");
    drawLanguageJob();
    watchLanguageJob();
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
}

langEl("languages-toggle").addEventListener("click", () => {
  if (langEl("languages-panel").hidden) openLanguages(); else closeLanguages();
});
langEl("languages-close").addEventListener("click", closeLanguages);
langEl("lang-pick").addEventListener("change", (event) => chooseLanguage(event.target.value));
langEl("lang-translate").addEventListener("click",
  () => startLanguageJob("/translate", { again: false }, "Starting…"));
langEl("lang-again").addEventListener("click", () => {
  // Corrections made by hand would be written over: only on a second press.
  const button = langEl("lang-again");
  if (button.dataset.sure !== "yes") {
    button.dataset.sure = "yes";
    button.textContent = "Press again: it replaces your corrections";
    setTimeout(() => {
      button.dataset.sure = "";
      button.textContent = "Translate it all again";
    }, 4000);
    return;
  }
  button.dataset.sure = "";
  button.textContent = "Translate it all again";
  startLanguageJob("/translate", { again: true }, "Starting…");
});
langEl("lang-make").addEventListener("click",
  () => startLanguageJob("/make", undefined, "Starting…"));
langEl("lang-open").addEventListener("click", () => {
  if (lang.draft && lang.draft.version) {
    closeLanguages();
    load(lang.draft.version);
  }
});
langEl("lang-copy").addEventListener("click", async () => {
  const note = langEl("lang-copied");
  try {
    await navigator.clipboard.writeText(lang.draft.script);
    note.textContent = "Copied.";
  } catch {
    note.textContent = "The browser did not allow copying; select the sentences instead.";
  }
  setTimeout(() => { note.textContent = ""; }, 3000);
});
langEl("lang-audio").addEventListener("change", async (event) => {
  const file = event.target.files && event.target.files[0];
  if (!file || !lang.code) return;
  const note = langEl("lang-audio-note");
  note.textContent = `Uploading ${file.name}…`;
  try {
    lang.draft = await upload(langPath(`/${encodeURIComponent(lang.code)}/audio`), file);
    event.target.value = "";
    drawLanguageSteps();
    loadLanguages();
  } catch (error) {
    note.textContent = String(error.message || error);
    note.className = "hint error";
  }
});
langEl("lang-forget").addEventListener("click", async () => {
  // It throws work away: only on a second press, like translating again.
  const button = langEl("lang-forget");
  if (button.dataset.sure !== "yes") {
    button.dataset.sure = "yes";
    button.textContent = "Press again to discard";
    setTimeout(() => {
      button.dataset.sure = "";
      button.textContent = "Discard translation";
    }, 4000);
    return;
  }
  button.dataset.sure = "";
  button.textContent = "Discard translation";
  try {
    lang.info = await call("DELETE", langPath(`/${encodeURIComponent(lang.code)}`));
    lang.code = "";
    lang.draft = null;
    drawLanguages();
    drawLanguageDraft();
    langSay("Discarded.");
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
});
