"""A video planned in Video Idea Lab, brought in as one package.

Why these tests exist
---------------------
The package is written by another tool and will change without this app
being told. So what is pinned is how little is asked of it (``kind``, the
idea's id and ``video``), that what this app does not know is left alone,
that the scene plan goes through untouched, and that nothing of the package
but a checked id and a cut-down slug ever reaches a file name.
"""

import json
import os

import pytest

from app.services import idea_package as ideas
from app.services import publish_metadata, youtube_channel
from app.utils import utils

from test.services.test_scene_editor import (  # noqa: F401
    _reviewed_task,
    idle_task,
    task_root,
)

PLAN = {"subject": "Cari", "cast": [], "title": {"text": "é"}, "scenes": [{"z": 1, "a": 2}]}


def full():
    return {
        "kind": "video-idea-lab.package",
        "version": 1,
        "exportedAt": "2026-12-11T20:30:48.494Z",
        "idea": {
            "id": "jg41f5h5ock0sx7t8vo3",
            "title": "The Missing Woman Who Kept Texting for 3 Years",
            "format": "long",
            "status": "scripted",
            "minutes": 15,
        },
        "channel": {"id": "0juza4w2", "name": "Murok Tales", "youtube": "@murok"},
        "language": "English",
        "video": {"subject": "Cari Farver", "script": "One.\n\nTwo."},
        "scenePlan": PLAN,
        "youtube": {
            "title": "She Texted Him for 3 Years",
            "titleOptions": ["She Texted Him for 3 Years", "Who Held Her Phone?"],
            "description": "Full description.",
            "tags": ["cari farver", "documentary"],
        },
        "thumbnail": {"lines": ["WHO WAS", "HOLDING", "HER PHONE?"], "accentLine": 2},
    }


def text(package=None):
    return json.dumps(package or full(), ensure_ascii=False)


class TestParse:
    def test_a_full_package(self):
        package = ideas.parse_idea_package(text())
        assert package == full()
        assert ideas.summary(package) == {
            "id": "jg41f5h5ock0sx7t8vo3",
            "title": "The Missing Woman Who Kept Texting for 3 Years",
            "channel": "Murok Tales",
            "language": "English",
        }

    def test_only_the_kind_the_idea_id_and_the_video_are_needed(self):
        package = ideas.parse_idea_package(
            text(
                {
                    "kind": "video-idea-lab.package",
                    "version": 1,
                    "idea": {"id": "abc123"},
                    "video": {},
                }
            )
        )
        values = ideas.form_values(package)
        assert values["values"]["scene_plan"] == ""
        assert values["missing"] == [
            "script", "scene plan", "YouTube title", "description", "tags",
        ]
        assert ideas.publish_defaults(package)["tags"] == []

    def test_another_kind_is_refused(self):
        with pytest.raises(ideas.IdeaPackageError, match="not a package"):
            ideas.parse_idea_package(text({**full(), "kind": "something.else"}))
        with pytest.raises(ideas.IdeaPackageError, match="not a package"):
            ideas.parse_idea_package('["a list"]')

    def test_a_later_version_keeps_what_this_app_does_not_know(self):
        package = ideas.parse_idea_package(
            text({**full(), "version": 7, "shorts": {"cuts": [1, 2]}})
        )
        assert package["shorts"] == {"cuts": [1, 2]}
        assert ideas.form_values(package)["values"]["video_subject"] == "Cari Farver"

    def test_text_that_is_not_json_is_refused(self):
        with pytest.raises(ideas.IdeaPackageError, match="not JSON"):
            ideas.parse_idea_package("https://claude.ai/some/link")
        with pytest.raises(ideas.IdeaPackageError, match="nothing to import"):
            ideas.parse_idea_package("   ")

    def test_no_version_is_refused(self):
        package = full()
        del package["version"]
        with pytest.raises(ideas.IdeaPackageError, match="version"):
            ideas.parse_idea_package(text(package))

    @pytest.mark.parametrize("bad", ["", "ab", "../../etc", "a b c d e f", "x" * 41, 7])
    def test_an_id_that_could_not_be_a_name_is_refused(self, bad):
        package = full()
        package["idea"]["id"] = bad
        with pytest.raises(ideas.IdeaPackageError, match="idea id"):
            ideas.parse_idea_package(text(package))

    def test_a_package_without_a_video_is_refused(self):
        package = full()
        del package["video"]
        with pytest.raises(ideas.IdeaPackageError, match="no video"):
            ideas.parse_idea_package(text(package))

    def test_a_file_with_a_byte_order_mark_is_read(self):
        assert ideas.parse_idea_package(b"\xef\xbb\xbf" + text().encode("utf-8"))


class TestTheForm:
    def test_the_form_is_filled_from_the_package(self, task_root):
        values = ideas.form_values(
            full(),
            languages=("en-US", "es-ES"),
            channels=[{"id": "UC1", "title": "Other", "handle": "@Murok"}],
        )
        assert values["values"] == {
            "video_subject": "Cari Farver",
            "video_script": "One.\n\nTwo.",
            "scene_plan": json.dumps(PLAN, ensure_ascii=False, indent=2),
            "video_language": "en-US",
            "video_aspect": "16:9",
            "youtube_channel_id": "UC1",
        }
        assert values["summary"].startswith(
            "Imported: The Missing Woman Who Kept Texting for 3 Years "
            "(Murok Tales, English)."
        )
        assert values["summary"].endswith(
            "Script, scene plan, YouTube title, description, tags and thumbnail text."
        )

    def test_the_scene_plan_goes_through_as_it_came(self):
        # Same keys, same order, same values, nothing "fixed".
        again = json.loads(ideas.scene_plan_text(full()), object_pairs_hook=list)
        assert again == json.loads(json.dumps(PLAN), object_pairs_hook=list)

    def test_a_package_without_a_plan_is_imported_and_says_so(self, task_root):
        values = ideas.form_values({**full(), "scenePlan": None})
        assert values["values"]["scene_plan"] == ""
        assert values["values"]["video_script"] == "One.\n\nTwo."
        assert "Missing: scene plan." in values["summary"]

    def test_a_short_is_vertical(self, task_root):
        package = full()
        package["idea"]["format"] = "short"
        assert ideas.form_values(package)["values"]["video_aspect"] == "9:16"

    def test_a_language_the_form_does_not_have_is_left_alone(self, task_root):
        values = ideas.form_values(
            {**full(), "language": "Brazilian Portuguese"}, languages=("en-US",)
        )
        assert values["values"]["video_language"] == ""
        assert "no setting for Brazilian Portuguese" in values["summary"]

    def test_the_channel_is_matched_by_name_when_it_has_no_handle(self):
        package = full()
        package["channel"]["youtube"] = ""
        rows = [{"id": "A", "title": "Else"}, {"id": "B", "title": "murok tales"}]
        assert ideas.match_channel(package, rows) == "B"
        assert ideas.match_channel(package, rows[:1]) == ""


class TestKeptWithTheVideo:
    def test_the_folder_is_named_after_the_idea(self, task_root):
        name = ideas.task_name(full())
        assert name == "the-missing-woman-who-kept-tex__jg41f5h5ock0sx7t8vo3"
        ideas.attach(name, full())
        assert os.path.isfile(os.path.join(task_root, name, "idea-package.json"))
        # Made again: a folder of its own.
        assert ideas.task_name(full()) == name + "-2"

    def test_a_title_cannot_steer_the_folder_name(self, task_root):
        package = full()
        package["idea"]["title"] = "..\\..\\Windows/System32 <é>"
        name = ideas.task_name(package)
        assert name == "windows-system32__jg41f5h5ock0sx7t8vo3"
        assert os.path.dirname(os.path.join(task_root, name)) == str(task_root)

    def test_the_same_idea_in_the_same_language_is_found(self, task_root):
        first = ideas.task_name(full())
        ideas.attach(first, full())
        other = ideas.task_name({**full(), "language": "Brazilian Portuguese"})
        ideas.attach(other, {**full(), "language": "Brazilian Portuguese"})

        found = ideas.find("jg41f5h5ock0sx7t8vo3", "english")
        assert [row["task_id"] for row in found] == [first]
        assert ideas.form_values(full())["existing"][0]["task_id"] == first
        assert len(ideas.find("jg41f5h5ock0sx7t8vo3")) == 2
        assert ideas.find("someoneelse") == []

    def test_a_video_made_by_hand_has_no_idea(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        assert ideas.load(task_id) is None
        assert publish_metadata.describe(task_id)["idea"] is None


class TestPublishing:
    def test_the_youtube_text_starts_from_the_package(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        ideas.attach(task_id, full())
        panel = publish_metadata.describe(task_id)
        assert panel["title"] == "She Texted Him for 3 Years"
        assert panel["description"] == "Full description."
        assert panel["tags"] == ["cari farver", "documentary"]
        assert panel["idea"]["title_options"] == ["Who Held Her Phone?"]
        assert panel["idea"]["thumbnail_lines"] == ["WHO WAS", "HOLDING", "HER PHONE?"]

    def test_what_is_saved_in_the_panel_wins(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        ideas.attach(task_id, full())
        publish_metadata.set_metadata(task_id, title="My own title")
        panel = publish_metadata.describe(task_id)
        assert panel["title"] == "My own title"
        assert panel["description"] == "Full description."

    def test_the_result_says_rendered_then_published(self, task_root, monkeypatch):
        task_id, _ = _reviewed_task(task_root)
        ideas.attach(task_id, full())
        with pytest.raises(ideas.IdeaPackageError, match="not been rendered"):
            ideas.result(task_id)

        video = os.path.join(utils.task_dir(task_id), "final-1.mp4")
        with open(video, "wb") as handle:
            handle.write(b"0")
        from app.services import timeline

        monkeypatch.setattr(timeline, "probe_duration", lambda path: 911.6)

        result = ideas.write_result(task_id)
        assert result["kind"] == "video-idea-lab.result"
        assert result["ideaId"] == "jg41f5h5ock0sx7t8vo3"
        assert result["language"] == "English"
        assert result["videoFile"] == os.path.abspath(video)
        assert result["durationSeconds"] == 912
        assert result["youtube"] is None

        publish_metadata.add_upload(
            task_id,
            {"video_id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
             "privacy": "private", "publish_at": ""},
        )
        ideas.note_upload(task_id)
        with open(os.path.join(utils.task_dir(task_id), "idea-result.json"),
                  encoding="utf-8") as handle:
            written = json.load(handle)
        assert written["youtube"] == {
            "videoId": "abc123",
            "url": "https://www.youtube.com/watch?v=abc123",
            "privacy": "private",
            "publishAt": None,
        }

    def test_a_video_made_by_hand_has_no_result(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        with pytest.raises(ideas.IdeaPackageError, match="not imported"):
            ideas.result(task_id)
        ideas.note_upload(task_id)  # and an upload of it writes nothing
        assert not os.path.exists(
            os.path.join(utils.task_dir(task_id), "idea-result.json")
        )
        assert youtube_channel  # imported: the upload calls note_upload


@pytest.fixture
def shelf(tmp_path, monkeypatch, task_root):
    """An empty list of ideas and an empty download folder."""
    kept = tmp_path / "ideas"
    inbox = tmp_path / "downloads"
    kept.mkdir()
    inbox.mkdir()
    monkeypatch.setattr(ideas, "_library_dir", lambda: str(kept))
    monkeypatch.setattr(ideas, "inbox_dir", lambda: str(inbox))
    return inbox


def other(idea_id, title, channel, **more):
    package = full()
    package["idea"].update(id=idea_id, title=title)
    package["channel"]["name"] = channel
    package.update(more)
    return package


class TestTheList:
    def test_downloaded_packages_are_listed_with_their_channels(self, shelf):
        (shelf / "a__jg41f5h5ock0sx7t8vo3.idea.json").write_text(text(), encoding="utf-8")
        (shelf / "b.idea.json").write_text(
            text(other("bbbbbb22", "Noah", "Bible Kids", exportedAt="2026-12-12T00:00:00Z")),
            encoding="utf-8",
        )
        (shelf / "notes.json").write_text(text(other("cccccc33", "No", "X")), "utf-8")
        (shelf / "broken.idea.json").write_text("{nope", encoding="utf-8")

        listed = ideas.library()
        assert [row["title"] for row in listed["ideas"]] == [
            "Noah", "The Missing Woman Who Kept Texting for 3 Years",
        ]
        assert listed["channels"] == ["Bible Kids", "Murok Tales"]
        first = listed["ideas"][1]
        assert first["has_script"] and first["has_plan"] and first["made"] == []
        assert first["format"] == "long" and first["minutes"] == 15

    def test_a_newer_export_replaces_the_older_and_languages_stay_apart(self, shelf):
        ideas.keep({**full(), "exportedAt": "2026-12-11T00:00:00Z"})
        newer = {**full(), "exportedAt": "2026-12-12T00:00:00Z"}
        newer["video"] = {"subject": "Newer", "script": ""}
        key = ideas.keep(newer)
        ideas.keep({**full(), "exportedAt": "2026-12-10T00:00:00Z"})  # older: ignored
        ideas.keep({**full(), "language": "Brazilian Portuguese"})

        listed = ideas.library()["ideas"]
        assert len(listed) == 2
        assert json.loads(ideas.library_text(key))["video"]["subject"] == "Newer"

    def test_a_file_of_several_packages_is_taken_whole(self, shelf):
        both = {"packages": [full(), other("bbbbbb22", "Noah", "Bible Kids"), {"kind": "x"}]}
        (shelf / "all.ideas.json").write_text(json.dumps(both), encoding="utf-8")
        assert len(ideas.library()["ideas"]) == 2

    def test_an_idea_already_made_says_so(self, shelf):
        ideas.keep(full())
        name = ideas.task_name(full())
        ideas.attach(name, full())
        assert ideas.library()["ideas"][0]["made"] == [name]

    def test_an_idea_is_taken_off_the_list(self, shelf):
        key = ideas.keep(full())
        ideas.forget(key)
        assert ideas.library()["ideas"] == []
        with pytest.raises(ideas.IdeaPackageError):
            ideas.library_text(key)

    @pytest.mark.parametrize("key", ["", "../../secret.x", "abc123/../x.en", "abc123"])
    def test_a_key_cannot_reach_another_file(self, shelf, key):
        with pytest.raises(ideas.IdeaPackageError, match="not in the list"):
            ideas.library_text(key)

    def test_no_download_folder_is_an_empty_list(self, shelf, monkeypatch):
        monkeypatch.setattr(ideas, "inbox_dir", lambda: str(shelf / "gone"))
        assert ideas.library()["ideas"] == []


class TestKeptInStepByIdeaLab:
    INDEX = [{"id": "jg41f5h5ock0sx7t8vo3", "language": "English", "stamp": 5}]

    def test_what_is_not_here_is_asked_for_then_kept(self, shelf):
        assert ideas.sync(self.INDEX)["wanted"] == [
            {"id": "jg41f5h5ock0sx7t8vo3", "language": "English"}
        ]
        ideas.put(full(), 5)
        assert ideas.sync(self.INDEX) == {"wanted": [], "removed": 0, "kept": 1}
        assert len(ideas.library()["ideas"]) == 1

    def test_an_idea_changed_there_is_asked_for_again(self, shelf):
        ideas.put(full(), 5)
        changed = [{**self.INDEX[0], "stamp": 6}]
        assert len(ideas.sync(changed)["wanted"]) == 1
        newer = full()
        newer["video"]["subject"] = "Changed"
        key = ideas.put(newer, 6)
        assert json.loads(ideas.library_text(key))["video"]["subject"] == "Changed"

    def test_an_idea_deleted_there_leaves_but_one_brought_by_hand_stays(self, shelf):
        ideas.put(full(), 5)
        ideas.keep(other("byhand0001", "By hand", "Murok Tales"))
        assert ideas.sync([], complete=False)["removed"] == 0
        assert ideas.sync([], complete=True)["removed"] == 1
        assert [row["id"] for row in ideas.library()["ideas"]] == ["byhand0001"]

    def test_an_entry_with_a_bad_id_is_passed_over(self, shelf):
        assert ideas.sync([{"id": "../x", "language": "English"}, "junk"])["wanted"] == []
        with pytest.raises(ideas.IdeaPackageError):
            ideas.put({"kind": "nope"})

    def test_results_list_the_videos_made(self, shelf):
        ideas.put(full(), 5)
        assert ideas.results() == []
        name = ideas.task_name(full())
        ideas.attach(name, full())
        assert ideas.results() == [{
            "ideaId": "jg41f5h5ock0sx7t8vo3", "language": "English",
            "videos": [{"taskId": name, "rendered": False}],
        }]
