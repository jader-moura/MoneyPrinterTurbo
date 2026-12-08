"use strict";

/* ---------- the same video again in another language ----------

   A finished video is most of the way to the same video in another language:
   the pictures, clips, effects, music and sounds stay; what is said and what
   is written changes. The panel asks, in order:

     - the language the video is in (kept in the video: one made before this
       was asked has none) and the one to make it in. Choosing the second
       has the titles, the cards and the text for YouTube translated at once;
     1. those translations, to read and correct;
     2. the narration: a recording the user already has, uploaded here;
     3. subtitles, only if wanted: they need the words the recording says,
        pasted or translated from the script;
     4. the video, made as a video of its own in "My videos", with each
        picture, title and card put on its own words in the new narration.

   The translation is kept with the video (by the server), so the panel can be
   closed between the steps and come back to days later. Translating and
   making take minutes and run on the server; the panel only watches.

   Loaded before editor.js and only declares functions, plus the listeners of
   its own panel (see editor-direction.js). */

const lang = {
  task: "",      // the video the panel was last filled for
  info: null,    // GET /languages
  code: "",      // the language being made
  draft: null,   // GET /languages/<code>
  timer: 0,
  made: null,    // what the last "make" answered: {task_id, name, notes}
  asked: {},     // languages whose translation was started by choosing them
};

const langEl = (id) => document.getElementById(id);

function langPath(rest) {
  return `/tasks/${encodeURIComponent(state.taskId)}/languages${rest || ""}`;
}

function langCode() {
  return langPath(`/${encodeURIComponent(lang.code)}`);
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
    lang.asked = {};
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

function fillLanguageList(select, empty, languages) {
  if (select.options.length === languages.length + 1) return;
  select.innerHTML = "";
  const none = document.createElement("option");
  none.value = "";
  none.textContent = empty;
  select.appendChild(none);
  for (const one of languages) {
    const option = document.createElement("option");
    option.value = one.code;
    option.textContent = one.name;
    select.appendChild(option);
  }
}

/** The two languages, the versions this video has, and where it came from. */
function drawLanguages() {
  const info = lang.info || { languages: [], versions: [], source: { code: "" } };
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

  const source = langEl("lang-source");
  fillLanguageList(source, "Not set — choose it", info.languages);
  source.value = (info.source && info.source.code) || "";
  source.classList.toggle("missing", !source.value);
  const pick = langEl("lang-pick");
  fillLanguageList(pick, "Choose a language…", info.languages);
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
  if (!code) return;
  const source = lang.info && lang.info.source && lang.info.source.code;
  if (source && source === code) {
    langSay("That is the language this video is already in.", "warn");
    return;
  }
  await loadLanguageDraft();
  // What is written on the video is translated as soon as the language is
  // chosen; once per language, so that a wording the model left out does
  // not have it asked again and again.
  if (lang.draft && lang.draft.missing && !langBusy() && !lang.asked[code]) {
    lang.asked[code] = true;
    startLanguageJob("/translate", { again: false, script: false },
      `Translating the titles and the YouTube text into ${lang.draft.name}…`);
  }
}

async function loadLanguageDraft() {
  const code = lang.code;
  try {
    const draft = await call("GET", langCode());
    if (code !== lang.code) return;
    lang.draft = draft;
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
  drawLanguageDraft();
}

/** One row: the original over its translation, to correct. A correction is
    saved when the box is left. */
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
      const draft = await call("PUT", langCode(), { [kind]: [{ from: row.from, to }] });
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
  langEl("lang-draft").hidden = !draft;
  if (!draft) {
    drawLanguageSteps();
    return;
  }
  const texts = langEl("lang-texts");
  texts.innerHTML = "";
  for (const row of draft.texts) texts.appendChild(languageRow("texts", row));
  langEl("lang-subtitles").checked = !!draft.subtitles;
  // The user's own text, or else the translated script, to start from.
  langEl("lang-subtitle-text").value = draft.subtitle_text || draft.script || "";
  langEl("lang-audio").value = "";
  drawLanguageSteps();
}

/** What each step says and which buttons can be pressed, from the draft. */
function drawLanguageSteps() {
  const draft = lang.draft;
  const busy = langBusy();
  langEl("lang-pick").disabled = busy;
  langEl("lang-source").disabled = busy;
  if (!draft) return;
  const name = draft.name;
  const translating = busy && lang.info.job.kind === "translate";

  const missing = langEl("lang-missing");
  const total = draft.texts.length;
  missing.textContent = !total
    ? "This video has no titles, cards or YouTube text to translate."
    : translating ? "Being translated…"
    : draft.missing
      ? `${draft.missing} of ${total} are not translated yet (outlined in yellow). `
        + "Write them in, or translate them again."
      : `All ${total} are translated into ${name}.`;
  missing.className = "hint" + (draft.missing && !translating ? " warn" : "");
  langEl("lang-texts-summary").textContent = `Read and correct the ${total} translation(s)`;
  langEl("lang-texts-box").hidden = !total;
  if (draft.missing && !translating) langEl("lang-texts-box").open = true;
  langEl("lang-again").disabled = busy;

  const audio = langEl("lang-audio-note");
  audio.className = "hint";
  audio.textContent = draft.audio
    ? `Uploaded: ${draft.audio.name} (${fmt(draft.audio.seconds)}). Choose a file to replace it.`
    : `Choose the narration recorded in ${name}.`;

  const subtitles = langEl("lang-subtitles").checked;
  langEl("lang-subtitle-box").hidden = !subtitles;
  const text = langEl("lang-subtitle-text").value.trim();
  const fill = langEl("lang-fill-script");
  fill.disabled = busy || draft.lines_missing === 0;
  fill.textContent = draft.lines_missing === 0 ? "The script is translated" : "Translate the script";
  const subNote = langEl("lang-subtitle-note");
  subNote.textContent = draft.lines_missing === 0 && draft.subtitle_text
    ? "Your own text is used. Empty the box to use the translated script."
    : "";

  const make = langEl("lang-make");
  make.textContent = draft.version ? `Make the ${name} video again` : `Make the ${name} video`;
  const why = draft.missing ? "Translate the titles and the YouTube text first."
    : !draft.audio ? "Upload the narration first."
    : subtitles && !text ? "Give the subtitles a text, or turn them off."
    : "";
  make.disabled = busy || !!why;
  make.title = why || (draft.version
    ? "Makes another video from this translation; the one made before stays." : "");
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

/** The bar under the languages, while the server translates or makes. */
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
      const result = job.result || {};
      const left = (result.missing || 0) + (result.script ? result.lines_missing || 0 : 0);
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
    const job = await call("POST", langCode() + path, body);
    lang.info = { ...(lang.info || { languages: [], versions: [] }), job };
    langSay("");
    drawLanguageJob();
    watchLanguageJob();
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
}

async function saveLanguageDraft(fields) {
  try {
    const draft = await call("PUT", langCode(), fields);
    if (lang.draft) {
      lang.draft.subtitles = draft.subtitles;
      lang.draft.subtitle_text = draft.subtitle_text;
    }
    drawLanguageSteps();
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
}

langEl("languages-toggle").addEventListener("click", () => {
  if (langEl("languages-panel").hidden) openLanguages(); else closeLanguages();
});
langEl("languages-close").addEventListener("click", closeLanguages);
langEl("lang-pick").addEventListener("change", (event) => chooseLanguage(event.target.value));
langEl("lang-source").addEventListener("change", async (event) => {
  const code = event.target.value;
  if (!code) return;
  try {
    lang.info = await call("PUT", langPath(), { source: code });
    drawLanguages();
    langSay(`Saved: this video is in ${lang.info.source.name}.`);
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
});
langEl("lang-again").addEventListener("click", () => {
  // Corrections made by hand would be written over: only on a second press.
  const button = langEl("lang-again");
  if (button.dataset.sure !== "yes") {
    button.dataset.sure = "yes";
    button.textContent = "Press again: it replaces your corrections";
    setTimeout(() => {
      button.dataset.sure = "";
      button.textContent = "Translate them all again";
    }, 4000);
    return;
  }
  button.dataset.sure = "";
  button.textContent = "Translate them all again";
  startLanguageJob("/translate", { again: true, script: false }, "Starting…");
});
langEl("lang-subtitles").addEventListener("change", (event) => {
  drawLanguageSteps();
  saveLanguageDraft({ subtitles: event.target.checked });
});
langEl("lang-subtitle-text").addEventListener("input", drawLanguageSteps);
langEl("lang-subtitle-text").addEventListener("change", (event) => {
  const text = event.target.value.trim();
  // The translated script shown unchanged is not kept as the user's own:
  // a later correction of the translation still reaches the subtitles.
  const own = lang.draft && text === (lang.draft.script || "").trim() ? "" : text;
  saveLanguageDraft({ subtitle_text: own });
});
langEl("lang-fill-script").addEventListener("click",
  () => startLanguageJob("/translate", { again: false, script: true }, "Starting…"));
langEl("lang-make").addEventListener("click",
  () => startLanguageJob("/make", undefined, "Starting…"));
langEl("lang-open").addEventListener("click", () => {
  if (lang.draft && lang.draft.version) {
    closeLanguages();
    load(lang.draft.version);
  }
});
langEl("lang-audio").addEventListener("change", async (event) => {
  const file = event.target.files && event.target.files[0];
  if (!file || !lang.code) return;
  const note = langEl("lang-audio-note");
  note.textContent = `Uploading ${file.name}…`;
  try {
    const draft = await upload(langCode() + "/audio", file);
    if (lang.draft) lang.draft.audio = draft.audio;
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
      button.textContent = "Discard";
    }, 4000);
    return;
  }
  button.dataset.sure = "";
  button.textContent = "Discard";
  try {
    lang.info = await call("DELETE", langCode());
    lang.code = "";
    lang.draft = null;
    drawLanguages();
    drawLanguageDraft();
    langSay("Discarded.");
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
});
