"""The design a video's title, title cards and stats are drawn in.

Pinned here:

* the documentary design is what they have always looked like: a video that
  never chose one, or names one that is not known, is drawn exactly as before;
* the kids' design draws the same three things another way (round face,
  colours, words as typed) and nothing of the documentary one;
* the choice is kept with the video, offered in the editor's effects panel and
  sent with the direction, so the preview draws what the render will.
"""

from pathlib import Path

import pytest

from app.models.schema import VideoParams
from app.services import finishing, scene_editor
from app.services.utils import ass_subtitles

from test.services.test_scene_editor import _reviewed_task, idle_task, task_root  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
JS = (ROOT / "resource/public/editor/editor.js").read_text(encoding="utf-8")
CSS = (ROOT / "resource/public/editor/editor.css").read_text(encoding="utf-8")
PAGE = (ROOT / "resource/public/editor/index.html").read_text(encoding="utf-8")


def _built(design, on_black=True, title="José Vendido pelos Irmãos"):
    style = ass_subtitles.Style(font="Inter", design=design, card_font="Round")
    return ass_subtitles.build(
        [], width=1920, height=1080, style=style, mode="sentence",
        title=ass_subtitles.Title(0.0, 4.0, title, "Deus não esqueceu dele",
                                  on_black=on_black),
        title_cards=[ass_subtitles.TitleCard(6.0, 12.0, "Lá Vem o Sonhador", "Capítulo 1")],
        stats=[ass_subtitles.Stat(20.0, 25.0, "20 moedas", "Preço pago por José")],
    )


class TestTheDocumentaryDesign:
    def test_it_is_the_one_a_video_has_without_choosing(self):
        assert _built("") == _built("documentary")
        assert finishing.design_of(VideoParams(video_subject="x")) == "documentary"

    def test_a_design_that_is_not_known_is_drawn_as_it(self):
        assert _built("neon") == _built("documentary")

    def test_it_still_sets_capitals_under_a_red_rule(self):
        text = _built("documentary")
        assert "JOSÉ VENDIDO PELOS IRMÃOS" in text
        assert "LÁ VEM O SONHADOR" in text
        assert "Style: Kids" not in text and ",Kids," not in text


class TestTheKidsDesign:
    def test_everything_is_drawn_in_its_own_style(self):
        events = [line for line in _built("kids").splitlines()
                  if line.startswith("Dialogue:")]
        assert events and all(",Kids," in line for line in events)
        assert "Style: Kids,Round," in _built("kids")

    def test_words_are_as_typed_not_in_capitals(self):
        text = _built("kids")
        assert "Lá Vem o Sonhador" in text and "LÁ VEM" not in text
        assert "20 moedas" in text and "Preço pago por José" in text

    def test_the_letters_of_the_title_are_one_colour_coming_up_in_turn(self):
        text = _built("kids", title="Abc")
        colour = ass_subtitles._bgr(ass_subtitles.KIDS_TITLE_COLOUR)
        assert text.count(f"\\1c&H{colour}&\\fscy0") == 3
        assert text.index("\\t(0,140,") < text.index("\\t(60,200,") < text.index("\\t(120,260,")

    def test_a_long_title_is_set_on_two_lines_at_its_middle(self):
        assert ass_subtitles.kids_title_lines("José Vendido pelos Irmãos") == [
            "José Vendido", "pelos Irmãos"]
        assert ass_subtitles.kids_title_lines("José no Egito") == ["José no Egito"]
        assert "\\N" in _built("kids")

    def test_on_black_is_on_paper(self):
        paper = ass_subtitles._bgr(ass_subtitles.KIDS_PAPER)
        assert f"\\1c&H{paper}&" in _built("kids", on_black=True)
        assert f"\\1c&H{paper}&" not in _built("kids", on_black=False)

    def test_on_paper_nothing_fades_away_so_the_scene_under_it_is_not_seen(self):
        def title_lines(on_black):
            return [line for line in _built("kids", on_black=on_black).splitlines()
                    if line.startswith("Dialogue:") and ",0:00:04.00," in line]
        on_paper = title_lines(True)
        assert len(on_paper) == 8  # the paper, the letters, five dots, the tagline
        assert all("\\fad(" in line and ",0)" in line.split("\\fad(")[1][:8]
                   for line in on_paper)
        assert any("\\fad(0,400)" in line for line in title_lines(False))

    def test_it_has_a_round_face_that_is_not_squeezed(self, tmp_path, monkeypatch):
        fonts = tmp_path / "Fonts"
        fonts.mkdir()
        (fonts / "ARLRDBD.TTF").write_bytes(b"")
        (fonts / "bahnschrift.ttf").write_bytes(b"")
        monkeypatch.setenv("WINDIR", str(tmp_path))
        assert finishing._card_font("kids") == ("Arial Rounded MT Bold", 100)
        assert finishing._card_font() == ("Bahnschrift", 78)


class TestChoosingIt:
    def test_the_editor_offers_every_design_and_says_which_is_on(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        data = scene_editor.video_effects(task_id)
        assert data["title_design"] == "documentary"
        assert [one["id"] for one in data["title_designs"]] == list(ass_subtitles.DESIGNS)

    def test_it_is_kept_with_the_video(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        assert scene_editor.set_video_effects(
            task_id, title_design="kids")["title_design"] == "kids"
        assert finishing.design_of(scene_editor.load_params(task_id)) == "kids"

    def test_changing_something_else_leaves_it(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        scene_editor.set_video_effects(task_id, title_design="kids")
        assert scene_editor.set_video_effects(
            task_id, transition="fade_in")["title_design"] == "kids"

    def test_one_that_does_not_exist_is_refused_with_the_list(self, task_root):
        task_id, _ = _reviewed_task(task_root)
        with pytest.raises(scene_editor.SceneError, match="documentary, kids"):
            scene_editor.set_video_effects(task_id, title_design="neon")


class TestThePage:
    def test_the_effects_panel_has_the_choice_and_saves_it(self):
        assert 'id="effects-design"' in PAGE
        assert "title_design: ui.effectsDesign.value" in JS

    def test_the_panel_of_a_title_a_card_or_a_figure_has_it_too(self):
        panel = (ROOT / "resource/public/editor/editor-direction.js").read_text(
            encoding="utf-8")
        assert panel.count("drawDesignField(says);") == 2
        card = JS.split("function drawCardPanel(card) {")[1].split("\n}\n")[0]
        assert "drawDesignField(says);" in card
        field = JS.split("function drawDesignField(group) {")[1].split("\n}\n")[0]
        assert "title_design: select.value" in field and "loadDirection()" in field

    def test_the_preview_draws_the_design_the_render_will(self):
        assert 'ui.direction.classList.toggle("kids", kids)' in JS
        assert "function drawKidsTitle(" in JS
        assert ".direction.kids .dir-plate" in CSS
        for colour in ass_subtitles.KIDS_COLOURS:
            assert colour.lower() in CSS.lower()
