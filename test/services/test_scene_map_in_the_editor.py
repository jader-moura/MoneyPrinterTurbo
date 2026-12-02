"""A locator map put on a scene from the editor, asked for by name.

Pinned here:

* a place is found by the start of its name, without minding accents, the
  most populous first, and a country is found too;
* a pair of numbers is a latitude and a longitude, and the answer says where
  that is;
* the map goes on the scene through the same code a scene plan's map does,
  as one step to undo, and what cannot be drawn is refused with the reason;
* the page asks by name and only then for the words on the map.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import locator_map, scene_editor, scene_manifest

from test.services.test_scene_editor import (  # noqa: F401
    _reviewed_task,
    idle_task,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
MAP = (PAGE / "editor-map.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")

NAMED = [
    ("paris", "Paris", "Île-de-France, France", 48.858, 2.353, 11e6, "area"),
    ("paris", "Paris", "Texas, United States of America", 33.66, -95.55, 25e3, "area"),
    ("sao paulo", "São Paulo", "Brazil", -23.557, -46.627, 18e6, "area"),
    ("parma", "Parma", "Emilia-Romagna, Italy", 44.8, 10.33, 2e5, "area"),
    ("comparis", "Comparis", "Nowhere", 1.0, 1.0, 9e9, "area"),
    ("italy", "Italy", "country", 44.7, 11.1, 1e12 + 6e7, "country"),
]


@pytest.fixture
def named():
    with patch.object(locator_map, "_named", return_value=NAMED):
        yield


def _function(name, source=MAP):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


class TestFindingAPlace:
    def test_by_the_start_of_its_name_the_most_populous_first(self, named):
        found = locator_map.find("par")
        assert [(p["name"], p["where"].split(",")[0]) for p in found] == [
            ("Paris", "Île-de-France"), ("Parma", "Emilia-Romagna"), ("Paris", "Texas"),
            # Holding the letters comes after starting with them, however big.
            ("Comparis", "Nowhere"),
        ]

    def test_the_whole_name_typed_comes_before_longer_ones(self, named):
        assert [p["name"] for p in locator_map.find("paris")][:2] == ["Paris", "Paris"]

    def test_accents_and_capitals_do_not_matter(self, named):
        (place,) = locator_map.find("SAO pau")
        assert place["name"] == "São Paulo" and place["lat"] == -23.557

    def test_a_country_is_found_and_shown_whole(self, named):
        (place,) = locator_map.find("ital")
        assert (place["name"], place["zoom"]) == ("Italy", "country")

    def test_too_little_typed_finds_nothing(self, named):
        assert locator_map.find("p") == [] and locator_map.find("") == []

    def test_two_numbers_are_a_latitude_and_a_longitude(self, named):
        with patch.object(locator_map, "where_is", return_value="in Italy, 3 km from Parma"):
            (place,) = locator_map.find("44.8, 10.3")
        assert (place["lat"], place["lon"], place["name"]) == (44.8, 10.3, "")
        assert place["where"] == "in Italy, 3 km from Parma"

    def test_numbers_that_are_nowhere_on_earth_are_not_a_place(self, named):
        assert locator_map.find("120, 500") == []

    def test_the_names_are_made_plain_the_same_way(self):
        assert locator_map._plain("São  Paulo!") == "sao paulo"
        assert locator_map._plain("St.-Jérôme") == "st jerome"


class TestPuttingItOnAScene:
    @pytest.fixture
    def drawn(self):
        """Nothing is drawn or baked: the map is a file that is said to exist."""
        with patch.object(scene_editor, "place_map") as place:
            yield place

    def test_the_request_is_what_a_scene_plan_writes(self, task_root, drawn):
        task_id, _ = _reviewed_task(task_root, scenes=3)
        client = TestClient(asgi.app)
        made = client.put(
            f"/api/v1/tasks/{task_id}/scenes/1/map",
            json={"lat": 35.9, "lon": -75.7, "label": "Roanoke Island", "zoom": "area"})

        assert made.status_code == 200, made.text
        (task, index, place), _ = drawn.call_args
        assert (task, index) == (task_id, 1)
        assert place == {"lat": 35.9, "lon": -75.7, "label": "Roanoke Island", "zoom": "area"}
        # What was left out is left to the map's own defaults.
        assert locator_map.checked(place)["width_km"] == locator_map.ZOOMS["area"]

    def test_a_map_that_cannot_be_drawn_is_refused_with_the_reason(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        client = TestClient(asgi.app)
        refused = client.put(
            f"/api/v1/tasks/{task_id}/scenes/0/map",
            json={"lat": 35.9, "lon": -75.7, "label": "x" * 41})
        assert refused.status_code == 400
        assert "the most is 40" in refused.json()["message"]
        assert scene_manifest.load(task_id)["scenes"][0].get("locked") is not True

    def test_it_is_named_as_a_step_to_undo(self, task_root):
        task_id, materials = _reviewed_task(task_root, scenes=2)

        def swap(task, index, place):
            scenes = scene_manifest.load(task)["scenes"]
            scenes[index]["material"] = materials[1]
            scene_manifest.save_scenes(task, scenes)
            return scenes[index]

        with patch.object(scene_editor, "place_map", side_effect=swap):
            TestClient(asgi.app).put(
                f"/api/v1/tasks/{task_id}/scenes/0/map",
                json={"lat": 1, "lon": 1, "label": "Here"})
        assert scene_editor.history_state(task_id)["undo_label"] == "Show a map"

    def test_the_lookup_over_http(self, named):
        found = TestClient(asgi.app).get("/api/v1/maps/places", params={"q": "ital"})
        assert found.status_code == 200, found.text
        data = found.json()["data"]
        assert data["places"][0]["name"] == "Italy"
        assert data["zooms"] == list(locator_map.ZOOMS)


class TestThePage:
    def test_a_scenes_panel_offers_it(self):
        assert HTML.index('src="editor-map.js"') < HTML.index('src="editor.js"')
        assert "ui.inspBody.appendChild(mapBox(scene));" in EDITOR

    def test_the_place_is_asked_for_by_name(self):
        assert "/maps/places?q=${encodeURIComponent(typed)}" in _function("findMapPlaces")
        # Not on every key: a moment after the typing stops.
        assert "setTimeout(" in _function("findMapPlaces")

    def test_what_is_not_found_can_be_given_as_numbers(self):
        assert "latitude " in _function("findMapPlaces")

    def test_the_words_on_the_map_start_from_the_place_chosen(self):
        box = _function("mapBox")
        assert "mapForm.label = (place.name || \"\").slice(0, 40)" in box
        assert "mapForm.zoom = place.zoom" in box

    def test_it_is_drawn_through_run_so_the_timeline_is_read_again(self):
        placed = _function("placeMap")
        assert 'await run("Drawing the map"' in placed
        assert 'scenePath(scene.index) + "/map"' in placed

    def test_every_zoom_the_map_has_is_offered(self):
        for zoom in locator_map.ZOOMS:
            assert f"{zoom}:" in MAP, zoom


class TestALongNameOnATallFrame:
    def test_the_label_stays_inside_the_frame(self):
        """A long name beside a point in the middle of a portrait frame has
        room on neither side: it used to run off the left edge."""
        import numpy as np

        try:
            place = locator_map.checked({
                "lat": 38.9, "lon": -77.0, "label": "Washington, D.C.",
                "sublabel": "District of Columbia, United States of America",
                "zoom": "region"})
            picture = np.asarray(locator_map.render(place, (540, 960)).convert("L"))
        except locator_map.MapError as exc:  # the map data is not on this machine
            pytest.skip(str(exc))
        # The label's letters are the only near-white thing on the map. None
        # of them touch the frame's left or right edge.
        letters = picture > 200
        assert letters.any()
        assert not letters[:, :12].any() and not letters[:, -12:].any()
