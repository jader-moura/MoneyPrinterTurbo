"""Several scenes at once, copy and paste, the right-click menu.

Pinned here:

* deleting or copying several scenes is one step to undo;
* scenes are named by id, so a list made before another edit still means the
  same scenes, and one that no longer does is refused;
* a copy is what one duplicated scene is: same picture and trim, its own
  identity, no narration of its own;
* the page: Ctrl and Shift choose, a drag moves the chosen ones together,
  the keys people know copy and paste, and they stay out of the way of text.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import scene_editor, scene_manifest
from app.services import state as sm

from test.services.test_scene_editor import (  # noqa: F401
    _reviewed_task,
    idle_task,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
SELECT = (PAGE / "editor-select.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=SELECT):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


def _scenes(task_id):
    return scene_manifest.load(task_id)["scenes"]


def _ids(task_id):
    return [scene["id"] for scene in _scenes(task_id)]


class TestDeletingSeveral:
    def test_they_go_together_and_come_back_together(self, task_root):
        task_id, materials = _reviewed_task(task_root, scenes=5)
        ids = _ids(task_id)

        scene_editor.delete_scenes(task_id, [ids[1], ids[3]])
        assert _ids(task_id) == [ids[0], ids[2], ids[4]]
        assert scene_editor.history_state(task_id)["undo_label"] == "Delete 2 scenes"

        scene_editor.undo(task_id)
        assert _ids(task_id) == ids

    def test_a_video_keeps_at_least_one_scene(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        with pytest.raises(scene_editor.SceneError, match="at least one scene"):
            scene_editor.delete_scenes(task_id, _ids(task_id))
        assert len(_scenes(task_id)) == 2

    def test_a_scene_that_is_gone_is_said_not_guessed(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=3)
        ids = _ids(task_id)
        with pytest.raises(scene_editor.SceneError, match="not on the timeline any more"):
            scene_editor.delete_scenes(task_id, [ids[0], "no-such-scene"])
        with pytest.raises(scene_editor.SceneError, match="no scenes were chosen"):
            scene_editor.delete_scenes(task_id, [])
        assert _ids(task_id) == ids


class TestCopyingSeveral:
    def test_duplicates_follow_the_last_of_them_in_their_order(self, task_root):
        task_id, materials = _reviewed_task(task_root, scenes=4)
        ids = _ids(task_id)

        scene_editor.copy_scenes(task_id, [ids[2], ids[0]])
        scenes = _scenes(task_id)
        assert [s["material"] for s in scenes] == [
            materials[0], materials[1], materials[2],
            materials[0], materials[2], materials[3]]
        assert len({s["id"] for s in scenes}) == 6
        assert scene_editor.history_state(task_id)["undo_label"] == "Copy 2 scenes"

    def test_pasted_they_follow_the_scene_named(self, task_root):
        task_id, materials = _reviewed_task(task_root, scenes=4)
        ids = _ids(task_id)

        scene_editor.copy_scenes(task_id, [ids[0], ids[1]], after=ids[3])
        assert [s["material"] for s in _scenes(task_id)] == [
            *materials, materials[0], materials[1]]

    def test_a_copy_has_no_narration_of_its_own(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=3)
        ids = _ids(task_id)
        said = [s["narration"] for s in _scenes(task_id)]

        scene_editor.copy_scenes(task_id, ids[:2])
        after = _scenes(task_id)
        assert [s["narration"] for s in after[:2]] == said[:2]
        assert [s["narration"] for s in after[2:4]] == ["", ""]
        assert after[2]["keyword"] == after[0]["keyword"]

    def test_one_undo_takes_all_the_copies_away(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=3)
        ids = _ids(task_id)
        scene_editor.copy_scenes(task_id, ids)
        scene_editor.undo(task_id)
        assert _ids(task_id) == ids

    def test_over_http(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=4)
        ids = _ids(task_id)
        client = TestClient(asgi.app)
        base = f"/api/v1/tasks/{task_id}/scenes"

        copied = client.post(f"{base}/copy", json={"ids": ids[:2], "after": ids[3]})
        assert copied.status_code == 200, copied.text
        assert len(copied.json()["data"]["scenes"]) == 6
        gone = client.post(f"{base}/delete", json={"ids": ids[:2]})
        assert gone.status_code == 200 and len(gone.json()["data"]["scenes"]) == 4
        refused = client.post(f"{base}/delete", json={"ids": ["nope"]})
        assert refused.status_code == 400


class TestThePage:
    def test_its_file_is_loaded_before_the_editor(self):
        assert HTML.index('src="editor-select.js"') < HTML.index('src="editor.js"')
        assert "initSelecting();" in EDITOR and 'id="context-menu"' in HTML

    def test_ctrl_and_shift_choose_instead_of_dragging(self):
        assert "if (pickClip(event, index)) return;" in _function("startDrag", EDITOR)
        pick = _function("pickClip")
        assert "event.ctrlKey || event.metaKey" in pick and "event.shiftKey" in pick
        # A plain press on one of several keeps them, so they can be dragged.
        assert "picked.size > 1 && picked.has(scene.id)" in pick

    def test_the_chosen_ones_are_kept_by_id(self):
        assert "picked.has(scene.id)" in _function("pickedIndexes")
        assert "state.picked = new Set();" in _function("load", EDITOR)

    def test_a_drag_moves_them_together_in_their_order(self):
        assert "const order = movedOrder(index, target);" in _function("startDrag", EDITOR)
        moved = _function("movedOrder")
        assert "[...rest.slice(0, before), ...block, ...rest.slice(before)]" in moved

    def test_delete_and_duplicate_take_all_of_them_in_one_request(self):
        assert "if (deletePicked()) return;" in _function("deleteSelected", EDITOR)
        assert "if (duplicatePicked()) return;" in _function("duplicateSelected", EDITOR)
        assert 'scenesPath("delete"), { ids }' in _function("deletePicked")
        assert 'scenesPath("copy"), { ids }' in _function("duplicatePicked")

    def test_the_keys_people_know(self):
        for wired in ('ctrl && key === "c") handled = copyPicked()',
                      'ctrl && key === "v") handled = pasteCopied()',
                      'ctrl && key === "a") selectAllScenes()'):
            assert wired in EDITOR, wired

    def test_copy_leaves_selected_text_to_the_browser(self):
        copy = _function("copyPicked")
        assert "window.getSelection" in copy and "return false" in copy

    def test_a_piece_of_direction_is_copied_and_pasted_at_the_playhead(self):
        assert "state.clipboard = { direction: { ...item } }" in _function("copyPicked")
        paste = _function("pasteCopied")
        assert "addDirectionItem(body)" in paste and "state.playhead" in paste
        # A video has one title.
        assert 'item.kind === "title"' in paste

    def test_right_click_offers_what_can_be_done_to_what_is_under_it(self):
        menu = _function("timelineContextMenu")
        for under in ('.clip[data-index]', '.dir-item', '.voice-bar.line'):
            assert under in menu, under
        assert menu.count("event.preventDefault();") >= 3
        assert 'ui.scroll.addEventListener("contextmenu", timelineContextMenu)' in SELECT

    def test_the_marks_survive_the_clips_being_drawn_again(self):
        # After a move, a delete or an undo the track is rebuilt.
        assert "markPicked();" in _function("drawClips", EDITOR)
        assert "markPicked();" in _function("markSelection", EDITOR)
