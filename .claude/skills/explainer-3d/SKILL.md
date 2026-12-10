---
name: explainer-3d
description: Make a 30-40 second vertical 3D explainer short ("what if / how big / how far") rendered in Blender - a calm narrator, one surprising fact, solid objects with counters and arrows, a camera that never stops, plain white captions. Use when asked for a 3D explainer short, a scale-journey video, a "photo3d" video, or another video like the water one. Covers ideas, a sourced fact sheet, the script, narration, the Blender film script, rendering and assembly. Not for videos with people acting, and not for the app's picture-and-narration videos (use scene-plan for those).
---

# 3D explainer short

A short in this style is made outside the editor, from the terminal. Claude
writes the script and a Blender film script; Blender draws every frame; ffmpeg
adds captions, music and sound. No local AI model is used except the voice
(Chatterbox). Wan, the picture server and Ollama can stay stopped.

The first film made this way is `scripts/photo3d/water_film.py` ("How big is
all the water on Earth?"). The second is `scripts/photo3d/sunbulb_film.py`
("A light bulb of the sun"), which goes back and forth between a studio and
the sun, one scene per visit. Read the nearer of the two before writing a new
one: they are the worked examples of everything below.

## What it can and cannot show

Can: objects, planets, a studio table, sizes compared, numbers counting up on
a thing, arrows, one thing turning into another, a camera flying through
scales.

Cannot (yet): people who act, faces, a shop or a street full of props, a cut
every second. Do not promise a story with characters. Steer such a topic to a
version told with objects, or say it does not fit.

## Steps

Stop for the user's OK after step 1 and after step 3. They are cheap to
change there and expensive after the render.

1. **Ideas.** Unless a topic was given, offer five. For each: the hook line,
   the one surprising fact, the reversal line, the most visual moment.
2. **Facts.** Look every number up and keep the source. Round the way a
   person speaks ("about 860 miles"). Never invent a figure. If the sources
   disagree, say so and pick the cautious wording.
3. **Script and shot list.** See "The script" and "The shots". Show both.
4. **Narration.** Write `storage/photo3d/<name>/script.txt`, then:

   ```
   .venv/Scripts/python.exe scripts/photo3d/narrate.py storage/photo3d/<name> "chatterbox:Adrian-Male"
   ```

   This starts the Chatterbox container, records `vo.mp3`, stops the
   container and writes `words.json` (each word's start and end).
   Chatterbox ignores the speed setting and reads fast. Measure
   words / seconds; above about 3.2, slow the take and time it again:

   ```
   mv vo.mp3 vo_take.mp3
   ffmpeg -y -i vo_take.mp3 -filter:a "atempo=0.82" -b:a 192k vo.mp3
   rm words.json   # then run narrate.py again: it keeps vo.mp3 and re-times it
   ```
5. **Captions.** Write `captions.txt` (see "Captions").
6. **Assets.** Download with `scripts/photo3d/fetch.py <folder> name=url ...`
   (curl is blocked here). Record each file's source and licence in
   `storage/photo3d/<name>/CREDITS.md`. Prefer CC0 (Poly Haven, ambientCG,
   NASA imagery); CC-BY needs the credit.
7. **Film script.** Write `scripts/photo3d/<name>_film.py` on the kit.
8. **Test stills, then render.** Never render the whole film first.

   ```
   B="$LOCALAPPDATA/Programs/Blender/blender-5.3.1-windows-x64/blender.exe"
   "$B" -b --factory-startup -P scripts/photo3d/<name>_film.py -- --home storage/photo3d/<name> --scale 0.4 --stills 20,150,300
   ```

   Join the stills into one sheet (`ffmpeg ... -vf tile=6x2`) and look at
   it. Take stills in the middle of every shot and at the moment of every
   counter. Fix, repeat, then render in the background without `--scale`
   and `--stills`. `--frames 690-850` re-renders a stretch.
9. **Sounds.** Write `sounds.json`: a whoosh on every cut and fast move, a
   pop when a thing appears, ticks under every counter.
   Each is `{"t": seconds, "kind": "whoosh" | "pop" | "ticks", "for": seconds}`.
10. **Assemble.**

    ```
    .venv/Scripts/python.exe scripts/photo3d/assemble.py storage/photo3d/<name> "resource/songs/<track>.mp3"
    ```

    Then make a contact sheet of `final.mp4` and look at it: captions
    present, colours right, nothing black.
11. **Report.** Say what was checked and what was not. Claude cannot watch
    motion or hear sound: the pacing, the cuts, the voice and the music
    are the user's to judge, and the music was chosen by its name only.

## The script

- 78-95 words, one narrator, calm and curious. Aim for about 2.7 words a
  second, so 30-35 seconds.
- Second person from the first word: "If you took...", "Imagine you...".
- Beats: hook with its own small twist, first payoff, the turn (why, or a
  bigger question), escalation, the reversal ("But..."). The last spoken
  line is the reversal; the video ends within a second of it.
- No intro, no "did you know", no channel plug, no call to action.
- Plain words and concrete nouns. At most one technical term.
- Sentences hinge on but / so / and / because, so it is one chain.
- Write numbers as words in `script.txt` ("eight hundred and sixty") so the
  voice reads them right; the caption shows the digits.
- Never show a real person. Mention them in the narration only.

## The shots

- Every phrase is shown literally. If a line has no picture, rewrite it.
- No shot is still: every one has a camera move, even a one-second one.
- Prefer one long flight over many cuts. Where a cut is needed, hide it in a
  fast turn (`whip`) or a dive into a colour that the next shot starts on.
- Every number is a counter on the thing it measures, counting up as it is
  said. Every "this one" is an arrow.
- What is imagined glows and is see-through (`glow_material`); what is real
  is solid.
- Keep the subject in the upper two thirds; the caption sits at 78% height.
- Open on the everyday thing (a glass, a coin) in the studio, then leave.
- Use the user's own channel name and colours on anything branded. Never
  another creator's name, mark, topics or frames.

## Captions

`captions.txt`: one caption a line, in the narration's words, 1-4 words,
keeping the punctuation. A caption appears on its first word and stays until
the next. To show digits for spoken words: `eight hundred and sixty => 860`.

The words must match `words.json` one for one, and Whisper splits some
("thirty", "-five"). Print the words first and count against them;
`assemble.py` stops with the line at fault if the counts differ.

## The film script

A film script imports the kit and is otherwise plain functions of the time
in seconds. Take the times from `words.json` and name them (`T_BUT = 12.25`).

```python
sys.path.insert(0, str(Path(__file__).resolve().parent))
from kit import *

def build_space(assets, first, last):
    scene, camera = space_scene()
    drained, clouds, air = add_earth(scene, assets)
    ...objects, labels...
    spin = None
    for frame in range(first - 1, last + 2):      # one key per frame
        t = frame / FPS
        spin = aim(camera, pos, look_at, up, angle, f_stop, frame, whip(t, CUTS), spin)
        key(thing, "location", where(t), frame)
        key_value(drained, how_dry(t), frame)
    return scene

run(END, [(0, build_studio), (int(round(T_SPACE * FPS)), build_space)])
```

What the kit gives (`scripts/photo3d/kit.py`):

| Need | Use |
|---|---|
| Timing | `span(t, a, b)`, `smooth`, `ease_out`, `ease_back` (pop in), `lerp`, `counter(t, start, end, total)` |
| A camera path through keys | `spline([(time, Vector or number), ...], t)` |
| Places on the Earth | `globe(lat, lon, radius)`, `local(site, east, north, up)` |
| Scenes | `space_scene()` (Eevee, fast), `studio_scene()` (metres; Cycles and slow for glass and liquids, `fast=True` for Eevee) |
| The Earth | `add_earth(scene, assets)`: drain the sea, fade clouds and air |
| The sun | `add_sun(scene)`: its boiling, a see-through face that shows the core, its halo |
| Things | `sphere`, `glass_of_water`, `arrow`, `label` (3D text facing the camera) |
| Looks | `plain_material`, `water_material`, `glow_material` (imagined things), `ember_material` (a thing that shines; colour, power and presence keyed), `fire_material` |
| Moving | `aim` (camera), `key` (any property), `key_value` (a material's value), `whip` |

A counter's text is set in a `frame_change_pre` handler, as in the water
film; text cannot be keyed.

## Things that went wrong once

- **A path that overshoots.** A camera spline dipped underground between a
  slow key and a fast one. `spline` now takes the slower slope at each key;
  still take a still between every two keys near a surface.
- **The air as a band.** The glow around the planet shows as a stripe from
  close up. Fade it by the camera's height, as the water film does.
- **Up is not always north.** Near the ground the camera's up is away from
  the ground; far away it is north. Blend the two by height.
- **Smeared shading on a turned profile.** A shape made with the Screw
  modifier needs `shade_auto_smooth`, or its whole wall shades as one curve.
- **Depth of field at planet size.** Things 100 units wide need f-stops near
  0.3 to blur at all; things under a metre take 1.4.
- **Blue through orange is mud.** A see-through coloured thing needs a
  neutral backdrop; put the brand colour on the stand.
- **Purple video.** Blending in YUV tints everything; `assemble.py` blends
  in RGB. Keep it so.
- **NASA's `eoimages.gsfc.nasa.gov` times out.** The same Blue Marble files
  are under `assets.science.nasa.gov/content/dam/science/esd/eo/images/bmng/`.
- **Blender needs absolute paths** for images; the kit resolves `--home`.
- **One graphics card.** Do not render while Wan or the picture server is
  working.

- **Text near the camera is out of focus.** A label placed just in front of
  the lens blurs even at f/16. Give `aim` a very large f-stop (300) for that
  stretch, as the sun film does during its explosion.
- **A bright thing washes the set out.** A point light inside a glowing ball
  needs little power (about 3 W in a 30 cm set), and a fire brighter than
  strength 2 turns flat and pale.
- **A see-through thing vanishes over a bright one.** Show it against the
  dark, as the sun film's wisp is shown against space.

## Where things are

| Path | What |
|---|---|
| `scripts/photo3d/kit.py` | The shared kit |
| `scripts/photo3d/water_film.py`, `sunbulb_film.py` | The worked examples |
| `scripts/photo3d/narrate.py` | Narration and word times |
| `scripts/photo3d/assemble.py` | Captions, glow, sound mix, `final.mp4` |
| `scripts/photo3d/dry_earth.py` | The textures of an Earth without sea |
| `scripts/photo3d/fetch.py` | Downloads |
| `storage/photo3d/<name>/` | A film's files (not in git) |
