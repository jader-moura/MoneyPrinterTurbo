"use strict";

/* ---------- a locator map on a scene ----------

   A scene can show a map of where the story is ("Roanoke Island, North
   Carolina") in place of a picture. That used to be written in a scene plan,
   with a latitude and a longitude. Here it is asked for by name: type the
   place, pick it from what is found, say how wide a view, and the scene shows
   the map.

   The names come from the map's own data (towns and countries). A place it
   does not know can be given as "latitude, longitude", and the answer says
   where that is before anything is drawn.

   The map replaces the scene's picture, which stays under "Earlier media",
   and the scene is locked so redrawing the pictures leaves the map alone.

   Loaded before editor.js and only declares functions (see
   editor-direction.js). */

const MAP_ZOOMS = {
  city: "A city (120 km across)",
  area: "An area (400 km)",
  region: "A region (900 km)",
  country: "A country (2,200 km)",
  continent: "A continent (6,500 km)",
  world: "The world",
};

/* What is typed in the open map form, kept while the panel is redrawn. */
const mapForm = { scene: "", query: "", place: null, label: "", sublabel: "", zoom: "area",
  found: [], searching: 0, note: "" };

function resetMapForm(scene) {
  Object.assign(mapForm, { scene: scene.id, query: "", place: null, label: "",
    sublabel: "", zoom: "area", found: [], note: "" });
}

/** Look the typed name up, a moment after the typing stops. */
function findMapPlaces(redraw) {
  clearTimeout(mapForm.searching);
  const typed = mapForm.query.trim();
  if (typed.length < 2) { mapForm.found = []; mapForm.note = ""; redraw(); return; }
  mapForm.searching = setTimeout(async () => {
    try {
      const data = await call("GET", `/maps/places?q=${encodeURIComponent(typed)}`);
      if (mapForm.query.trim() !== typed) return;
      mapForm.found = (data && data.places) || [];
      mapForm.note = mapForm.found.length ? ""
        : "No town or country by that name in the map data. Type its latitude "
          + "and longitude instead, like 39.46, -77.96.";
    } catch (error) {
      mapForm.found = [];
      mapForm.note = String(error.message || error);
    }
    redraw();
  }, 250);
}

async function placeMap(scene) {
  const place = mapForm.place;
  if (!place) return;
  const body = {
    lat: place.lat, lon: place.lon, label: mapForm.label.trim(), zoom: mapForm.zoom,
  };
  if (mapForm.sublabel.trim()) body.sublabel = mapForm.sublabel.trim();
  await run("Drawing the map", async () => {
    await call("PUT", scenePath(scene.index) + "/map", body);
    resetMapForm(scene);
    return "";
  });
}

/** The "Show a map" part of a scene's panel. */
function mapBox(scene) {
  if (mapForm.scene !== scene.id) resetMapForm(scene);
  const box = document.createElement("details");
  box.className = "map-box";
  box.open = !!mapForm.query || !!mapForm.place;
  const summary = document.createElement("summary");
  summary.textContent = "Show a map here";
  box.appendChild(summary);

  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = "A map of where this part of the story is, in place of "
    + "the picture. The picture stays under “Earlier media”.";
  box.appendChild(hint);

  const results = document.createElement("div");
  results.className = "map-results";
  const fields = document.createElement("div");
  const redraw = () => {
    results.innerHTML = "";
    for (const place of mapForm.found) {
      const row = button("", "small map-result", () => {
        mapForm.place = place;
        if (!mapForm.label) mapForm.label = (place.name || "").slice(0, 40);
        if (!mapForm.sublabel && place.name && place.where !== "country") {
          mapForm.sublabel = place.where.slice(0, 60);
        }
        mapForm.zoom = place.zoom || "area";
        drawFields();
        redraw();
      });
      row.textContent = place.name
        ? `${place.name}${place.where ? " — " + place.where : ""}`
        : `${place.lat}, ${place.lon} — ${place.where}`;
      row.classList.toggle("chosen", mapForm.place === place);
      results.appendChild(row);
    }
    if (mapForm.note) {
      const note = document.createElement("p");
      note.className = "hint";
      note.textContent = mapForm.note;
      results.appendChild(note);
    }
  };

  const text = (label, key, most, placeholder, onInput) => {
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = label;
    const input = document.createElement("input");
    input.type = "text";
    if (most) input.maxLength = most;
    input.value = mapForm[key];
    input.placeholder = placeholder;
    input.addEventListener("input", () => { mapForm[key] = input.value; if (onInput) onInput(); });
    // Typing here is not a shortcut for the timeline.
    input.addEventListener("keydown", (event) => event.stopPropagation());
    wrap.append(caption, input);
    return wrap;
  };

  let show = null;
  const ready = () => !!mapForm.place && !!mapForm.label.trim();
  const drawFields = () => {
    fields.innerHTML = "";
    if (!mapForm.place) return;
    fields.appendChild(text("Name on the map", "label", 40, "Roanoke Island",
      () => { show.disabled = !ready(); }));
    fields.appendChild(text("Second line (optional)", "sublabel", 60, "North Carolina"));
    const wrap = document.createElement("div");
    wrap.className = "field";
    const caption = document.createElement("label");
    caption.textContent = "How much it shows";
    const select = document.createElement("select");
    for (const [value, label] of Object.entries(MAP_ZOOMS)) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      select.appendChild(option);
    }
    select.value = mapForm.zoom;
    select.addEventListener("change", () => { mapForm.zoom = select.value; });
    wrap.append(caption, select);
    fields.appendChild(wrap);
    show = button("Show the map on this scene", "small", () => placeMap(scene));
    show.disabled = !ready() || !canEdit() || !!state.busy;
    const row = document.createElement("div");
    row.className = "row";
    row.append(show);
    fields.appendChild(row);
  };

  box.appendChild(text("Place", "query", 80, "A town or a country, or 39.46, -77.96",
    () => findMapPlaces(redraw)));
  box.append(results, fields);
  redraw();
  drawFields();
  return box;
}
