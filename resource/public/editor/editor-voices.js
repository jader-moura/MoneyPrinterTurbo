"use strict";

/* ---------- Voices: the Qwen3-TTS voices on this computer ----------

   A voice is made from a recording of someone speaking (Qwen copies it), or
   from a description of how it should sound (Qwen makes one up; each "Hear
   it" is a new try, and the one kept is the voice). Every voice can be heard
   as recorded, tried on a line, or deleted. Once made, it is chosen like any
   other voice, under "Qwen3-TTS (local)".

   Loaded before editor.js and only declares functions (see
   editor-direction.js); editor.js calls setupVoicesWindow(). */

const voicesWin = {
  tab: "recording", voices: [], languages: [], draft: "", busy: "", sound: null,
  // A take from the microphone (a Blob), used instead of a chosen file.
  take: null,
  // While recording: { recorder, stream, chunks, started, timer, meter, audio }.
  mic: null,
};

/** The longest take: the voice uses at most 15 seconds of it. */
const VOICES_MIC_MAX_SECONDS = 20;

function voicesEl(id) { return document.getElementById(id); }

function voicesSay(text, kind) {
  const status = voicesEl("voices-status");
  status.className = `hint${kind ? ` ${kind}` : ""}`;
  status.textContent = text || "";
}

/** A request whose answer is a sound, played at once. */
async function voicesPlay(method, path, body) {
  if (voicesWin.sound) { voicesWin.sound.pause(); voicesWin.sound = null; }
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const key = apiKey();
  if (key) headers["x-api-key"] = key;
  const response = await fetch(API + path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    let payload = null;
    try { payload = await response.json(); } catch { /* not JSON */ }
    throw new Error((payload && (payload.message || payload.detail)) || response.statusText);
  }
  const sound = new Audio(URL.createObjectURL(await response.blob()));
  voicesWin.sound = sound;
  await sound.play();
}

/** Several things here take a while (half a minute or more): only one at a
    time, and every button says so while it runs. */
async function voicesRun(label, work) {
  if (voicesWin.busy) return;
  voicesWin.busy = label;
  voicesSay(label, "pending");
  drawVoicesBusy();
  try {
    await work();
    // Cleared only if the work did not leave a line of its own.
    if (voicesEl("voices-status").textContent === label) voicesSay("");
  } catch (error) {
    voicesSay(String(error.message || error), "warn");
  } finally {
    voicesWin.busy = "";
    drawVoicesBusy();
  }
}

function drawVoicesBusy() {
  // While the microphone records, nothing else plays or runs (the
  // microphone would hear it); only Stop works.
  const busy = !!voicesWin.busy || !!voicesWin.mic;
  for (const button of voicesEl("voices-modal").querySelectorAll("button")) {
    if (button.id !== "voices-close") button.disabled = busy;
  }
  if (voicesWin.mic) voicesEl("voices-record").disabled = false;
  voicesEl("voices-make").disabled = busy
    || (voicesWin.tab === "design" && !voicesWin.draft);
}

/* ---------- Recording from the microphone ---------- */

function micSupported() {
  return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia
    && window.MediaRecorder);
}

function micError(error) {
  const name = error && error.name;
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "The browser was not allowed to use the microphone. Allow it with the "
      + "icon at the left of the address bar, then press Record again.";
  }
  if (name === "NotFoundError" || name === "OverconstrainedError") {
    return "No microphone was found. Plug one in and press Record again.";
  }
  if (name === "NotReadableError") {
    return "The microphone is being used by another program, or Windows is "
      + "blocking it (Settings → Privacy → Microphone).";
  }
  return `The microphone could not be used: ${(error && error.message) || error}`;
}

/** Lists the microphones once the browser may name them (after the first
    permission); the list is shown only when there is a choice. */
async function drawMicDevices() {
  const select = voicesEl("voices-mic-device");
  let inputs = [];
  try {
    inputs = (await navigator.mediaDevices.enumerateDevices())
      .filter((device) => device.kind === "audioinput" && device.deviceId);
  } catch { /* no list: the default microphone is used */ }
  const was = select.value;
  select.innerHTML = "";
  inputs.forEach((device, index) => {
    const option = document.createElement("option");
    option.value = device.deviceId;
    option.textContent = device.label || `Microphone ${index + 1}`;
    select.appendChild(option);
  });
  if (was && inputs.some((device) => device.deviceId === was)) select.value = was;
  select.hidden = inputs.length < 2;
}

function drawMicTime(seconds) {
  const shown = Math.floor(seconds);
  voicesEl("voices-record-time").textContent = voicesWin.mic
    ? `${shown} s of up to ${VOICES_MIC_MAX_SECONDS} s`
    : (voicesWin.take ? `${shown} s recorded` : "");
}

function drawMicButton() {
  const button = voicesEl("voices-record");
  const recording = !!voicesWin.mic;
  button.classList.toggle("recording", recording);
  button.textContent = recording ? "■ Stop" : (voicesWin.take ? "● Record again" : "● Record");
  drawVoicesBusy();
}

async function startRecording() {
  if (voicesWin.mic || voicesWin.busy) return;
  if (!micSupported()) {
    voicesSay("This browser cannot record here. Open the editor at "
      + "http://localhost (not the computer's network address), or choose a file.", "warn");
    return;
  }
  const device = voicesEl("voices-mic-device").value;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: device ? { exact: device } : undefined,
        channelCount: 1,
        // Qwen copies the voice as it hears it: no echo cancelling, and no
        // automatic volume (the recording is levelled afterwards).
        echoCancellation: false,
        autoGainControl: false,
        noiseSuppression: true,
      },
    });
  } catch (error) {
    voicesSay(micError(error), "warn");
    return;
  }
  drawMicDevices();

  const type = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]
    .find((candidate) => MediaRecorder.isTypeSupported(candidate)) || "";
  const recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const mic = { recorder, stream, chunks: [], started: performance.now(), timer: 0,
    meter: 0, audio: null };
  recorder.addEventListener("dataavailable", (event) => {
    if (event.data && event.data.size) mic.chunks.push(event.data);
  });
  recorder.addEventListener("stop", () => recordingStopped(mic));

  // The level meter: so you can see the microphone hears you.
  try {
    const audio = new AudioContext();
    const analyser = audio.createAnalyser();
    analyser.fftSize = 1024;
    audio.createMediaStreamSource(stream).connect(analyser);
    const samples = new Float32Array(analyser.fftSize);
    const level = voicesEl("voices-level");
    const tick = () => {
      analyser.getFloatTimeDomainData(samples);
      let peak = 0;
      for (const sample of samples) peak = Math.max(peak, Math.abs(sample));
      level.style.width = `${Math.min(100, Math.round(peak * 140))}%`;
      level.style.background = peak > 0.98 ? "var(--danger)" : "";
      mic.meter = requestAnimationFrame(tick);
    };
    mic.audio = audio;
    tick();
  } catch { /* no meter */ }

  // A new take replaces the chosen file and the take before it.
  voicesEl("voices-file").value = "";
  voicesWin.take = null;
  voicesEl("voices-take").hidden = true;
  voicesWin.mic = mic;
  mic.timer = setInterval(() => {
    const seconds = (performance.now() - mic.started) / 1000;
    drawMicTime(seconds);
    if (seconds >= VOICES_MIC_MAX_SECONDS) stopRecording();
  }, 200);
  recorder.start();
  drawMicTime(0);
  drawMicButton();
  voicesSay("Recording… read the passage aloud, then press Stop.", "pending");
}

/** Stops recording; keep=false throws the take away (closing the window). */
function stopRecording(keep = true) {
  const mic = voicesWin.mic;
  if (!mic) return;
  mic.keep = keep;
  if (mic.recorder.state !== "inactive") mic.recorder.stop();
  else recordingStopped(mic);
}

function recordingStopped(mic) {
  if (voicesWin.mic !== mic) return;
  clearInterval(mic.timer);
  cancelAnimationFrame(mic.meter);
  if (mic.audio) mic.audio.close().catch(() => {});
  for (const track of mic.stream.getTracks()) track.stop();
  voicesEl("voices-level").style.width = "0";
  voicesWin.mic = null;
  const seconds = (performance.now() - mic.started) / 1000;

  if (mic.keep === false || !mic.chunks.length) {
    drawMicTime(0);
    drawMicButton();
    return;
  }
  voicesWin.take = new Blob(mic.chunks, { type: mic.recorder.mimeType || "audio/webm" });
  voicesWin.take.seconds = seconds;
  const player = voicesEl("voices-take");
  if (player.src) URL.revokeObjectURL(player.src);
  player.src = URL.createObjectURL(voicesWin.take);
  player.hidden = false;
  drawMicTime(seconds);
  drawMicButton();
  if (seconds < 5) {
    voicesSay("That take is short: 5 to 15 seconds of speaking copies the voice "
      + "better. Press “Record again”, or keep it.", "warn");
  } else {
    voicesSay("Listen to the take below. Happy with it? Name the voice and make it.");
  }
}

function forgetTake() {
  voicesWin.take = null;
  const player = voicesEl("voices-take");
  player.pause();
  if (player.src) URL.revokeObjectURL(player.src);
  player.removeAttribute("src");
  player.hidden = true;
  drawMicTime(0);
  drawMicButton();
}

function micExtension(type) {
  if (/ogg/.test(type)) return "ogg";
  if (/mp4/.test(type)) return "m4a";
  return "webm";
}

async function openVoicesWindow() {
  voicesEl("voices-modal").hidden = false;
  voicesSay("Reading…", "pending");
  try {
    const data = await call("GET", "/voices/qwen3");
    voicesWin.voices = data.voices || [];
    voicesWin.languages = data.languages || [];
    voicesSay("");
  } catch (error) {
    voicesSay(`Could not read the voices: ${error.message || error}. If you have `
      + "just updated, the API needs restarting.", "warn");
  }
  drawVoicesLanguages();
  drawVoicesList();
  drawVoicesTab();
}

function closeVoicesWindow() {
  stopRecording(false);
  voicesEl("voices-take").pause();
  if (voicesWin.sound) { voicesWin.sound.pause(); voicesWin.sound = null; }
  voicesEl("voices-draft").pause();
  voicesEl("voices-modal").hidden = true;
  // The New video form under it lists the voices: show it the new ones.
  if (typeof fresh !== "undefined" && !ui.newModal.hidden
      && fresh.values && fresh.values.tts_server === "qwen3") {
    loadVoices("qwen3");
  }
  // So does the Languages panel's narrator list.
  if (!document.getElementById("languages-panel").hidden
      && typeof loadLanguageVoices === "function") {
    loadLanguageVoices();
  }
}

function drawVoicesLanguages() {
  const select = voicesEl("voices-language");
  const was = select.value;
  select.innerHTML = "";
  for (const language of voicesWin.languages) {
    const option = document.createElement("option");
    option.value = language.id;
    option.textContent = language.label;
    select.appendChild(option);
  }
  if (was) select.value = was;
}

function voiceAbout(voice) {
  const parts = [];
  if (voice.gender) parts.push(voice.gender);
  if (voice.source === "description") parts.push(`described: “${voice.description || ""}”`);
  else if (/^microphone\.\w+$/.test(voice.original || "")) parts.push("recorded here");
  else parts.push(`from ${voice.original ? `“${voice.original}”` : "a recording"}`);
  return parts.join(" · ");
}

function drawVoicesList() {
  const list = voicesEl("voices-list");
  list.innerHTML = "";
  if (!voicesWin.voices.length) {
    const empty = document.createElement("div");
    empty.className = "voices-empty";
    empty.textContent = "No voices yet. Make one on the right.";
    list.appendChild(empty);
    return;
  }
  for (const voice of voicesWin.voices) {
    const row = document.createElement("div");
    row.className = "voices-item";
    const text = document.createElement("div");
    text.className = "voices-text";
    const name = document.createElement("div");
    name.className = "voices-name";
    name.textContent = voice.name;
    const about = document.createElement("div");
    about.className = "voices-about";
    about.textContent = voiceAbout(voice);
    about.title = `${about.textContent}\nModel sentence: “${voice.transcript || ""}”`;
    text.append(name, about);

    const original = document.createElement("button");
    original.className = "btn small";
    original.textContent = "Original";
    original.title = "The recording this voice copies.";
    original.addEventListener("click", () => voicesRun(`Playing ${voice.name}'s recording…`,
      () => voicesPlay("GET", `/voices/qwen3/${encodeURIComponent(voice.name)}/reference`)));

    const test = document.createElement("button");
    test.className = "btn small";
    test.textContent = "Test";
    test.title = "Hear this voice read the line below.";
    test.addEventListener("click", () => testVoice(voice));

    const remove = document.createElement("button");
    remove.className = "btn small danger";
    remove.textContent = "Delete";
    remove.addEventListener("click", () => deleteVoice(voice));

    row.append(text, original, test, remove);
    list.appendChild(row);
  }
  drawVoicesBusy();
}

function testVoice(voice) {
  const line = voicesEl("voices-test-text").value.trim();
  if (!line) {
    voicesSay("Write a line to test with first.", "warn");
    return;
  }
  return voicesRun(`${voice.name} is reading the line… (the first time takes `
    + "about half a minute)", () => voicesPlay("POST", "/new-video/voice-preview", {
    voice_name: voice.id, voice_rate: 1, voice_volume: 1, text: line,
  }));
}

function deleteVoice(voice) {
  if (!window.confirm(`Delete the voice “${voice.name}”? Videos already `
      + "recorded with it keep their narration.")) return;
  return voicesRun(`Deleting ${voice.name}…`, async () => {
    await call("DELETE", `/voices/qwen3/${encodeURIComponent(voice.name)}`);
    voicesWin.voices = voicesWin.voices.filter((v) => v.name !== voice.name);
    drawVoicesList();
    voicesSay(`Deleted ${voice.name}.`);
  });
}

function drawVoicesTab() {
  for (const button of voicesEl("voices-tabs").querySelectorAll("button")) {
    button.classList.toggle("on", button.dataset.tab === voicesWin.tab);
  }
  voicesEl("voices-recording").hidden = voicesWin.tab !== "recording";
  voicesEl("voices-design").hidden = voicesWin.tab !== "design";
  voicesEl("voices-make").textContent = voicesWin.tab === "design"
    ? "Keep this voice" : "Make this voice";
  drawVoicesBusy();
}

function tryDesign() {
  const description = voicesEl("voices-description").value.trim();
  const text = voicesEl("voices-sample").value.trim();
  if (description.length < 3) {
    voicesSay("Describe how the voice should sound first.", "warn");
    return;
  }
  if (text.length < 3) {
    voicesSay("Give it something to read.", "warn");
    return;
  }
  return voicesRun("Making up the voice… (about a minute)", async () => {
    const draft = await call("POST", "/voices/qwen3/design", {
      description, text, language: voicesEl("voices-language").value || "english",
    });
    voicesWin.draft = draft.draft;
    const player = voicesEl("voices-draft");
    const headers = {};
    const key = apiKey();
    if (key) headers["x-api-key"] = key;
    const response = await fetch(`${API}/voices/qwen3/design/${draft.draft}`, { headers });
    if (!response.ok) throw new Error("the try could not be played");
    player.src = URL.createObjectURL(await response.blob());
    player.hidden = false;
    voicesSay("Like it? Name it and keep it. Not quite? “Hear it” again for "
      + "another try, or change the description.");
    await player.play();
  });
}

function makeVoice() {
  const name = voicesEl("voices-name").value.trim();
  const gender = voicesEl("voices-gender").value;
  if (!name) {
    voicesSay("Give the voice a name.", "warn");
    voicesEl("voices-name").focus();
    return;
  }
  if (voicesWin.tab === "design") {
    if (!voicesWin.draft) {
      voicesSay("Press “Hear it” first, and keep the try you like.", "warn");
      return;
    }
    return voicesRun(`Keeping ${name}…`, async () => {
      const voice = await call("POST", `/voices/qwen3/design/${voicesWin.draft}/keep`,
        { name, gender });
      voiceMade(voice);
    });
  }
  const take = voicesWin.take;
  const file = take
    ? new File([take], `microphone.${micExtension(take.type)}`, { type: take.type })
    : voicesEl("voices-file").files[0];
  if (!file) {
    voicesSay("Choose a recording, or record one with your microphone, first.", "warn");
    return;
  }
  return voicesRun("Listening to the recording and making the voice… (up to a "
    + "minute)", async () => {
    const body = new FormData();
    body.append("file", file);
    body.append("name", name);
    body.append("gender", gender);
    body.append("transcript", voicesEl("voices-transcript").value.trim());
    const headers = {};
    const key = apiKey();
    if (key) headers["x-api-key"] = key;
    const response = await fetch(`${API}/voices/qwen3/recording`,
      { method: "POST", headers, body });
    let payload = null;
    try { payload = await response.json(); } catch { /* not JSON */ }
    if (!response.ok) {
      throw new Error((payload && (payload.message || payload.detail)) || response.statusText);
    }
    voiceMade(payload.data);
  });
}

function voiceMade(voice) {
  voicesWin.voices = [...voicesWin.voices.filter((v) => v.name !== voice.name), voice]
    .sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  voicesWin.draft = "";
  voicesEl("voices-draft").hidden = true;
  voicesEl("voices-name").value = "";
  voicesEl("voices-file").value = "";
  voicesEl("voices-transcript").value = "";
  forgetTake();
  drawVoicesList();
  drawVoicesTab();
  voicesSay(`${voice.name} is ready. Press Test to hear it read the line, or `
    + "choose it under “Qwen3-TTS (local)”.");
}

function setupVoicesWindow() {
  voicesEl("voices-open").addEventListener("click", openVoicesWindow);
  voicesEl("voices-close").addEventListener("click", closeVoicesWindow);
  voicesEl("voices-try").addEventListener("click", tryDesign);
  voicesEl("voices-make").addEventListener("click", makeVoice);
  voicesEl("voices-record").addEventListener("click",
    () => (voicesWin.mic ? stopRecording() : startRecording()));
  // A chosen file replaces the take, and the other way round.
  voicesEl("voices-file").addEventListener("change", () => {
    if (voicesEl("voices-file").files.length) forgetTake();
  });
  for (const button of voicesEl("voices-tabs").querySelectorAll("button")) {
    button.addEventListener("click", () => {
      stopRecording();
      voicesWin.tab = button.dataset.tab;
      drawVoicesTab();
    });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !voicesEl("voices-modal").hidden && !voicesWin.busy) {
      event.stopImmediatePropagation();
      closeVoicesWindow();
    }
  }, true);
}
