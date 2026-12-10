"use strict";

/* ---------- the same video again in another language ----------

   A finished video is most of the way to the same video in another language:
   the pictures, clips, effects, music and sounds stay; what is said and what
   is written changes. The panel asks, in order:

     - the language the video is in (kept in the video: one made before this
       was asked has none) and the one to make it in. Choosing the second
       has the titles, the cards and the text for YouTube translated at once;
     1. those translations, to read and correct;
     2. the narration: a recording the user already has, uploaded here, or
        the script translated and read here by one of their Qwen3-TTS voices;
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
  voices: null,  // the Qwen3-TTS voices, once read
  narration: "", // "file" or "voice": how step 2 is done, as last chosen
};

/** The languages Qwen3-TTS speaks (qwen3_tts.LANGUAGE_CODES). */
const LANG_QWEN3 = ["en", "pt", "es", "fr", "de", "it", "ru", "ja", "ko", "zh"];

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
  if (langNarration() === "voice") loadLanguageVoices();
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
  lang.narration = "";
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
        lang.draft.lines_missing = draft.lines_missing;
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
  // The user's own text, or else the translated script, to start from.
  langEl("lang-script-text").value = draft.narration_text || draft.script || "";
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

  drawLanguageNarration();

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
    : !draft.audio ? "Upload or record the narration first."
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

/** Step 2: a file of one's own, or the script read by a Qwen3-TTS voice. */
function drawLanguageNarration() {
  const draft = lang.draft;
  if (!draft) return;
  const busy = langBusy();
  const name = draft.name;
  const byVoice = langNarration() === "voice";
  langEl("lang-narration-file").checked = !byVoice;
  langEl("lang-narration-voice").checked = byVoice;
  langEl("lang-file-box").hidden = byVoice;
  langEl("lang-voice-box").hidden = !byVoice;

  const audio = langEl("lang-audio-note");
  audio.className = "hint";
  audio.textContent = draft.audio
    ? (draft.audio.voice
      ? `${draft.audio.name} (${fmt(draft.audio.seconds)}). `
        + (byVoice ? "Record it again to replace it." : "Choose a file to replace it.")
      : `Uploaded: ${draft.audio.name} (${fmt(draft.audio.seconds)}). `
        + (byVoice ? "Recording one here replaces it." : "Choose a file to replace it."))
    : byVoice ? "" : `Choose the narration recorded in ${name}.`;
  if (!byVoice) return;

  const select = langEl("lang-voice");
  const voices = lang.voices || [];
  const speaks = LANG_QWEN3.includes(lang.code);
  const hint = langEl("lang-voice-hint");
  hint.className = "hint";
  if (!speaks) {
    hint.textContent = `Qwen3-TTS does not speak ${name}. Upload a recording instead.`;
    hint.className = "hint warn";
  } else if (lang.voices && !voices.length) {
    hint.textContent = "You have no Qwen3-TTS voices yet: make one with Voices… "
      + "(from a recording, your microphone, or a description).";
    hint.className = "hint warn";
  } else {
    // Qwen reads about three and a half times slower than the speech.
    const characters = (draft.narration_text || draft.script
      || draft.lines.map((row) => row.from).join(" ")).length;
    const minutes = Math.max(1, Math.round(characters / 15 * 3.5 / 60));
    hint.textContent = (draft.narration_text ? "Your text is read as it is. "
      : draft.lines_missing ? "The script is translated first. "
      : "The translated script is read as it is. ")
      + `Recording takes about ${minutes} min; the graphics card is busy meanwhile.`;
  }
  const narrating = busy && lang.info.job.kind === "narrate";
  langEl("lang-narrate").textContent = narrating ? "Recording…"
    : draft.audio && draft.audio.voice ? "Record it again" : "Record the narration";
  langEl("lang-narrate").disabled = busy || !speaks || !select.value;
  langEl("lang-voice-listen").disabled = busy || !speaks || !select.value;
  select.disabled = busy || !voices.length;
  langEl("lang-voice-speed").disabled = busy;

  // What the narrator reads, to correct (or replace) before it is recorded.
  const lines = draft.lines || [];
  const left = draft.lines_missing || 0;
  const own = !!draft.narration_text;
  const translating = busy && lang.info.job.kind === "translate";
  langEl("lang-script-summary").textContent = own
    ? "Read and correct the script (your own text)"
    : translating ? "The script is being translated…"
    : left === lines.length ? "The script is not translated yet"
    : left ? `The script: ${left} of ${lines.length} sentences not translated yet`
    : "Read and correct the script";
  langEl("lang-script-text").disabled = busy;
  langEl("lang-script-text").placeholder = left
    ? "Press “Translate the script”, or paste a script of your own here." : "";
  langEl("lang-script-note").textContent = own
    ? "Your own text is read. Empty the box to read the translated script again."
    : left && !translating ? `${left} sentence(s) of the script are not translated yet, `
      + "so the box shows nothing of it." : "";
  // Translating fills only what is missing; with one's own text, nothing shows.
  langEl("lang-script-translate").hidden = own || !left;
  langEl("lang-script-translate").disabled = busy;
  langEl("lang-script-again").hidden = !own && left === lines.length;
  langEl("lang-script-again").disabled = busy;
}

/** The pace to record at: 1 is the voice's own. */
function langSpeed() {
  return Number(langEl("lang-voice-speed").value) || 1;
}

function langNarration() {
  if (lang.narration) return lang.narration;
  return lang.draft && lang.draft.audio && lang.draft.audio.voice ? "voice"
    : localStorage.getItem("lang-narration") === "voice" ? "voice" : "file";
}

/** The Qwen3-TTS voices into the Narrator list, keeping the one chosen. */
async function loadLanguageVoices() {
  try {
    const data = await call("GET", "/voices/qwen3");
    lang.voices = data.voices || [];
  } catch (error) {
    lang.voices = [];
    langSay(`Could not read the voices: ${error.message || error}`, "error");
  }
  const select = langEl("lang-voice");
  const wanted = select.value
    || (lang.draft && lang.draft.audio && lang.draft.audio.voice)
    || localStorage.getItem("lang-voice") || "";
  select.innerHTML = "";
  // The voices that speak the language being made come first.
  const speaksIt = (voice) => (voice.language || "").split("-")[0] === lang.code;
  const voices = [...lang.voices].sort((a, b) => speaksIt(b) - speaksIt(a));
  for (const voice of voices) {
    const option = document.createElement("option");
    option.value = voice.id;
    option.textContent = voice.name + ` (${[voice.language_label, voice.gender]
      .filter(Boolean).join(", ")})`.replace(" ()", "");
    select.appendChild(option);
  }
  if (lang.voices.some((voice) => voice.id === wanted)) select.value = wanted;
  else if (voices.length && speaksIt(voices[0])) select.value = voices[0].id;
  drawLanguageNarration();
}

function chooseNarration(how) {
  lang.narration = how;
  localStorage.setItem("lang-narration", how);
  if (how === "voice" && !lang.voices) loadLanguageVoices();
  drawLanguageNarration();
}

/** The chosen voice reads the start of the translated script. */
async function listenLanguageVoice() {
  const voiceName = langEl("lang-voice").value;
  if (!voiceName || !lang.draft) return;
  const said = lang.draft.lines.map((row) => row.to).filter(Boolean);
  let text = "";
  for (const line of said) {
    if (text && (text + " " + line).length > 220) break;
    text = text ? `${text} ${line}` : line;
  }
  const button = langEl("lang-voice-listen");
  button.disabled = true;
  langSay(text ? "Reading the start of the script… (the first time takes about half a minute)"
    : "The script is not translated yet: reading a test line in English.");
  try {
    await voicesPlay("POST", "/new-video/voice-preview", {
      voice_name: voiceName, voice_rate: langSpeed(), voice_volume: 1,
      text: text || "This is how this voice sounds, reading a line of narration.",
    });
    langSay("");
  } catch (error) {
    langSay(String(error.message || error), "error");
  } finally {
    drawLanguageNarration();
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
    } else if (job.kind === "narrate") {
      const seconds = (job.result && job.result.seconds) || 0;
      langSay(`Recorded: ${fmt(seconds)} of ${job.name} narration. Listen to it in `
        + "the new video once made, or record it again with another voice.");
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
/** A button that does ``then`` only when pressed a second time, within 4 s:
    it writes over corrections made by hand. */
function pressedTwice(button, label, then) {
  if (button.dataset.sure !== "yes") {
    button.dataset.sure = "yes";
    button.textContent = "Press again: it replaces your corrections";
    setTimeout(() => {
      button.dataset.sure = "";
      button.textContent = label;
    }, 4000);
    return;
  }
  button.dataset.sure = "";
  button.textContent = label;
  then();
}

langEl("lang-again").addEventListener("click", () => pressedTwice(
  langEl("lang-again"), "Translate them all again",
  () => startLanguageJob("/translate", { again: true, script: false }, "Starting…")));
langEl("lang-script-text").addEventListener("change", async (event) => {
  const text = event.target.value.trim();
  try {
    const draft = await call("PUT", langCode(), { narration_text: text });
    if (lang.draft) {
      lang.draft.narration_text = draft.narration_text;
      lang.draft.script = draft.script;
    }
    // Emptied: the translated script comes back into the box.
    if (!text) event.target.value = draft.script || "";
    drawLanguageSteps();
    langSay(draft.narration_text ? "Saved: your text is what will be read."
      : "Saved: the translated script is what will be read.");
  } catch (error) {
    langSay(String(error.message || error), "error");
  }
});
langEl("lang-script-translate").addEventListener("click", () => {
  langEl("lang-script-box").open = true;
  startLanguageJob("/translate", { again: false, script: true, texts: false }, "Starting…");
});
langEl("lang-script-again").addEventListener("click", () => pressedTwice(
  langEl("lang-script-again"), "Translate the script again",
  () => startLanguageJob("/translate", { again: true, script: true, texts: false },
    "Starting…")));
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
langEl("lang-narration-file").addEventListener("change", () => chooseNarration("file"));
langEl("lang-narration-voice").addEventListener("change", () => chooseNarration("voice"));
langEl("lang-voice").addEventListener("change", (event) => {
  localStorage.setItem("lang-voice", event.target.value);
  drawLanguageNarration();
});
langEl("lang-voice-listen").addEventListener("click", listenLanguageVoice);
langEl("lang-voice-manage").addEventListener("click", () => openVoicesWindow());
langEl("lang-narrate").addEventListener("click", () => {
  const voiceName = langEl("lang-voice").value;
  if (!voiceName) return;
  startLanguageJob("/narrate", { voice_name: voiceName, speed: langSpeed() }, "Starting…");
});
langEl("lang-voice-speed").value = localStorage.getItem("lang-voice-speed") || "1";
if (!langEl("lang-voice-speed").value) langEl("lang-voice-speed").value = "1";
langEl("lang-voice-speed").addEventListener("change", (event) => {
  localStorage.setItem("lang-voice-speed", event.target.value);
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
