"use strict";

/* ---------- waveforms ----------

   The Voice and Music tracks show the sound itself, drawn over their bars:
   where a sentence really starts, where the narrator stops for breath, where
   the music swells. The server sends the shape (waveform.py): how loud the
   file is forty times a second, from 0 to 100.

   A long video at full zoom is hundreds of thousands of pixels wide, more
   than a canvas can be. So each canvas is only as wide as the window onto
   the timeline, sits where that window is scrolled to, and is drawn again
   when the timeline is scrolled, zoomed or redrawn.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/* What has been read: `key` says which file, so one that changed is read again. */
const waves = {
  voice: { key: "", data: null, loading: "" },
  music: { key: "", data: null, loading: "" },
};
let waveFrame = 0;

function voiceWaveKey() {
  // The address the player has: it changes when the narration is recorded
  // again, a line is taken again or a pause is spliced in.
  return state.taskId && ui.narration.getAttribute("src")
    ? `${state.taskId}|${ui.narration.src}` : "";
}

function musicWaveKey() {
  const music = state.music;
  const name = music && !music.external ? String(music.track || "") : "";
  return name && name !== RANDOM_MUSIC ? name : "";
}

/** Make sure the shape for `key` is read; draw when it arrives. */
function wantWave(which, key, path) {
  const wave = waves[which];
  if (wave.key === key || wave.loading === key) return;
  if (!key) { wave.key = ""; wave.data = null; return; }
  wave.loading = key;
  call("GET", path).then((data) => {
    if (wave.loading !== key) return;
    wave.key = key;
    wave.data = data && Array.isArray(data.peaks) && data.peaks.length ? data : null;
  }).catch(() => {
    // An older server, or a file that cannot be read: the track stays as it was.
    if (wave.loading !== key) return;
    wave.key = key;
    wave.data = null;
  }).finally(() => {
    if (wave.loading === key) wave.loading = "";
    scheduleWaves();
  });
}

/** Draw one track's shape on a canvas laid over it. `repeats` tiles the file
    along the video, as the music is looped in it. */
function drawWave(track, wave, colour, until, repeats) {
  let canvas = track.querySelector("canvas.wave");
  if (!wave.data || until <= 0) {
    if (canvas) canvas.remove();
    return;
  }
  if (!canvas) {
    canvas = document.createElement("canvas");
    canvas.className = "wave";
    track.appendChild(canvas);
  }
  const px = state.pxPerSecond;
  const left = ui.scroll.scrollLeft;
  const width = Math.max(1, ui.scroll.clientWidth);
  const height = Math.max(1, track.clientHeight);
  const ratio = window.devicePixelRatio || 1;
  canvas.style.left = left + "px";
  canvas.style.width = width + "px";
  canvas.style.height = height + "px";
  if (canvas.width !== Math.round(width * ratio)) canvas.width = Math.round(width * ratio);
  if (canvas.height !== Math.round(height * ratio)) canvas.height = Math.round(height * ratio);

  const context = canvas.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.clearRect(0, 0, width, height);
  context.fillStyle = colour;
  const peaks = wave.data.peaks;
  const perSecond = wave.data.per_second || 40;
  const room = height - 8;
  // Media clips move what is after them along, and the sound waits while one
  // plays: nothing is drawn under it (editor-media.js).
  const clips = mediaClips();
  const end = Math.min(width, tx(until, true, clips) - left);
  for (let x = 0; x < end; x += 1) {
    if (clips.length && insideMedia(left + x + 0.5, clips)) continue;
    // The loudest moment among the ones this pixel stands for.
    const from = Math.floor(timeAtX(left + x, clips) * perSecond);
    const to = Math.max(from + 1, Math.floor(timeAtX(left + x + 1, clips) * perSecond));
    let loud = 0;
    for (let at = from; at < to; at += 1) {
      const index = repeats ? at % wave.data.peaks.length : at;
      if (index >= peaks.length) break;
      if (peaks[index] > loud) loud = peaks[index];
    }
    if (!loud) continue;
    const tall = Math.max(1, (loud / 100) * room);
    context.fillRect(x, height - 4 - tall, 1, tall);
  }
}

function drawWaves() {
  if (!state.taskId) return;
  wantWave("voice", voiceWaveKey(),
    `/tasks/${encodeURIComponent(state.taskId)}/waveform`);
  const track = musicWaveKey();
  wantWave("music", track, `/music/${encodeURIComponent(track)}/waveform`);
  drawWave(ui.audioTrack, waves.voice.key === voiceWaveKey() ? waves.voice : { data: null },
    "rgba(255, 255, 255, .34)", narrationLength(), false);
  drawWave(ui.musicLane, waves.music.key === track && track ? waves.music : { data: null },
    "rgba(190, 255, 215, .3)", projectTotal(), true);
}

/** Draw on the next frame: scrolling fires far more often than that. */
function scheduleWaves() {
  if (waveFrame) return;
  waveFrame = requestAnimationFrame(() => {
    waveFrame = 0;
    drawWaves();
  });
}

/** Called once by editor.js when its `ui` is ready. */
function initWaves() {
  ui.scroll.addEventListener("scroll", scheduleWaves, { passive: true });
  window.addEventListener("resize", scheduleWaves);
  // The player reports a new file a moment after it is given one.
  ui.narration.addEventListener("loadedmetadata", scheduleWaves);
}
