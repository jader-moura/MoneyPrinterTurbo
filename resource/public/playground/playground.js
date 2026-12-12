"use strict";

/* ---------- the playground: a chat that draws pictures ----------

   A message is sent with the models, the picture style and the format chosen
   under the box. The server queues one picture per model and draws them one
   at a time; this page asks for the chat again every two seconds while any
   picture is still waiting. A picture is changed by pressing "Change this"
   under it and writing what to change: that message goes with the picture
   instead of a style (services/playground.py). */

const API = "/api/v1";
const el = (id) => document.getElementById(id);
const ui = {
  list: el("chat-list"), fresh: el("chat-new"), messages: el("messages"),
  empty: el("empty"), composer: el("composer"), prompt: el("prompt"),
  models: el("models"), styles: el("styles"), aspects: el("aspects"),
  serverNote: el("server-note"), down: el("down"), downText: el("down-text"), downRetry: el("down-retry"),
  ownStyle: el("own-style"), styleShown: el("style-shown"),
  charge: el("charge"), chargeOk: el("charge-ok"), chargeText: el("charge-text"),
  note: el("note"), send: el("send"), upload: el("upload"),
  uploadOpen: el("upload-open"), source: el("source"),
  sourceThumb: el("source-thumb"), sourceText: el("source-text"),
  sourceDrop: el("source-drop"), viewer: el("viewer"), viewerImg: el("viewer-img"),
};

const KEPT = "playground.choices";
const OWN = "__own__";
const state = {
  offer: { models: [], styles: [], aspects: [] },
  chats: [], chat: null, timer: null, sending: false,
  // What the next message is sent with.
  models: [], style: "", ownStyle: "", aspect: "16:9",
  // The picture the next message changes: one of this chat's, or a file.
  source: null,
};

function apiKey() {
  try { return localStorage.getItem("mpt_api_key") || ""; } catch { return ""; }
}

async function call(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  if (apiKey()) headers["x-api-key"] = apiKey();
  const response = await fetch(API + path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  let payload = null;
  try { payload = await response.json(); } catch { /* no body */ }
  if (!response.ok) {
    const detail = (payload && (payload.message || payload.detail)) || response.statusText;
    // The server puts a request id before its sentence; the sentence is enough.
    throw new Error(String(detail).replace(/^[0-9a-f-]{36}: /, ""));
  }
  return payload ? payload.data : null;
}

function pictureUrl(chatId, name) {
  return `${API}/playground/chats/${chatId}/pictures/${name}`;
}

function say(text, warn) {
  ui.note.className = warn ? "hint warn" : "hint";
  ui.note.textContent = text || "";
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function modelLabel(id) {
  const found = state.offer.models.find((one) => one.id === id);
  return found ? found.label : id;
}

function styleLabel(id) {
  const found = state.offer.styles.find((one) => one.id === id);
  return found ? found.label : id;
}

/* ---------- what the next message is sent with ---------- */

function remember() {
  try {
    localStorage.setItem(KEPT, JSON.stringify({
      models: state.models, style: state.style, ownStyle: state.ownStyle,
      aspect: state.aspect,
    }));
  } catch { /* private window */ }
}

function recall() {
  let kept = {};
  try { kept = JSON.parse(localStorage.getItem(KEPT) || "{}") || {}; } catch { kept = {}; }
  const offered = state.offer.models.map((one) => one.id);
  state.models = (kept.models || []).filter((id) => offered.includes(id));
  if (!state.models.length && state.offer.default_model) {
    state.models = [state.offer.default_model];
  }
  state.ownStyle = kept.ownStyle || "";
  state.style = kept.style === OWN || state.offer.styles.some((one) => one.id === kept.style)
    ? kept.style : "";
  state.aspect = state.offer.aspects.some((one) => one.id === kept.aspect)
    ? kept.aspect : "16:9";
}

function drawControls() {
  // The image server is what lists its models: while it is not running only
  // config.toml's is known, which looks like the others cannot be chosen.
  const server = state.offer.image_server || {};
  ui.serverNote.hidden = server.running !== false;
  if (server.running === false) {
    const local = state.offer.models.filter((one) => !one.paid).map((one) => one.label);
    ui.serverNote.textContent = server.url
      ? `The image server (${server.url}) is not running. Only `
        + `${local.join(", ") || "Google's paid models"} can be listed until it is `
        + "started, and local pictures will fail. Start it, then reload this page."
      : "No image server is set up in config.toml (openai_image_base_url).";
  }
  ui.models.innerHTML = "";
  if (!state.offer.models.length) {
    ui.models.appendChild(make("span", "hint warn",
      "No model: set up the image server in config.toml."));
  }
  for (const model of state.offer.models) {
    const chip = make("button", "chip" + (model.paid ? " paid" : ""), model.label);
    chip.type = "button";
    chip.classList.toggle("on", state.models.includes(model.id));
    chip.setAttribute("aria-pressed", String(state.models.includes(model.id)));
    chip.title = model.paid
      ? `${model.label}: charged per picture by Google.`
      : `${model.label}: drawn by the image server on this computer.`;
    chip.addEventListener("click", () => {
      if (state.models.includes(model.id)) {
        state.models = state.models.filter((id) => id !== model.id);
      } else if (state.models.length >= (state.offer.max_models || 4)) {
        say(`At most ${state.offer.max_models || 4} models at a time.`, true);
        return;
      } else {
        state.models = [...state.models, model.id];
      }
      remember();
      drawControls();
    });
    ui.models.appendChild(chip);
  }

  // Every picture style the app has, as the new-video form shows them, with
  // "no standard style" first and the user's own wording last.
  ui.styles.innerHTML = "";
  ui.styles.classList.toggle("off", Boolean(state.source));
  const cards = [
    { id: "", label: "No standard style", mark: "\u2014",
      title: "Your words are sent exactly as you write them." },
    ...state.offer.styles.map((style) => ({
      id: style.id, label: style.label, sample: `../editor/styles/${style.id}.jpg`,
      title: style.template.replace("{term}", "[your words]"),
    })),
    { id: OWN, label: "My own\u2026", mark: "\u270E",
      title: "Write your own style, with {term} where your words go." },
  ];
  for (const card of cards) {
    const button = make("button", "style-card" + (card.sample ? "" : " wide")
      + (state.style === card.id ? " on" : ""));
    button.type = "button";
    button.title = card.title;
    button.setAttribute("aria-label", card.sample ? `${card.label} style` : card.label);
    button.setAttribute("aria-pressed", String(state.style === card.id));
    if (card.sample) {
      const sample = make("img");
      sample.src = card.sample;
      sample.alt = "";
      sample.loading = "lazy";
      button.appendChild(sample);
    } else {
      button.appendChild(make("div", "blank", card.mark));
    }
    button.appendChild(make("span", "", card.label));
    button.addEventListener("click", () => {
      state.style = card.id;
      remember();
      drawControls();
      if (card.id === OWN) ui.ownStyle.focus();
    });
    ui.styles.appendChild(button);
  }
  const chosen = ui.styles.querySelector(".on");
  if (chosen && !drawControls.shown) {
    drawControls.shown = true;  // once: bring the remembered style into view
    chosen.scrollIntoView({ block: "nearest", inline: "center" });
  }
  ui.ownStyle.hidden = state.style !== OWN || Boolean(state.source);
  ui.ownStyle.value = state.ownStyle;
  const preset = state.offer.styles.find((one) => one.id === state.style);
  ui.styleShown.textContent = state.source
    ? "A picture is changed by what you write, as you write it: no style is added."
    : preset ? `Sent as: ${preset.template.replace("{term}", "[your words]")}`
    : state.style === OWN ? "" : "No standard style: your words are sent exactly as you write them.";

  ui.aspects.innerHTML = "";
  for (const aspect of state.offer.aspects) {
    const button = make("button", state.aspect === aspect.id ? "on" : "", aspect.id);
    button.type = "button";
    button.title = aspect.label;
    button.addEventListener("click", () => {
      state.aspect = aspect.id;
      remember();
      drawControls();
    });
    ui.aspects.appendChild(button);
  }

  const paid = state.models.filter((id) =>
    (state.offer.models.find((one) => one.id === id) || {}).paid);
  ui.charge.hidden = !paid.length;
  if (paid.length) {
    ui.chargeText.textContent = `${paid.map(modelLabel).join(" and ")} `
      + `${paid.length === 1 ? "is" : "are"} charged by Google for every picture. `
      + "I accept the charge for this message.";
  } else {
    ui.chargeOk.checked = false;
  }

  ui.source.hidden = !state.source;
  if (state.source) {
    ui.sourceThumb.src = state.source.url;
    ui.sourceText.textContent = state.source.upload
      ? "Changing your picture: write what to change."
      : "Changing this picture: write what to change.";
  }
  ui.prompt.placeholder = state.source
    ? "What should change in the picture? e.g. make it night, with rain"
    : "What should the picture show? Enter sends, Shift+Enter makes a new line.";
  ui.send.textContent = state.source ? "Change" : "Draw";
}

function setSource(source) {
  state.source = source;
  drawControls();
  ui.prompt.focus();
}

/* ---------- the chat list ---------- */

function drawChats() {
  ui.list.innerHTML = "";
  for (const row of state.chats) {
    const item = make("div", "chat-row" + (state.chat && state.chat.id === row.id ? " on" : ""));
    if (row.cover) {
      const cover = make("img", "cover");
      cover.src = pictureUrl(row.id, row.cover);
      cover.alt = "";
      item.appendChild(cover);
    } else {
      item.appendChild(make("div", "cover"));
    }
    const name = make("div", "name");
    name.appendChild(make("b", "", row.title));
    name.appendChild(make("span", "", `${row.pictures} picture${row.pictures === 1 ? "" : "s"}`));
    item.appendChild(name);
    const drop = make("button", "btn small danger", "Delete");
    drop.title = "Deletes this chat and its pictures. This cannot be undone.";
    let armed = false;
    drop.addEventListener("click", async (event) => {
      event.stopPropagation();
      if (!armed) {
        // Asked twice instead of a browser dialog: the second press deletes.
        armed = true;
        drop.textContent = "Really delete?";
        drop.style.visibility = "visible";
        setTimeout(() => { armed = false; drop.textContent = "Delete"; drop.style.visibility = ""; }, 3000);
        return;
      }
      try {
        const data = await call("DELETE", `/playground/chats/${row.id}`);
        state.chats = data.chats;
        if (state.chat && state.chat.id === row.id) {
          state.chat = null;
          setSource(null);
          drawChat();
        }
        drawChats();
      } catch (error) {
        say(error.message, true);
      }
    });
    item.appendChild(drop);
    item.addEventListener("click", () => openChat(row.id));
    ui.list.appendChild(item);
  }
}

async function refreshChats() {
  try {
    const data = await call("GET", "/playground");
    state.chats = data.chats;
    drawChats();
  } catch { /* the list is a nicety; the chat itself says what is wrong */ }
}

/* ---------- one chat ---------- */

function busy(chat) {
  return Boolean(chat) && chat.messages.some((message) =>
    message.results.some((result) => result.status === "waiting" || result.status === "drawing"));
}

function resultCard(chat, message, result) {
  const card = make("div", "result");
  const frame = make("div", "frame");
  if (result.status === "done") {
    const picture = make("img");
    picture.src = pictureUrl(chat.id, result.picture);
    picture.alt = message.prompt;
    picture.loading = "lazy";
    picture.addEventListener("click", () => view(picture.src));
    frame.appendChild(picture);
  } else if (result.status === "failed") {
    frame.appendChild(make("div", "failed", result.error || "It could not be drawn."));
  } else {
    const wait = make("div", "wait");
    wait.appendChild(make("div", "spin"));
    wait.appendChild(make("div", "", result.status === "drawing"
      ? "Drawing…" : "Waiting for its turn…"));
    frame.appendChild(wait);
  }
  card.appendChild(frame);

  const foot = make("div", "foot");
  foot.appendChild(make("span", "who", modelLabel(result.model)));
  if (result.seconds != null && result.status !== "waiting") {
    const size = result.width ? ` · ${result.width}×${result.height}` : "";
    foot.appendChild(make("span", "took", `${result.seconds} s${size}`));
  }
  if (result.status === "done") {
    const change = make("button", "btn small", "Change this");
    change.title = "The next message changes this picture: write what to change.";
    change.addEventListener("click", () => setSource({
      picture: result.picture, url: pictureUrl(chat.id, result.picture),
    }));
    foot.appendChild(change);
    const save = make("a", "btn small", "Download");
    save.href = pictureUrl(chat.id, result.picture);
    save.download = `playground-${result.picture}`;
    foot.appendChild(save);
  }
  card.appendChild(foot);

  const sent = make("details");
  sent.appendChild(make("summary", "", "What was sent"));
  sent.appendChild(make("p", "", result.sent || ""));
  if (result.caption) {
    sent.appendChild(make("p", "label", "Written out for the model as:"));
    sent.appendChild(make("p", "", result.caption));
  }
  card.appendChild(sent);
  return card;
}

function messageBlock(chat, message) {
  const block = make("div", "message");
  const said = make("div", "said");
  said.appendChild(make("p", "", message.prompt));
  const tags = make("div", "tags");
  if (message.from) {
    const from = make("img", "from");
    from.src = pictureUrl(chat.id, message.from);
    from.alt = "";
    from.title = "The picture this message changed";
    from.addEventListener("click", () => view(from.src));
    tags.appendChild(from);
    tags.appendChild(make("span", "tag", message.uploaded ? "changing your picture" : "changing a picture"));
  } else {
    tags.appendChild(make("span", "tag", message.own_style
      ? "own style" : message.style ? styleLabel(message.style) : "no style"));
  }
  tags.appendChild(make("span", "tag", message.aspect));
  const again = make("button", "btn small", "Use again");
  again.title = "Puts these words and choices back in the box, to send again or change.";
  again.addEventListener("click", () => {
    ui.prompt.value = message.prompt;
    const offered = state.offer.models.map((one) => one.id);
    const models = message.results.map((one) => one.model).filter((id) => offered.includes(id));
    if (models.length) state.models = models;
    state.aspect = message.aspect;
    if (message.from) {
      state.source = { picture: message.from, url: pictureUrl(chat.id, message.from) };
    } else {
      state.source = null;
      state.style = message.own_style ? OWN : message.style || "";
      if (message.own_style) state.ownStyle = message.own_style;
    }
    remember();
    drawControls();
    ui.prompt.focus();
  });
  tags.appendChild(again);
  said.appendChild(tags);
  block.appendChild(said);

  const results = make("div", "results" + (message.results.length === 1 ? " one" : ""));
  for (const result of message.results) results.appendChild(resultCard(chat, message, result));
  block.appendChild(results);
  return block;
}

function drawChat(keepPlace) {
  const chat = state.chat;
  const atEnd = ui.messages.scrollHeight - ui.messages.scrollTop - ui.messages.clientHeight < 80;
  ui.messages.innerHTML = "";
  if (!chat || !chat.messages.length) {
    ui.messages.appendChild(ui.empty);
    return;
  }
  for (const message of chat.messages) ui.messages.appendChild(messageBlock(chat, message));
  if (!keepPlace || atEnd) ui.messages.scrollTop = ui.messages.scrollHeight;
}

function follow() {
  clearTimeout(state.timer);
  if (!busy(state.chat)) return;
  state.timer = setTimeout(async () => {
    const id = state.chat && state.chat.id;
    if (!id) return;
    try {
      const fresh = await call("GET", `/playground/chats/${id}`);
      if (!state.chat || state.chat.id !== id) return;
      const before = JSON.stringify(state.chat.messages);
      state.chat = fresh;
      if (JSON.stringify(fresh.messages) !== before) drawChat(true);
      if (!busy(fresh)) refreshChats();
    } catch { /* asked again in two seconds */ }
    follow();
  }, 2000);
}

async function openChat(id) {
  try {
    state.chat = await call("GET", `/playground/chats/${id}`);
    try { localStorage.setItem("playground.chat", id); } catch { /* private window */ }
  } catch (error) {
    state.chat = null;
    say(error.message, true);
  }
  state.source = null;
  drawControls();
  drawChats();
  drawChat();
  follow();
}

/* ---------- sending ---------- */

async function send() {
  if (state.sending) return;
  const prompt = ui.prompt.value.trim();
  if (!prompt) { say("Write what the picture should show.", true); return; }
  if (!state.models.length) { say("Choose a model to draw with.", true); return; }
  if (!ui.charge.hidden && !ui.chargeOk.checked) {
    say("Tick the box about Google's charge, or untick the paid model.", true);
    return;
  }
  state.sending = true;
  ui.send.disabled = true;
  say("");
  try {
    if (!state.chat) {
      state.chat = await call("POST", "/playground/chats");
      try { localStorage.setItem("playground.chat", state.chat.id); } catch { /* private window */ }
    }
    const body = {
      prompt, models: state.models, aspect: state.aspect,
      confirm_charge: ui.chargeOk.checked,
    };
    if (state.source && state.source.upload) body.upload = state.source.upload;
    else if (state.source) body.from_picture = state.source.picture;
    else if (state.style === OWN) body.template = ui.ownStyle.value.trim();
    else body.style = state.style;
    state.chat = await call("POST", `/playground/chats/${state.chat.id}/messages`, body);
    ui.prompt.value = "";
    ui.chargeOk.checked = false;
    state.source = null;
    drawControls();
    drawChat();
    refreshChats();
    follow();
  } catch (error) {
    say(error.message, true);
  } finally {
    state.sending = false;
    ui.send.disabled = false;
  }
}

ui.composer.addEventListener("submit", (event) => { event.preventDefault(); send(); });
ui.prompt.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    send();
  }
});
ui.ownStyle.addEventListener("input", () => { state.ownStyle = ui.ownStyle.value; remember(); });
ui.sourceDrop.addEventListener("click", () => setSource(null));
ui.fresh.addEventListener("click", () => {
  state.chat = null;
  try { localStorage.removeItem("playground.chat"); } catch { /* private window */ }
  state.source = null;
  drawControls();
  drawChats();
  drawChat();
  ui.prompt.focus();
});

ui.uploadOpen.addEventListener("click", () => ui.upload.click());
ui.upload.addEventListener("change", () => {
  const file = ui.upload.files[0];
  ui.upload.value = "";
  if (!file) return;
  if (file.size > 16 * 1024 * 1024) { say("That picture is larger than 16 MB.", true); return; }
  const reader = new FileReader();
  reader.onload = () => setSource({ upload: String(reader.result), url: String(reader.result) });
  reader.onerror = () => say("That file could not be read.", true);
  reader.readAsDataURL(file);
});

function view(url) {
  ui.viewerImg.src = url;
  ui.viewer.hidden = false;
}
ui.viewer.addEventListener("click", () => { ui.viewer.hidden = true; });
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") ui.viewer.hidden = true;
});

/* ---------- start ---------- */

async function start() {
  ui.down.hidden = true;
  let data;
  try {
    data = await call("GET", "/playground");
  } catch (error) {
    // Without this answer there are no models and no styles to choose from,
    // so say why in the middle of the page instead of showing empty controls.
    ui.messages.innerHTML = "";
    ui.messages.appendChild(ui.down);
    ui.down.hidden = false;
    ui.composer.hidden = true;
    ui.downText.textContent = /not found/i.test(error.message)
      ? "The app that is running was started before the playground was added. "
        + "Stop it and start it again, then press Try again."
      : `The app did not answer (${error.message}). Start it, then press Try again.`;
    return;
  }
  ui.composer.hidden = false;
  state.offer = data;
  state.chats = data.chats;
  recall();
  drawControls();
  drawChats();
  drawChat();
  let last = "";
  try { last = localStorage.getItem("playground.chat") || ""; } catch { last = ""; }
  if (last && state.chats.some((row) => row.id === last)) await openChat(last);
}
ui.downRetry.addEventListener("click", start);
start();
