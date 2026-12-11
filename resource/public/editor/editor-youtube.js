"use strict";

/* ---------- the user's own YouTube channels ----------

   Three places, one list of channels:

     - the Channels window (top bar): connect a channel, several of them, of
       different Google accounts; disconnect one; see and correct the videos
       that are on a channel;
     - the new-video form: the channel the video is for;
     - the YouTube panel: that channel again, to change, and the button that
       sends the finished video to it with the title, description, tags and
       thumbnail saved above.

   The channel of a video is kept with the video (by the server). Signing in
   happens at Google, in a tab of its own; the server keeps the sign-in,
   never this page. Sending takes minutes and runs on the server: the panel
   only watches, so it can be closed meanwhile.

   Loaded after editor.js (unlike the other modules): it uses `call`, `el`,
   `state`, `ui` and `publishBody` as soon as it runs. */

const yt = {
  info: null,       // GET /youtube
  watch: null,      // the timer following a sign-in or an upload
  shown: "",        // the channel whose videos the window lists
  page: "",         // the token of the next page of those videos
};

const ytUi = {
  // the YouTube panel
  setup: el("yt-setup"), body: el("yt-body"), channel: el("yt-channel"),
  channels: el("yt-channels"), channelNote: el("yt-channel-note"),
  privacy: el("yt-privacy"), whenField: el("yt-when-field"), when: el("yt-when"),
  kids: el("yt-kids"), synthetic: el("yt-synthetic"), locked: el("yt-locked"),
  send: el("yt-send"), sendNote: el("yt-send-note"), sent: el("yt-sent"),
  // the new-video form
  newField: el("new-channel-field"), newChannel: el("new-channel"),
  // the Channels window
  modal: el("channels-modal"), winSetup: el("channels-setup"),
  grid: el("channels-grid"), list: el("channels-list"),
  connect: el("channels-connect"), cancel: el("channels-cancel"),
  note: el("channels-note"),
  videosTitle: el("channels-videos-title"), videosNote: el("channels-videos-note"),
  videos: el("channels-videos"), more: el("channels-more"),
};

/** The channel last used, offered first for the next new video. */
const ytKey = "editor.youtube.channel";

function ytNote(node, text, kind) {
  node.className = kind ? `hint ${kind}` : "hint";
  node.textContent = text || "";
}

function ytQuery() {
  return state.taskId ? `?task_id=${encodeURIComponent(state.taskId)}` : "";
}

function ytChannels() { return (yt.info && yt.info.channels) || []; }

function ytName(channel) {
  return channel.handle ? `${channel.title} (${channel.handle})` : channel.title;
}

function ytMegabytes(bytes) { return `${Math.round((bytes || 0) / 1048576)} MB`; }

function ytVisibility(row) {
  if (row.publish_at) {
    return `Public on ${new Date(row.publish_at).toLocaleString()}`;
  }
  return { private: "Private", unlisted: "Unlisted", public: "Public" }[row.privacy]
    || row.privacy || "";
}

/** A list of the channels, after a first line that chooses none. */
function ytOptions(select, none, wanted) {
  select.innerHTML = "";
  const empty = document.createElement("option");
  empty.value = ""; empty.textContent = none;
  select.appendChild(empty);
  for (const channel of ytChannels()) {
    const option = document.createElement("option");
    option.value = channel.id; option.textContent = ytName(channel);
    select.appendChild(option);
  }
  select.value = ytChannels().some((channel) => channel.id === wanted) ? wanted : "";
}

/* ---------- the YouTube panel ---------- */

/** Where this video has been sent from here. */
function ytDrawSent(uploads) {
  ytUi.sent.innerHTML = "";
  for (const entry of [...(uploads || [])].reverse()) {
    const line = document.createElement("p");
    line.className = "hint";
    const link = document.createElement("a");
    link.href = entry.studio_url || entry.url;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = "open it in YouTube Studio";
    line.append(
      `Sent to ${entry.channel || "a channel"} on `
      + `${new Date((entry.at || 0) * 1000).toLocaleString()} `
      + `(${ytVisibility(entry).toLowerCase()}) — `, link, ".");
    ytUi.sent.appendChild(line);
  }
}

function ytDrawUpload(upload) {
  const status = (upload && upload.status) || "idle";
  const info = yt.info || {};
  ytUi.send.disabled = status === "uploading" || !ytUi.channel.value || !info.file;
  if (status === "uploading") {
    const share = upload.total ? Math.round(100 * (upload.sent || 0) / upload.total) : 0;
    ytNote(ytUi.sendNote, `Sending to ${upload.channel}… ${share}% of `
      + `${ytMegabytes(upload.total)}`, "pending");
  } else if (status === "failed") {
    ytNote(ytUi.sendNote, upload.message, "warn");
  } else if (status === "done") {
    ytNote(ytUi.sendNote, upload.message || "It is on the channel.",
      upload.message ? "warn" : "");
  } else if (!info.file) {
    ytNote(ytUi.sendNote, "This video has not been made yet; make it first.");
  } else if (!ytUi.channel.value) {
    ytNote(ytUi.sendNote, ytChannels().length
      ? "Choose the channel first." : "Connect a channel first.");
  } else {
    ytNote(ytUi.sendNote, "");
  }
}

function ytFillPanel() {
  const info = yt.info || {};
  ytUi.setup.hidden = Boolean(info.ready);
  ytUi.setup.textContent = info.setup_note || "";
  ytUi.body.hidden = !info.ready;
  if (!info.ready) return;
  ytOptions(ytUi.channel, ytChannels().length
    ? "Not chosen yet" : "No channel connected yet", info.channel_id || "");
  ytUi.locked.textContent = info.upload_locked_note || "";
  ytUi.locked.hidden = !info.upload_locked_note;
  ytDrawSent(info.uploads);
  ytDrawUpload(info.upload);
}

ytUi.channel.addEventListener("change", async () => {
  const id = ytUi.channel.value;
  if (id) localStorage.setItem(ytKey, id);
  ytNote(ytUi.channelNote, "");
  try {
    yt.info = await call("PUT",
      `/tasks/${encodeURIComponent(state.taskId)}/publish/channel`, { channel_id: id });
    ytFillAll();
  } catch (error) {
    ytNote(ytUi.channelNote, String(error.message || error), "warn");
  }
});

ytUi.privacy.addEventListener("change", () => {
  ytUi.whenField.hidden = ytUi.privacy.value !== "scheduled";
});

ytUi.send.addEventListener("click", async () => {
  const scheduled = ytUi.privacy.value === "scheduled";
  if (scheduled && !ytUi.when.value) {
    ytNote(ytUi.sendNote, "Choose the time to publish at.", "warn");
    return;
  }
  ytUi.send.disabled = true;
  ytNote(ytUi.sendNote, "Starting…", "pending");
  const task = encodeURIComponent(state.taskId);
  try {
    // What goes up is what is saved, so what is typed above is saved first.
    await call("PUT", `/tasks/${task}/publish`, publishBody());
    const upload = await call("POST", `/tasks/${task}/publish/upload`, {
      channel_id: ytUi.channel.value,
      privacy: scheduled ? "private" : ytUi.privacy.value,
      publish_at: scheduled ? ytUi.when.value : null,
      made_for_kids: ytUi.kids.checked,
      synthetic: ytUi.synthetic.checked,
    });
    ytDrawUpload(upload);
    ytFollow();
  } catch (error) {
    ytUi.send.disabled = false;
    ytNote(ytUi.sendNote, String(error.message || error), "warn");
  }
});

/* ---------- the new-video form ---------- */

function ytFillNewVideo() {
  const ready = Boolean(yt.info && yt.info.ready && ytChannels().length);
  // Nothing to choose from: the form stays as it was. The Channels window
  // is where a first channel is connected.
  ytUi.newField.hidden = !ready;
  ytOptions(ytUi.newChannel, "Not chosen yet",
    ytUi.newChannel.value || localStorage.getItem(ytKey) || "");
}

ytUi.newChannel.addEventListener("change", () => {
  if (ytUi.newChannel.value) localStorage.setItem(ytKey, ytUi.newChannel.value);
});

/* ---------- the Channels window ---------- */

function ytDrawSignin(signin) {
  const status = (signin && signin.status) || "idle";
  // The button is never locked while waiting: a sign-in Google refused, or
  // a tab that was closed, never comes back to say so. Pressing it again
  // starts over.
  ytUi.cancel.hidden = status !== "waiting";
  if (status === "waiting") {
    ytNote(ytUi.note, "Waiting for you to finish signing in at Google, in the "
      + "other tab. If that did not work out, stop waiting or connect again.",
      "pending");
  } else if (status === "idle" && ytUi.note.classList.contains("pending")) {
    ytNote(ytUi.note, "");
  } else if (status === "failed") {
    ytNote(ytUi.note, signin.message, "warn");
  } else if (status === "done" && signin.channel) {
    ytNote(ytUi.note, `${signin.channel.title} is connected.`);
  }
}

function ytChannelRow(channel) {
  const row = document.createElement("div");
  row.className = "channel-row";
  row.classList.toggle("current", channel.id === yt.shown);
  if (channel.picture) {
    const picture = document.createElement("img");
    picture.src = channel.picture; picture.alt = "";
    picture.referrerPolicy = "no-referrer";
    row.appendChild(picture);
  }
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = channel.title;
  if (channel.handle) {
    const handle = document.createElement("small");
    handle.textContent = channel.handle;
    name.appendChild(handle);
  }
  const remove = document.createElement("button");
  remove.className = "btn small"; remove.textContent = "Disconnect";
  remove.title = "Forget this channel here. Nothing on YouTube changes.";
  remove.addEventListener("click", async (event) => {
    event.stopPropagation();
    remove.disabled = true;
    try {
      await call("DELETE", `/youtube/channels/${encodeURIComponent(channel.id)}`);
      if (yt.shown === channel.id) yt.shown = "";
      ytNote(ytUi.note, `${channel.title} is disconnected.`);
      await ytRefresh();
    } catch (error) {
      remove.disabled = false;
      ytNote(ytUi.note, String(error.message || error), "warn");
    }
  });
  row.append(name, remove);
  row.addEventListener("click", () => ytShowVideos(channel.id));
  return row;
}

function ytFillWindow() {
  const info = yt.info || {};
  ytUi.winSetup.hidden = Boolean(info.ready);
  ytUi.winSetup.textContent = info.setup_note || "";
  ytUi.grid.hidden = !info.ready;
  if (!info.ready) return;
  if (!ytChannels().some((channel) => channel.id === yt.shown)) yt.shown = "";
  ytUi.list.innerHTML = "";
  for (const channel of ytChannels()) ytUi.list.appendChild(ytChannelRow(channel));
  if (!ytChannels().length) {
    const none = document.createElement("p");
    none.className = "hint";
    none.textContent = "No channel is connected yet.";
    ytUi.list.appendChild(none);
  }
  ytUi.connect.textContent = ytChannels().length
    ? "Connect another channel" : "Connect a channel";
  ytDrawSignin(info.signin);
  if (!yt.shown) {
    ytUi.videos.innerHTML = "";
    ytUi.more.hidden = true;
    ytUi.videosTitle.textContent = "Videos";
    ytNote(ytUi.videosNote, ytChannels().length
      ? "Click a channel to see the videos on it." : "");
  }
}

function ytField(label, node) {
  const field = document.createElement("div");
  field.className = "field";
  const caption = document.createElement("label");
  caption.textContent = label;
  field.append(caption, node);
  return field;
}

/** The form that corrects one video, shown under its line. */
function ytEditor(row, line) {
  const box = document.createElement("div");
  const title = document.createElement("input");
  title.type = "text"; title.value = row.title; title.maxLength = 100;
  const description = document.createElement("textarea");
  description.rows = 6; description.value = row.description;
  const tags = document.createElement("input");
  tags.type = "text"; tags.value = (row.tags || []).join(", ");
  const privacy = document.createElement("select");
  for (const [value, text] of [["private", "Private"], ["unlisted", "Unlisted"],
    ["public", "Public"]]) {
    const option = document.createElement("option");
    option.value = value; option.textContent = text;
    privacy.appendChild(option);
  }
  privacy.value = row.privacy || "private";

  const save = document.createElement("button");
  save.className = "btn primary small"; save.textContent = "Save on YouTube";
  const note = document.createElement("span");
  note.className = "hint";
  const buttons = document.createElement("div");
  buttons.className = "row";
  buttons.append(save, note);

  save.addEventListener("click", async () => {
    save.disabled = true;
    ytNote(note, "Saving…", "pending");
    const body = {
      title: title.value, description: description.value, tags: tags.value,
    };
    // Only when changed: sending "private" for a video with a time to
    // publish at would take that time away.
    if (privacy.value !== row.privacy) body.privacy = privacy.value;
    try {
      const updated = await call("PUT",
        `/youtube/channels/${encodeURIComponent(yt.shown)}`
        + `/videos/${encodeURIComponent(row.id)}`, body);
      updated.views = row.views;
      line.replaceWith(ytLine(updated));
    } catch (error) {
      save.disabled = false;
      ytNote(note, String(error.message || error), "warn");
    }
  });

  box.append(ytField("Title", title), ytField("Description", description),
    ytField("Tags, separated by commas", tags), ytField("Who can see it", privacy),
    buttons);
  return box;
}

function ytLine(row) {
  const line = document.createElement("div");
  line.className = "yt-video";
  const head = document.createElement("div");
  head.className = "head";
  if (row.picture) {
    const picture = document.createElement("img");
    picture.src = row.picture; picture.alt = ""; picture.loading = "lazy";
    head.appendChild(picture);
  }
  const what = document.createElement("div");
  what.className = "what";
  const link = document.createElement("a");
  link.href = row.url; link.target = "_blank"; link.rel = "noopener";
  link.textContent = row.title || "(no title)";
  const facts = document.createElement("p");
  facts.className = "hint";
  const views = row.views === null || row.views === undefined
    ? "" : ` · ${Number(row.views).toLocaleString()} views`;
  const date = row.published_at
    ? ` · ${new Date(row.published_at).toLocaleDateString()}` : "";
  facts.textContent = `${ytVisibility(row)}${views}${date}`;
  what.append(link, facts);
  const edit = document.createElement("button");
  edit.className = "btn small"; edit.textContent = "Edit";
  head.append(what, edit);
  line.appendChild(head);

  let form = null;
  edit.addEventListener("click", () => {
    if (form) { form.remove(); form = null; edit.textContent = "Edit"; return; }
    form = ytEditor(row, line);
    line.appendChild(form);
    edit.textContent = "Close";
  });
  return line;
}

async function ytLoadVideos(fresh) {
  const id = yt.shown;
  if (!id) return;
  if (fresh) { ytUi.videos.innerHTML = ""; yt.page = ""; }
  ytUi.more.hidden = true;
  ytNote(ytUi.videosNote, "Loading…", "pending");
  try {
    const page = yt.page ? `?page=${encodeURIComponent(yt.page)}` : "";
    const data = await call("GET",
      `/youtube/channels/${encodeURIComponent(id)}/videos${page}`);
    if (id !== yt.shown) return;  // another channel was clicked meanwhile
    for (const row of data.videos || []) ytUi.videos.appendChild(ytLine(row));
    yt.page = data.next || "";
    ytUi.more.hidden = !yt.page;
    ytNote(ytUi.videosNote, ytUi.videos.children.length
      ? "" : "This channel has no videos yet.");
  } catch (error) {
    ytNote(ytUi.videosNote, String(error.message || error), "warn");
  }
}

function ytShowVideos(id) {
  yt.shown = id;
  const channel = ytChannels().find((entry) => entry.id === id);
  ytUi.videosTitle.textContent = channel ? `Videos on ${channel.title}` : "Videos";
  for (const row of ytUi.list.querySelectorAll(".channel-row")) row.classList.remove("current");
  ytFillWindow();
  ytLoadVideos(true);
}

ytUi.more.addEventListener("click", () => ytLoadVideos(false));

ytUi.connect.addEventListener("click", async () => {
  // Opened now, inside the click: a tab opened after the answer comes back
  // is a pop-up, and the browser blocks it.
  const tab = window.open("about:blank", "_blank");
  try {
    const answer = await call("POST", "/youtube/signin");
    if (tab) tab.location = answer.url; else window.location.assign(answer.url);
    ytDrawSignin({ status: "waiting" });
    ytFollow();
  } catch (error) {
    if (tab) tab.close();
    ytNote(ytUi.note, String(error.message || error), "warn");
  }
});

ytUi.cancel.addEventListener("click", async () => {
  try {
    await call("DELETE", "/youtube/signin");
    clearInterval(yt.watch);
    ytNote(ytUi.note, "");
    await ytRefresh();
  } catch (error) {
    ytNote(ytUi.note, String(error.message || error), "warn");
  }
});

async function ytOpenWindow() {
  ytUi.modal.hidden = false;
  ytNote(ytUi.note, "");
  const info = await ytRefresh();
  if (info && (info.signin || {}).status === "waiting") ytFollow();
}

function ytCloseWindow() { ytUi.modal.hidden = true; }

el("channels-open").addEventListener("click", ytOpenWindow);
el("channels-close").addEventListener("click", ytCloseWindow);
ytUi.channels.addEventListener("click", ytOpenWindow);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !ytUi.modal.hidden) ytCloseWindow();
});

/* ---------- keeping the three places the same ---------- */

function ytFillAll() {
  ytFillPanel();
  ytFillNewVideo();
  if (!ytUi.modal.hidden) ytFillWindow();
}

async function ytRefresh() {
  try {
    yt.info = await call("GET", `/youtube${ytQuery()}`);
  } catch (error) {
    yt.info = { ready: false, setup_note: String(error.message || error) };
  }
  ytFillAll();
  return yt.info;
}

/** Ask again every two seconds while a sign-in or an upload is going on. */
function ytFollow() {
  clearInterval(yt.watch);
  yt.watch = setInterval(async () => {
    const info = await ytRefresh();
    const busy = info && ((info.signin || {}).status === "waiting"
      || (info.upload || {}).status === "uploading");
    if (!busy) clearInterval(yt.watch);
  }, 2000);
}

/* The panel and the form are opened by editor.js's own listeners, which run
   before these: by now `hidden` says whether they have just been opened. */
ui.publishToggle.addEventListener("click", async () => {
  if (ui.publishPanel.hidden) return;
  const info = await ytRefresh();
  if (info && (info.upload || {}).status === "uploading") ytFollow();
});
el("new-video").addEventListener("click", ytRefresh);
ytRefresh();
