# Cutout animation (Blender)

Narrated 2D stories that look hand-made: each person is drawn once, cut into
parts (head, arms, body) and moved by Blender like a paper puppet: blinks,
breathing, small head tilts, gestures on the narration's lines, entrances and
exits, a parallax camera, a static paper grain. No video model touches a
character, so nothing melts. Wan 2.2 stays available for any scene, and fits
the shots with no characters (a landscape, a city far away).

Nothing here changes a video that is not a cutout video.

## The steps, as the user goes through them

1. **Choose a cutout style** for the video: **Cutout cartoon (Blender)** or
   **Cutout paper (Blender)** (`cutout_cartoon`, `cutout_paper` in
   `app/models/image_style.py`, `cutout=True`). The video is then a cutout video.
2. **The cast** (the video's own, as in any video; `app/services/cast.py`).
   A person is drawn in the pose the split needs: whole, front view, arms held
   out from the sides with background between arm and body, no shading, on
   plain grey (`app/services/cutout/style.py`). **Draw 4 to choose from**
   draws candidates; **Approve this one** makes one the picture.
   A place is drawn 16:9, without people, and without the style's eyes.
3. **Rig for Blender…** (on an approved person; the Rig window,
   `editor-rig.js`, `app/services/cutout/rig.py`, `parts.py`):
   * the backdrop comes off (`parts.silhouette`);
   * three cuts are proposed (neck, both shoulders) with the pivots. A cut is
     a polyline: click on the picture to extend it, drag a point, double-click
     to remove one. It can go around a beard or up the inside of a wide
     sleeve. The cuts and pivots are saved in `rig.json` (the "saved masks"):
     the split is made again from them, the same way;
   * **Arms are whole**: an arm's cut goes from the armpit straight up the
     side of the body and out through the shoulder, so the whole sleeve turns
     with the arm (a cut across a sleeve left half of it on the body). The
     arm carries a round of the shoulder about its joint and overlaps the
     body a little, so no seam shows; under it the body has its side closed
     with an outline, seen only when the arm swings away. A hand hanging past
     the end of the cut is found by its colour and given to the arm.
   * **Fill hidden parts** (queued): Qwen-Image-Edit draws the picture without
     the head; aligned on the original, it shows the neckline the head hid.
     (Not the arms: asked to take them away it draws them again, bare or in
     other sleeves.) It also
     settles what the body is: a hand that hung past the end of its arm's cut
     (touching the robe) is not in the fill, so it goes with the arm instead
     of staying at the hip when the arm rises (`rig._hand_back`). Without
     the fill, the body is stretched into those places from its own colours;
   * **Rig test** (queued): each part turned ±30° in turn, `rig_test.mp4`.
4. **The face** (`face.py`, part of the split): when the head has the
   style's round white eyes, Blender draws the face. The pupils are painted
   out of the eye whites and Blender draws them (they look about, towards
   the other person); it draws skin-coloured lids that come down for a
   blink, a sleepy look or eyes shut asleep; the mouth line is painted over
   and Blender draws a mouth whose shapes blend (a line, a smile, a grin,
   sad, open, an "O") and moves with the words; the brows are cut into
   their own layers and raised and tilted. What is not found stays drawn
   (a mouth in a beard). Expressions: neutral, happy, sad, surprised,
   scared, angry, sleepy, asleep, worried (`render_scene.EXPRESSIONS`). The
   rig window says which parts of the face Blender draws.
   **Poses** (rig window, queued, `poses.py`): lying asleep, sitting,
   kneeling, drawn by the edit model from the approved picture; one layer
   each, cut out, drawn at the standing person's scale.
   **Blinks** (queued, `blink.py`), for a head without the kit: Qwen-Image-Edit closes the eyes on the
   whole picture; the head's shape is put back on it and
   `overlays.extract` keeps only the eyes, inside the head, corrected for the
   edit's shift: `overlays/eyes_closed.png`, `blink_preview.png`.
5. **Backgrounds**: every scene has its own (`backdrops.py`). Its plan says
   in a sentence what the setting is (`backdrop`, nobody in it); that is
   drawn for the scene in the video's style, 16:9, after the description of
   the cast's place it happens in, if any, so scenes there agree. A cast
   place (`places.py`) is still drawn and approved like any member: it gives
   the scenes there their look and their **Foreground** (queued) draws a few props in the same style and puts them
   in the two bottom corners, cut out: in front of the people, blurred,
   moving faster for depth. **Test in Blender** renders a still with a
   rigged person in front.
6. **Narration timing** (`scene.timing`): the narration is the video's own
   (Chatterbox, or whatever voice the video uses). A scene's lines are the
   subtitle cues inside its window; a gesture names its line, and lands at
   that line's start.
7. **Plans** (`planner.py`): the local language model writes each scene's plan
   (`scene.PLAN_SCHEMA`): who stands where, who walks in and out, 2-4
   gestures each on the lines about them, which lines each person says, the
   backdrop and the camera. It is given only the rigged people, the approved places,
   the scene's numbered lines, its picture prompt and the previous scene's
   plan. The plan is checked against the JSON Schema and the cast; what is
   wrong is told back to it, up to 3 tries. The plan is kept on the scene.
8. **Animate scenes** (Cast window, `episode.py`): a plan for every scene
   that has none, then every scene's backdrop, then a render of each: silent, exactly as long as the
   scene's window, with the finish (static paper grain, slight vignette). The
   clip becomes the scene's material like a Wan clip (the picture goes into
   its history; "Earlier pictures" puts it back). **(preview)** renders at
   half size, quickly; **(final)** at full size. Then render the video as
   usual: narration, subtitles, music, sound effects, titles and cards are
   the existing assembly's.

All the slow work goes through the scene queue (kind `cutout`,
`app/services/cutout/jobs.py`), one job at a time with the pictures and the
narration: they share the graphics card.

## The plan

```json
{"backdrop": "a dark room in the temple at night, an oil lamp on a stand",
 "place": "the-temple-at-shiloh", "near": true,
 "characters": [
   {"who": "samuel", "x": -2.5, "enter": "left", "speaks": [3],
    "gestures": [{"line": 2, "part": "arm_l", "angle": 40, "hold": 1.2}]},
   {"who": "eli", "x": 3, "flip": true}],
 "camera": {"move": "push_in", "zoom": 1.15}}
```

* `characters`: only who is in the scene: whoever its narration names (not
  a book: "1 Samuel") or its picture prompt describes. A scene of a lamp
  or a scroll has nobody, only its backdrop and the camera.
* `light`: {"line", "until", "on"}: light from heaven on a person, while God
  speaks (a warm beam from the top of the frame, rays swaying, a pool of
  light at their feet).
* `backdrop`: the setting only, one sentence; `place` (or null): the cast's
  place it is in. One of the two is needed; a plan with only `place`
  (written before backdrops) shows the place's picture.
* x from -6 to 6 (the stage is 16 wide); up to 3 people.
* `speaks`: the lines the person says; the head and the mouth move with the words.
* `mood`: the face at the start; `faces`: [{"line", "face"}] changes it on a line.
* `pose`: standing (default), lying, sitting, kneeling (if drawn); `rises`:
  the line on which they get up and stand (two puppets, one after the other).
* `enter` / `exit`: "left", "right" or null: walk in at the start, out at the end.
* gestures: `part` is `arm_l`, `arm_r`, `head` or `body`; `angle` -60..60
  (positive raises an arm, either arm); `line` is the narration line, from 0.
* camera `move`: still, push_in, pull_out, pan_left, pan_right; `zoom` 1.0-1.4.
  "still" drifts a little: a held camera on a paper stage looks frozen.
* Someone given no gesture raises an arm on the line that names them.

## The renderer's scene JSON

`compose` turns a plan into what `local_services/blender/render_scene.py`
reads (paths absolute):

```json
{"fps": 12, "resolution": [1920, 1080], "duration": 6.04,
 "background": [{"image": ".../far.png", "depth": 8, "blur": 4},
                {"image": ".../near.png", "depth": -3, "blur": 5, "overscan": 1.3}],
 "characters": [{"id": "samuel", "path": ".../characters/samuel", "x": -2.5,
                 "ground": -5.0, "height": 7.6, "flip": false,
                 "gestures": [{"t": 2.137, "part": "arm_l", "rotate": 40, "in": 0.3, "hold": 1.2, "out": 0.35}],
                 "moves": [{"t": 0, "x": -11.5}, {"t": 1.3, "x": -2.5}]}],
 "camera": [{"t": 0, "x": 0, "y": 0, "zoom": 1.0}, {"t": 6.04, "x": 0.1, "y": 0.4, "zoom": 1.15}],
 "finish": {"grain": 0.10, "vignette": 0.45}}
```

Stage at depth 0: 16 x 9 units. Positive `depth` is behind the people,
negative in front. Rendered at 24 fps, every frame drawn (`scene.FPS`; 12,
"on twos", read as jerky). Per character also `expressions` ([{"t", "face"}]),
`gaze` (-1..1, where the eyes rest, in the puppet's own frame) and `show`
([start, end]: seen only then). Per character: `idle` (head tilts every second or two, each arm
swaying out and back on its own beat, a slow lean from the feet), `blink`,
`breathe`, all on by default; `talk` ([start, end] spans: the head moves
with the words). A move that changes a character's place is a walk: a
bounce on every step, the body rocking, the arms swinging. A gesture
overshoots a little and settles. A `narration` entry adds the audio (previews only).

`character.json` (written by the rig): parts as full-canvas RGBA PNGs of one
size, pivots in canvas pixels, `z` the stacking order, and
`face.eyes_closed` for the blink overlay.

## Where things are

`<task>/cutout/characters/<member>/` (rig.json, body/head/arm_l/arm_r.png,
filled.png, overlays/, character.json, preview.png, rig_test.mp4,
blink_preview.png); `<task>/cutout/places/<member>/` (far.png, near.png,
test.png); `<task>/cutout/backdrops/<hash>.png`; `<task>/cutout/scenes/<scene id>/` (scene.json, clip.mp4,
preview.mp4); the clips on the timeline are `<task>/cutout-<scene>-<hash>.mp4`.

## Setup

Blender 5.x (tested on 5.3.1). Found at `blender_path` under `[app]` in
config.toml, `BLENDER_PATH`, `blender` on PATH, or the newest `blender-*`
folder unpacked under `%LOCALAPPDATA%\Programs\Blender`. Renders start it with
`--factory-startup`: the user's add-ons (Blender MCP) never take part.

`scripts/cutout_demo.py --audio <narration> --seconds 9` renders a test scene
with placeholder art (`storage/cutout/demo/cutout_test.mp4`).

Tests: `test_cutout.py`, `test_cutout_rig.py`, `test_cutout_scenes.py`,
`test_cast_cutout.py`. `CUTOUT_RENDER_TEST=1` adds a real Blender render.

## Not yet

* 16:9 only: a portrait or square video is refused with a message.
* Qwen-Image-Layered is not used: the picture server's diffusers has no
  pipeline for it, and upgrading it would touch the Wan worker. The split is
  geometric with hand-set cuts, which is what the flat cutout pose makes
  reliable. A Layered proposal could be added as another source of cuts.
* A pose drawing does not move its arms or face (it breathes, it sways);
  getting up is a cut from the lying drawing to the standing puppet.
* Later: 3/4 and profile views, hand poses, line boil, mouth shapes timed
  to the words (the narration's own talking is a generic open-close).

## Blender MCP (development only)

[MCP for Blender](https://github.com/ahujasid/mcp-for-blender) 2.5.2 lets
Claude Code drive an open Blender window, useful to inspect a scene saved with
`--save-blend`. The add-on is installed and enabled in Blender 5.3; start its
server from the sidebar (N) → BlenderMCP → Connect. Claude Code's entry is
local to this project, with `DISABLE_TELEMETRY=true`.
