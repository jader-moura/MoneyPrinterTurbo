"use strict";

/* ---------- the sound, on the timeline ----------

   The music's level was a slider in the Sound panel and nothing else about
   it could be set. Here it is on the Music track, as in any editor:

   * a line across the bar is how loud the music is; drag it up or down;
   * a handle at each end is how long it takes to come in and to go out;
     drag it along the track.

   Both are saved when the pointer is let go, and the preview plays them. A
   video with a Finish look is mixed with them; the plain renderer has the
   level but no fades.

   An impact and an ambience made by hand also have a level of their own, set
   in their panel (editor-direction.js) and heard in the preview.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

/* The loudest the music line goes: the top of the bar. The slider in the
   Sound panel goes to 1, but above half the music buries the voice, and a
   line that could reach 1 would spend its useful range in the bottom fifth. */
const MUSIC_LINE_TOP = 0.6;

function musicEditable() {
  const music = state.music;
  return !!music && !music.external && !!music.track && canEdit();
}

function musicFades() {
  const music = state.music || {};
  const fadeIn = Number(music.fade_in);
  const fadeOut = Number(music.fade_out);
  return {
    in: Number.isFinite(fadeIn) ? Math.max(0, fadeIn) : 0,
    out: Number.isFinite(fadeOut) ? Math.max(0, fadeOut) : 3,
  };
}

/** What the fades multiply the music by at this moment: 0 to 1. */
function musicFade(at) {
  const music = state.music;
  if (!music || music.external) return 1;
  const fades = musicFades();
  const total = projectTotal();
  let level = 1;
  if (fades.in > 0) level *= unit(at / fades.in);
  if (fades.out > 0 && total > 0) level *= unit((total - at) / fades.out);
  return level;
}

async function saveMusicSetting(body, said) {
  try {
    const music = await call(
      "PUT", `/tasks/${encodeURIComponent(state.taskId)}/music`, body);
    state.music = music || null;
    syncMusicBed();
    drawMusicTrack();
    if (said) say(said);
  } catch (error) {
    drawMusicTrack();
    say(String(error.message || error), "error");
  }
}

/** Put the level line and the two fade handles on the music bar. */
function decorateMusicBar(bar) {
  const music = state.music;
  if (!music || music.external || !music.track) return;
  const px = state.pxPerSecond;
  const total = projectTotal();
  const fades = musicFades();
  const heightOf = () => Math.max(1, bar.clientHeight);
  const topOf = (volume) => (1 - unit(volume / MUSIC_LINE_TOP)) * 100;

  // The shape the level takes over the video: up, along, down.
  const shape = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  shape.setAttribute("class", "music-shape");
  shape.setAttribute("preserveAspectRatio", "none");
  const line = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
  shape.appendChild(line);
  bar.appendChild(shape);
  const drawShape = (volume, fadeIn, fadeOut) => {
    const wide = Math.max(1, timelineWidth());
    const y = topOf(volume);
    shape.setAttribute("viewBox", `0 0 ${wide} 100`);
    line.setAttribute("points",
      `0,${fadeIn > 0 ? 100 : y} ${fadeIn * px},${y} `
      + `${wide - fadeOut * px},${y} ${wide},${fadeOut > 0 ? 100 : y}`);
  };
  drawShape(music.volume || 0, fades.in, fades.out);

  const level = document.createElement("div");
  level.className = "music-level";
  level.style.top = `${topOf(music.volume || 0)}%`;
  level.title = `Music level ${Math.round((music.volume || 0) * 100)}%. `
    + "Drag up or down to change it.";
  bar.appendChild(level);

  const handle = (side) => {
    const node = document.createElement("div");
    node.className = `music-fade ${side}`;
    const seconds = side === "in" ? fades.in : fades.out;
    node.style[side === "in" ? "left" : "right"] = `${seconds * px}px`;
    node.title = (side === "in" ? "The music comes in over " : "The music goes out over ")
      + `${seconds.toFixed(1)}s. Drag along the track to change it.`;
    bar.appendChild(node);
    return node;
  };
  const fadeIn = handle("in");
  const fadeOut = handle("out");
  if (!musicEditable()) return;

  // A drag must not also be the click that opens the Sound panel.
  const quiet = (event) => { event.stopPropagation(); event.preventDefault(); };
  for (const node of [level, fadeIn, fadeOut]) node.addEventListener("click", quiet);

  level.addEventListener("pointerdown", (event) => {
    quiet(event);
    const startY = event.clientY;
    const from = Number(music.volume) || 0;
    let volume = from;
    const onMove = (move) => {
      volume = unit(from - ((move.clientY - startY) / heightOf()) * MUSIC_LINE_TOP);
      volume = Math.min(MUSIC_LINE_TOP, Math.round(volume * 100) / 100);
      level.style.top = `${topOf(volume)}%`;
      drawShape(volume, fades.in, fades.out);
      // Heard while it is dragged.
      state.musicLevel = volume;
      applyMusicLevel();
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      if (Math.abs(volume - from) < 0.005) { drawMusicTrack(); return; }
      saveMusicSetting({ volume }, `Music level ${Math.round(volume * 100)}%.`);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  });

  const dragFade = (node, side) => node.addEventListener("pointerdown", (event) => {
    quiet(event);
    const startX = event.clientX;
    const from = side === "in" ? fades.in : fades.out;
    const longest = Math.min(Number(music.longest_fade) || 20, total / 2);
    let seconds = from;
    const onMove = (move) => {
      const by = (move.clientX - startX) / px;
      seconds = Math.max(0, Math.min(longest, from + (side === "in" ? by : -by)));
      seconds = Math.round(seconds * 10) / 10;
      node.style[side === "in" ? "left" : "right"] = `${seconds * px}px`;
      drawShape(music.volume || 0, side === "in" ? seconds : fades.in,
        side === "out" ? seconds : fades.out);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      if (Math.abs(seconds - from) < 0.05) { drawMusicTrack(); return; }
      saveMusicSetting(side === "in" ? { fade_in: seconds } : { fade_out: seconds },
        side === "in" ? `The music comes in over ${seconds.toFixed(1)}s.`
          : `The music goes out over ${seconds.toFixed(1)}s.`);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  });
  dragFade(fadeIn, "in");
  dragFade(fadeOut, "out");
}

/* ---------- the level of one impact or ambience ---------- */

/** dB as a factor a player's volume can be multiplied by. A player cannot
    go above its full volume, so a boost is heard in the render only. */
function levelFactor(decibels) {
  const level = Number(decibels) || 0;
  return Math.min(1, Math.pow(10, level / 20));
}

/** The level of the ambience of this kind that is sounding at `at`. */
function bedLevelAt(kind, at) {
  const found = state.direction;
  for (const item of (found && found.items) || []) {
    if (item.kind === "ambience" && item.sound === kind && item.start !== null
        && item.start <= at && at <= item.end) {
      return levelFactor(item.level);
    }
  }
  return 1;
}

/** The "Level" slider of an impact's or an ambience's panel. */
function drawLevelField(box, item) {
  const range = (state.direction && state.direction.level_range) || [-18, 6];
  const wrap = document.createElement("div");
  wrap.className = "field";
  const caption = document.createElement("label");
  const input = document.createElement("input");
  input.type = "range";
  input.min = String(range[0]);
  input.max = String(range[1]);
  input.step = "1";
  input.value = String(Number(item.level) || 0);
  const show = () => {
    const level = Number(input.value);
    caption.textContent = "Level: " + (level === 0 ? "as usual"
      : `${level > 0 ? "+" : ""}${level} dB`);
  };
  show();
  input.addEventListener("input", () => { item.level = Number(input.value); show(); });
  wrap.append(caption, input);
  box.appendChild(wrap);
  if (range[1] > 0) {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = "Quieter is heard in this preview; louder than usual "
      + "is heard in the finished video only.";
    box.appendChild(note);
  }
}

/* ---------- sound effects ----------

   A catalogue to choose from: the sounds the app makes itself (whoosh,
   riser, heartbeat…) and any recorded file put in the storage/sfx folder.
   Each can be listened to before it is used. On the timeline a sound is
   placed by its point, which is where a riser ends and a boom begins; the
   preview starts it early by as much as it leads up to that point. */

const soundCatalogue = { sounds: null, folder: "", loading: null };
const soundAudition = { audio: null, name: "" };
/* The players of the effects on the timeline, by the piece's place. */
const effectPlayers = new Map();

function soundUrl(name) {
  return `${API}/sound-effects/play?name=${encodeURIComponent(name)}`;
}

/** Read the catalogue once; `again` reads it anew (a file was just added). */
function loadSoundEffects(again) {
  if (soundCatalogue.loading && !again) return soundCatalogue.loading;
  soundCatalogue.loading = call("GET", "/sound-effects").then((data) => {
    soundCatalogue.sounds = (data && data.sounds) || [];
    soundCatalogue.folder = (data && data.folder) || "";
    return soundCatalogue.sounds;
  }).catch((error) => {
    soundCatalogue.loading = null;
    throw error;
  });
  return soundCatalogue.loading;
}

/** Play a sound of the catalogue once, or stop it if it is the one playing. */
function auditionSound(name) {
  const playing = soundAudition.audio && !soundAudition.audio.paused
    && soundAudition.name === name;
  if (soundAudition.audio) soundAudition.audio.pause();
  if (playing) return;
  // The video's own sound would cover it.
  if (state.playing) stop();
  soundAudition.audio = new Audio(soundUrl(name));
  soundAudition.name = name;
  soundAudition.audio.play().catch(() => {});
}

/** The list a sound effect is chosen from, in a piece's panel. */
function drawSoundPicker(box, item, changed) {
  const list = document.createElement("div");
  list.className = "sfx-list";
  box.appendChild(list);
  const draw = () => {
    list.innerHTML = "";
    const sounds = soundCatalogue.sounds;
    if (!sounds) {
      const wait = document.createElement("p");
      wait.className = "hint";
      wait.textContent = "Loading the sounds…";
      list.appendChild(wait);
      return;
    }
    let group = "";
    for (const sound of sounds) {
      if (sound.group !== group) {
        group = sound.group;
        const head = document.createElement("div");
        head.className = "sfx-group";
        head.textContent = group;
        list.appendChild(head);
      }
      const row = document.createElement("div");
      row.className = "sfx-row" + (sound.name === item.sound ? " chosen" : "");
      const hear = button("▶", "small sfx-hear", (event) => {
        event.stopPropagation();
        auditionSound(sound.name);
      });
      hear.title = "Listen to it";
      const name = document.createElement("span");
      name.className = "sfx-name";
      name.textContent = sound.label;
      const long = document.createElement("span");
      long.className = "sfx-long";
      long.textContent = `${Number(sound.seconds).toFixed(1)}s`
        + (sound.lands > 0 ? " · leads in" : "");
      row.title = (sound.lands > 0
        ? "It leads up to the moment it is put on, and ends there."
        : "It starts on the moment it is put on.")
        + (sound.credit ? `\n${sound.credit}` : "");
      row.append(hear, name, long);
      row.addEventListener("click", () => {
        item.sound = sound.name;
        item.label = sound.label;
        draw();
        changed();
      });
      list.appendChild(row);
    }
    const more = document.createElement("p");
    more.className = "hint";
    more.textContent = "Your own recordings: put .wav or .mp3 files in "
      + `${soundCatalogue.folder || "storage/sfx"} and they are listed here. `;
    const again = document.createElement("a");
    again.href = "#";
    again.textContent = "Look again";
    again.addEventListener("click", (event) => {
      event.preventDefault();
      soundCatalogue.sounds = null;
      draw();
      loadSoundEffects(true).then(draw, draw);
    });
    more.appendChild(again);
    list.appendChild(more);
  };
  draw();
  if (!soundCatalogue.sounds) loadSoundEffects().then(draw, draw);
}

function stopEffects() {
  for (const audio of effectPlayers.values()) audio.pause();
}

/** Play the sound effects the playhead has just passed, each from where the
    playhead finds it. `before` is where the playhead was a frame ago. */
function playEffects(found, before, at) {
  const effects = (found && found.effects) || [];
  if (!state.playing || !effects.length) { stopEffects(); return; }
  const jumped = at < before || at - before > 0.5;
  if (jumped) stopEffects();
  effects.forEach((effect, number) => {
    const into = at - effect.start;
    const heard = Number(effect.heard) || effect.seconds;
    const key = `${number}:${effect.name}`;
    let audio = effectPlayers.get(key);
    // One cut shorter stops where it was cut.
    if (audio && !audio.paused && heard < effect.seconds && into >= heard) audio.pause();
    const starting = !jumped && effect.start > before && effect.start <= at;
    const under = jumped && into >= 0 && into < heard - 0.1;
    if (!starting && !under) return;
    if (!audio) {
      audio = new Audio(soundUrl(effect.name));
      audio.preload = "auto";
      effectPlayers.set(key, audio);
    }
    // A recorded file is brought to the common level in the render; here it
    // can only be turned down, a player has no more than its full volume.
    audio.volume = levelFactor((Number(effect.level) || 0) + (Number(effect.gain_db) || 0));
    try { audio.currentTime = Math.max(0, into); } catch { /* not loaded yet */ }
    audio.play().catch(() => {});
  });
}

/** Forget the players when the direction changes: the pieces have moved. */
function forgetEffects() {
  stopEffects();
  effectPlayers.clear();
}
