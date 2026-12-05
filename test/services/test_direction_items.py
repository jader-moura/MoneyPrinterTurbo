"""The direction of a video made and changed by hand in the editor.

Pinned here:

* a piece of direction is kept as the words said where it sits (and how far
  from them), in a file the render reads, so the render places it where the
  editor shows it and it follows its words when the narration moves;
* it works on a video that was not made from a scene plan;
* a video directed by its scene plan keeps all of that direction when the
  first piece is changed by hand, and the editor's ids still name the same
  pieces after the file is first written;
* what would not be carried out is refused on the click and says why;
* undo puts the direction back.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import direction_items, direction_preview, finishing, scene_editor
from app.services import state as sm
from app.services import title_cards
from app.services.utils import ass_subtitles

from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    SRT,
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

FILE = "direction.json"


@pytest.fixture(autouse=True)
def timed_from_the_subtitles():
    with _from_the_subtitles():
        yield


def _saved(task_root, task_id):
    return json.loads((task_root / task_id / FILE).read_text(encoding="utf-8"))


def _items(found, kind=None):
    return [item for item in found["items"] if kind in (None, item["kind"])]


def _words(task_root, task_id):
    cues = finishing.moviepy_subtitles(str(task_root / task_id / "subtitle.srt"))
    return ass_subtitles.words_from_cues(cues)


class TestAVideoWithNoScenePlanDirection:
    def test_it_can_be_directed_and_says_so(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_preview.describe(task_id)
        assert found["state"] == "none"
        assert found["can_direct"] and found["cannot_direct"] == ""

    def test_an_impact_lands_where_it_was_put(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "impact", 5.9)

        assert found["state"] == "ready" and found["by_hand"]
        assert found["hits"] == pytest.approx([5.9])
        (item,) = _items(found)
        assert item["kind"] == "impact" and item["start"] == pytest.approx(5.9)
        assert "end" not in item and item["id"]

    def test_it_is_kept_as_the_words_it_sits_by(self, task_root):
        task_id = _task(task_root, directions=None)
        # A moment before the sentence it belongs to.
        direction_items.add(task_id, "impact", 5.8)

        (entry,) = _saved(task_root, task_id)
        assert entry["phrase"].startswith("He starts to dig")
        assert entry["offset"] == pytest.approx(-0.2)
        assert "start" not in entry

    def test_the_render_places_it_where_the_editor_shows_it(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "music_off", 6.0, 11.0)
        direction_items.add(task_id, "ambience", 0.5, 4.0, sound="wind")
        found = direction_items.add(
            task_id, "stat", 9.0, 12.0, figure="9 hikers", caption="none came back")

        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), found["duration"])
        near = lambda *seconds: pytest.approx(seconds, abs=0.002)  # noqa: E731
        assert rendered.music_off == [near(6.0, 11.0)]
        assert rendered.beds == {"wind": [near(0.5, 4.0)]}
        (stat,) = rendered.stats
        assert (stat.start, stat.end) == near(9.0, 12.0)
        assert (stat.figure, stat.caption) == ("9 hikers", "none came back")
        assert found["music_off"] == [[6.0, 11.0]]
        assert found["stats"][0]["figure"] == "9 hikers"

    def test_it_follows_its_words_when_the_narration_moves(self, task_root):
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "impact", 5.8)
        # A pause spliced in before the third line: every later cue is 3s on.
        later = (SRT.replace("00:00:06,000 --> 00:00:07,000", "00:00:09,000 --> 00:00:10,000")
                 .replace("00:00:09,000 --> 00:00:12,000", "00:00:12,000 --> 00:00:15,000"))
        (task_root / task_id / "subtitle.srt").write_text(later, encoding="utf-8")

        assert direction_preview.describe(task_id)["hits"] == pytest.approx([8.8])

    def test_a_title_is_shown_and_there_is_only_one(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(
            task_id, "title", 2.4, text="Dyatlov", tagline="Nine hikers", on="black")
        assert found["title"] == {
            "start": 2.4, "end": 5.4, "text": "Dyatlov", "tagline": "Nine hikers",
            "on_black": True}
        with pytest.raises(direction_items.DirectionError, match="already has a title"):
            direction_items.add(task_id, "title", 9.0, text="Another")

    def test_a_video_without_a_finish_look_is_told_so(self, task_root):
        task_id = _task(task_root, look="", directions=None)
        found = direction_preview.describe(task_id)
        assert not found["can_direct"] and "Finish look" in found["cannot_direct"]
        with pytest.raises(direction_items.DirectionError, match="no Finish look"):
            direction_items.add(task_id, "impact", 6.0)
        assert not (task_root / task_id / FILE).exists()


class TestWhatIsRefused:
    def test_words_that_do_not_fit(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="needs the title's text"):
            direction_items.add(task_id, "title", 2.0, text="  ")
        with pytest.raises(direction_items.DirectionError, match="the most is 40"):
            direction_items.add(task_id, "title", 2.0, text="x" * 41)
        with pytest.raises(direction_items.DirectionError, match="the most is 16"):
            direction_items.add(task_id, "stat", 2.0, figure="1" * 17)
        with pytest.raises(direction_items.DirectionError, match="one of room, wind"):
            direction_items.add(task_id, "ambience", 2.0, sound="rain")
        with pytest.raises(direction_items.DirectionError, match="not something"):
            direction_items.add(task_id, "confetti", 2.0)
        assert not (task_root / task_id / FILE).exists()

    def test_one_too_short_or_past_the_end(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="at least 1 second"):
            direction_items.add(task_id, "music_off", 6.0, 6.4)
        with pytest.raises(direction_items.DirectionError, match="has ended by then"):
            direction_items.add(task_id, "impact", 99.0)
        with pytest.raises(direction_items.DirectionError, match="too close to the end"):
            direction_items.add(task_id, "stat", 29.0, figure="9")

    def test_sounds_when_sound_design_is_off(self, task_root):
        task_id = _task(task_root, directions=None)
        from unittest.mock import patch
        with patch.object(finishing.config, "finish",
                          {"word_timing": "cues", "sound_design": False}, create=True):
            with pytest.raises(direction_items.DirectionError, match="sound design"):
                direction_items.add(task_id, "impact", 6.0)
            # What is seen and not heard is still allowed.
            direction_items.add(task_id, "stat", 6.0, figure="9")


class TestChangingOne:
    def test_moving_one_that_lasts_keeps_how_long_it_lasts(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "music_off", 2.0, 5.0))

        found = direction_items.change(task_id, item["id"], time=6.5)
        (moved,) = _items(found)
        assert (moved["start"], moved["end"]) == (pytest.approx(6.5), pytest.approx(9.5))
        assert moved["id"] == item["id"]

    def test_stretching_one_moves_only_its_end(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "ambience", 2.0, 5.0, sound="room"))

        (longer,) = _items(direction_items.change(task_id, item["id"], end=10.0))
        assert (longer["start"], longer["end"]) == (pytest.approx(2.0), pytest.approx(10.0))
        assert longer["sound"] == "room"

    def test_rewording_one_leaves_it_where_it_is(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "stat", 6.0, 9.0, figure="9"))

        (said,) = _items(direction_items.change(
            task_id, item["id"], figure="9 hikers", caption="none came back"))
        assert (said["figure"], said["caption"]) == ("9 hikers", "none came back")
        assert (said["start"], said["end"]) == (pytest.approx(6.0), pytest.approx(9.0))

    def test_taking_the_last_one_out_keeps_an_empty_file(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "impact", 6.0))

        found = direction_items.remove(task_id, item["id"])
        assert found["state"] == "none" and found["can_direct"]
        assert _saved(task_root, task_id) == []

    def test_one_that_is_gone_says_so(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="not in this video"):
            direction_items.remove(task_id, "nope")


class TestAVideoDirectedByItsScenePlan:
    def test_its_direction_is_offered_as_pieces_before_any_file_is_written(self, task_root):
        task_id = _task(task_root)
        found = direction_preview.describe(task_id)

        assert not found["by_hand"]
        assert sorted(item["kind"] for item in found["items"]) == [
            "ambience", "ambience", "impact", "impact", "music_off", "title"]
        assert not (task_root / task_id / FILE).exists()

    def test_the_first_change_keeps_everything_else_where_it_was(self, task_root):
        task_id = _task(task_root)
        before = direction_preview.describe(task_id)
        impact = [item for item in _items(before, "impact") if item["start"] > 1][0]

        found = direction_items.change(task_id, impact["id"], time=9.0)

        assert found["by_hand"]
        assert found["hits"] == pytest.approx([before["hits"][0], 9.0])
        for key in ("title", "cards", "music_off", "beds"):
            assert found[key] == before[key], key
        # The ids the editor held before the file was written still mean the
        # same pieces.
        assert {i["id"]: i["kind"] for i in found["items"]} == {
            i["id"]: i["kind"] for i in before["items"]}

    def test_written_by_hand_it_places_what_the_plan_placed(self, task_root):
        task_id = _task(task_root)
        task_dir = str(task_root / task_id)
        words = _words(task_root, task_id)
        scenes = finishing._plan_scenes(task_dir, None)
        planned = finishing.direct(scenes, words, 30.3)

        by_hand = finishing.direct_by_hand(
            finishing.seeded(planned, words), words, 30.3, scenes)

        assert by_hand.hits == pytest.approx(planned.hits)
        assert by_hand.music_off == [pytest.approx(w) for w in planned.music_off]
        assert {k: [pytest.approx(w) for w in v] for k, v in by_hand.beds.items()} == planned.beds
        assert (by_hand.title.start, by_hand.title.end, by_hand.title.text) == (
            pytest.approx(planned.title.start), pytest.approx(planned.title.end),
            planned.title.text)
        assert by_hand.cards == planned.cards and by_hand.planned

    def test_its_cards_stay_with_the_title_cards(self, task_root):
        task_id = _task(task_root)
        before = direction_preview.describe(task_id)
        direction_items.add(task_id, "impact", 9.5)

        after = direction_preview.describe(task_id)
        assert after["cards"] == before["cards"] and after["cards"]
        assert not any(item["kind"] == "card" for item in after["items"])


class TestUndo:
    def test_undo_takes_a_new_piece_out_and_redo_puts_it_back(self, task_root):
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "impact", 6.0)
        assert scene_editor.history_state(task_id)["undo_label"] == "Add impact"

        scene_editor.undo(task_id)
        assert not (task_root / task_id / FILE).exists()
        assert direction_preview.describe(task_id)["state"] == "none"

        scene_editor.redo(task_id)
        assert direction_preview.describe(task_id)["hits"] == pytest.approx([6.0])

    def test_undo_puts_a_moved_piece_back(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "impact", 6.0))
        direction_items.change(task_id, item["id"], time=10.0)

        scene_editor.undo(task_id)
        assert direction_preview.describe(task_id)["hits"] == pytest.approx([6.0])

    def test_a_title_card_can_be_undone_too(self, task_root):
        task_id = _task(task_root, directions=None)
        title_cards.add(task_id, 6.1, "February 1959")

        scene_editor.undo(task_id)
        assert not (task_root / task_id / "title-cards.json").exists()


class TestOverHttp:
    @pytest.fixture
    def client(self, task_root):
        sm.state.update_task("directed", state=1)
        return TestClient(asgi.app)

    def test_add_move_and_take_out(self, task_root, client):
        task_id = _task(task_root, directions=None)
        base = f"/api/v1/tasks/{task_id}/direction/items"

        made = client.post(base, json={"kind": "music_off", "time": 6.0, "end": 9.0})
        assert made.status_code == 200, made.text
        (item,) = made.json()["data"]["items"]

        moved = client.put(f"{base}/{item['id']}", json={"time": 2.0})
        assert moved.json()["data"]["music_off"] == [[2.0, 5.0]]

        gone = client.delete(f"{base}/{item['id']}")
        assert gone.status_code == 200 and gone.json()["data"]["state"] == "none"

    def test_what_is_refused_is_a_400_that_says_why(self, task_root, client):
        task_id = _task(task_root, directions=None)
        refused = client.post(
            f"/api/v1/tasks/{task_id}/direction/items",
            json={"kind": "title", "time": 2.0, "text": ""})
        assert refused.status_code == 400
        assert "needs the title's text" in refused.json()["message"]


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

from pathlib import Path  # noqa: E402

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
BY_HAND = (PAGE / "editor-direction.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=BY_HAND):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


class TestThePage:
    def test_its_file_is_loaded_before_the_editor_that_calls_it(self):
        assert HTML.index('src="editor-direction.js"') < HTML.index('src="editor.js"')
        assert "initDirectionEditing();" in EDITOR

    def test_the_track_draws_every_piece_as_something_to_pick_up(self):
        track = _function("drawDirectionTrack", EDITOR)
        assert "drawDirectionItems(lane, ready, px)" in track
        # A video that can be directed shows the track with nothing on it.
        assert "found.can_direct === true" in track and "DIRECTION_HINT" in track
        drawn = _function("drawDirectionItems")
        assert "startDirectionDrag(event, item, \"move\")" in drawn
        assert 'side === "left" ? "start" : "end"' in drawn

    def test_a_drag_asks_the_server_once_on_release(self):
        drag = _function("startDirectionDrag")
        moving, released = drag.split("const onUp = () => {")
        assert "call(" not in moving and "changeDirectionItem" not in moving
        assert "changeDirectionItem(item.id, body" in released
        # Moving keeps the length (no end sent); an end is sent when one was dragged.
        assert 'if (mode !== "end") body.time' in released
        assert 'if (mode !== "move") body.end' in released

    def test_a_press_that_does_not_move_opens_the_panel(self):
        released = _function("startDirectionDrag").split("const onUp = () => {")[1]
        assert "if (!dragged) {" in released and "openDirectionItem(item);" in released
        assert "if (state.dirItem) { drawDirectionItemPanel(state.dirItem); return; }" in EDITOR

    def test_delete_takes_the_open_piece_before_the_selected_scene(self):
        assert "if (!deleteSelectedDirection() && !deleteSelectedMedia()) deleteSelected();" in EDITOR
        chosen = _function("deleteSelectedDirection")
        assert "deleteDirectionItem(state.dirItem.id)" in chosen
        assert "deleteCard(state.card)" in chosen

    def test_the_menu_offers_every_kind_and_the_title_card(self):
        for kind in ("title", "stat", "impact", "music_off", "ambience"):
            assert f'kind: "{kind}"' in BY_HAND
        assert "card: true" in BY_HAND
        assert "if (choice.card) { openCard(null, at); return; }" in _function("newDirectionItem")
        assert 'id="add-direction"' in HTML and 'id="direction-menu"' in HTML

    def test_it_says_why_when_a_video_cannot_be_directed(self):
        blocked = _function("directionBlocked")
        assert "found.cannot_direct" in blocked and '"listening"' in blocked
        assert "say(blocked, \"warn\")" in _function("newDirectionItem")

    def test_the_limits_on_the_page_are_the_servers(self):
        from app.services import scene_plan
        assert f"text: {scene_plan._CARD_TITLE_CHARS}" in BY_HAND
        assert f"tagline: {scene_plan._CARD_SUBTITLE_CHARS}" in BY_HAND
        assert f"figure: {scene_plan._STAT_FIGURE_CHARS}" in BY_HAND
        assert f"caption: {scene_plan._STAT_CAPTION_CHARS}" in BY_HAND
