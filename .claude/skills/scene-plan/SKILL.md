---
name: scene-plan
description: Write a scene plan for a MoneyPrinterTurbo video - the narration divided into scenes, one image prompt per scene, which scenes are drawn from a real photo (image-to-image) instead of from text, and the direction of the edit (title, title cards, pauses, impacts, music dropouts, ambience, locator maps, sound effects, effects on the picture such as a flash or a shake, camera moves, and a video file of the user's own played between scenes) - and export it as a JSON file to paste into the editor's new-video form. Also plan a narrated video that plays real sound from a YouTube video at some moments (a confession, an emergency call), or a video made entirely over such a recording, where the pictures show what is being said. Also add or change the direction of a video that already exists, without re-recording it. Use when asked to plan, storyboard, direct or divide a video into scenes, to turn a topic or a finished script into a scene plan, or to add a title, cards, impacts, pauses, silence, ambience, a map, sound effects, picture effects, camera moves or a video of the user's own (a channel opening, a vinheta (a short intro clip)) to an existing video.
---

# Scene plan

A scene plan does, outside the app, the things the app's own language model
otherwise does: divide the narration into scenes, write one picture prompt per
scene, and choose which scenes are drawn from a real photo. It also **directs
the edit**: where the title appears, which scenes carry a title card, where the
narrator pauses, where a low impact lands, where the music drops out, where
wind or room tone sits under the picture, and which scenes show a locator map
in place of a picture. The app then records the narration,
draws the pictures and renders the video from it.

The user pastes the exported JSON into the editor's new-video form, under
**More script settings → Scene plan (written outside the app)**.

If the video already exists and the user only wants its direction added or
changed, do not write a new plan: go to
[Directing a video that already exists](#directing-a-video-that-already-exists).

## What you need from the user

- A topic, or a finished script. If they give a script, keep its wording:
  divide it, do not rewrite it.
- If you write the script yourself: the length they want (minutes) and the
  language. Check facts, names, dates and places before writing them; a
  documentary with a wrong date is worse than no documentary.
- Optionally, roughly how many scenes should come from real photos. Without a
  number, aim for about one scene in ten, and never force it (see below).

Ask only for what is missing. Do not ask about picture style: the user chooses
it in the form and the app appends it to every prompt.

## The file

When you are working inside the MoneyPrinterTurbo repository, write the plan to
`storage/scene_plans/<short-slug>.json`. Anywhere else (a chat, an artifact),
give the plan as one JSON file or one copyable JSON block, with nothing but the
JSON in it. The format is the same:

```json
{
  "subject": "The Green River Killer",
  "scenes": [
    {
      "narration": "It is November thirtieth, two thousand one. A truck painter drives to work, the way he has for decades.",
      "prompt": "A 52-year-old white man with thinning brown-grey hair and a neat moustache, in a plaid work shirt, driving a 1990s pickup truck along a wet road lined with pine trees near Seattle, Washington, on a grey November morning in 2001",
      "image": "text"
    },
    {
      "narration": "His name is Gary Ridgway.",
      "prompt": "A 52-year-old white man with thinning brown-grey hair, a neat moustache and large glasses, in a plaid work shirt, looking calmly ahead, Washington state, 2001",
      "image": "photo",
      "photo_kind": "person",
      "photo_name": "Gary Ridgway",
      "photo_search": "Gary Ridgway 2001 arrest"
    }
  ]
}
```

- `subject` — the video's title or topic.
- `narration` — exactly what is spoken over this picture.
- `prompt` — what the picture shows, in English.
- `image` — `"text"` (drawn from the prompt alone) or `"photo"` (the user picks
  a real photo and the picture is redrawn from it in the video's style).
- For `"photo"` scenes: `photo_kind` is `person`, `place` or `thing`;
  `photo_name` is the real name; `photo_search` is what to type into an image
  search to find it.

**The look.** Add `"look"` next to `"subject"` when the video should be
finished in a particular look; the plan then decides it, whatever the form
says. Leave it out to let the user choose. The looks are `"cinematic"` (only
red keeps its colour, teal shadows, glow, grain: thrillers and true crime),
`"cold_documentary"`, `"warm"`, `"vivid"`, `"noir"` and `"clean"`.

```json
{ "subject": "The Green River Killer", "look": "cinematic", "scenes": [ ... ] }
```

**Real sound from a video.** When the user gives a YouTube address and wants
the real sound heard at some moments, add `"recording": {"url": ...}` next to
`"subject"` and `"recording": "19:36.5-19:48"` on the scenes that play it; see
"A narrated video with the recording inside it" below.

**The cast.** When people, places or things come back in several scenes, add
`"cast"` next to `"subject"` and name them in the prompts of the scenes that
show them (`@maria`), so they look the same in every picture; see "Naming the
cast" below.

## Dividing the narration

- One scene is one picture. Aim for **3 to 7 seconds** of speech, about 8 to
  18 words, or whatever length the user asks for. Over 9 seconds a still
  picture drags; give the sentence a second picture (below). Under 2 seconds
  flickers; join it to its neighbour.
- A new scene starts when what the viewer should **see** changes: a new
  person, place, time, action or idea. Two short sentences about the same
  moment belong in one scene.
- **Scenes divide the pictures, never the sentences.** The narration is the
  script, word for word and mark for mark. Never add a full stop, capital
  letter or any other word to make a part of a sentence stand as its own
  line: "…for them." / "To learn what had become of her." is recorded as two
  sentences and subtitled as two lines, and it sounds wrong.
- When one sentence needs two or more pictures, cut it where a speaker would
  breathe and leave the first part **without closing punctuation**. A
  narration that does not end in punctuation runs on into the next scene: the
  sentence is recorded and subtitled whole, and only the picture changes
  under it.

  ```json
  { "narration": "and it took nearly four decades for them", "prompt": "..." },
  { "narration": "to learn what had become of her.", "prompt": "..." }
  ```

  A part that ends at a comma keeps its comma (`"By the time he met Sandi,"`);
  the next scene carries on in lower case, exactly as the script has it.
- The last scene must end its sentence, and so must any scene with a
  `pause_after`: a pause goes between sentences, not inside one. Put every
  other piece of direction on whichever part its words are spoken in.
- Write for the ear, because a voice reads it: spell numbers and years the way
  they are said ("nineteen eighty two", "forty nine women"), no brackets, no
  headings, no emoji, no stage directions.
- The scenes, read in order, are the whole script. Nothing is spoken that is
  not in a scene.

## Writing the prompts

Each picture is drawn separately by a model that sees one prompt and nothing
else. Write every prompt to stand alone.

1. One sentence, roughly 15 to 40 words, concrete and physically depictable.
2. **Show people doing something.** Name who they are and the action. A bare
   object ("a bowl of rice") is a stock photo; if the line really is about an
   object, show a hand or a person with it.
3. **Put the feeling on a face** when the line carries one ("nobody expected
   this"): show someone astonished, exhausted, afraid.
4. **Repeat the setting in every prompt**: the year or decade, the country or
   city, the season. Name period clothing and equipment where they matter.
   A scene set in 1982 has no smartphones or flat screens. When the narration
   moves to another year, use that year for those scenes only.
5. **Describe a recurring person in full every time** (age, build, hair,
   clothing), in the same words. Never write "the same man" or "as before";
   the model has never seen the other pictures. Somebody in the **cast** is
   the exception: name them (`@maria`) and do not describe them; see "Naming
   the cast" below.
6. **No written text in the picture.** The image model cannot spell. No
   newspaper front pages, signs, name plates, certificates, calendars, maps
   with place names, or screens showing text. For a headline or a document,
   show people handling it: hands holding a folder, a crowd reading a notice
   from too far away to read.
7. Never ask for a portrait labelled with a real person's name. Describe what
   the person looks like and what they are doing.
8. No style words, camera directions, lighting or render instructions; the
   app adds the chosen style.
9. Do not quote the narration in the prompt.
10. Stay respectful with real victims and crimes: no gore, no depiction of the
    act of violence; show the place, the investigators, the aftermath.

## Choosing the photo scenes

A photo scene is worth it only when the narration **names something real that
a viewer would want to see as it really was**, and a photo of it is likely to
exist:

- a named real person (most valuable, choose these first);
- a named real place or building as it looked then;
- a specific real object (a vehicle, a weapon recovered, a famous artefact).

Do not mark a scene as a photo scene to reach a quota. "Inflation rose" has no
photo. Spread the photo scenes through the video rather than bunching them,
and do not use the same person's photo for neighbouring scenes.

A photo scene still needs a full `prompt`: it tells the redraw what the
finished picture should show, and it is what gets drawn if the user skips the
photo. `photo_search` should be specific enough to find the right image:
name, year, and context ("Renton Washington Kenworth truck plant 1980s").

## Naming the cast

Each picture is drawn on its own, so a woman described in scene 3 and again in
scene 40 comes out as two different women. The **cast** fixes that: every
person, place or thing that the pictures of **two or more scenes** show gets one
picture of its own. The user looks at each one, redraws or changes it until it
is right, and approves it; only then are the scenes drawn, and every scene that
shows somebody from the cast is drawn *with* their picture (by a model that
keeps the face, clothes and shape it is shown). Use it for invented or
illustrated characters, a family's house, a particular car; for a real person a
viewer should see as they really were, use a photo scene instead.

```json
{
  "subject": "The Clockmaker's Daughter",
  "cast": [
    {"id": "maria", "kind": "character", "name": "Maria",
     "look": "a woman in her thirties, slim, olive skin, short black bob, round glasses, a green raincoat over a grey knitted dress, brown ankle boots"},
    {"id": "shop", "kind": "place", "name": "the clock shop",
     "look": "a narrow 1950s clock shop in Lisbon, dark wood panelling, walls covered in wall clocks, a glass counter, warm yellow lamps"}
  ],
  "scenes": [
    {"narration": "Maria opened the shop at seven, as always.",
     "prompt": "@maria unlocking the glass door of @shop from the street at dawn, keys in hand, breath showing in the cold"},
    {"narration": "Nobody came that morning.",
     "prompt": "An empty cobbled street in 1950s Lisbon in grey morning light"}
  ]
}
```

- `id` — short, lower case, letters, digits and hyphens: `maria`, `the-farmhouse`.
- `kind` — `character` (a person or an animal), `place` or `thing`.
- `name` — what the story calls it.
- `look` — one line a painter could follow without the story. A person: sex,
  age, build, skin, face, hair, and clothes **with their colours**. A place:
  what it is, era, materials, colours — the place alone, with **no people or
  animals in its look** ("stone benches", not "benches where elders sit"; "a
  barley field with sheaves", not "reapers in a barley field"), and no "no
  people" either: whatever the look names is drawn into the place's picture,
  and then into every scene drawn with it. The scene prompts put people in it.
  A thing: shape, colours, materials. This is what their picture is drawn from.
- **In a prompt, name a member with `@` and its id, and do not describe it**:
  `@maria unlocking the door of @shop`, never "a woman in her thirties with a
  short black bob...". What she looks like is written once, in her `look`;
  the app puts it into what the image model is sent, and a look the user
  changes later is changed in every scene. The prompt is for what the cast
  cannot say: what she is doing, her expression, where she stands, the light,
  what else is in the picture. This replaces rule 5 for the cast; rule 5
  still holds for everybody who is not in it.
- Naming a member puts it in the picture; a scene needs no `"cast"` list.
  Name who and what the **picture shows**, at most three, most important
  first (a fourth is drawn from its look in words, without its picture). Not
  who the narration mentions: "she never forgave him" over a picture of an
  empty kitchen shows the kitchen, not her.
- **Every time a prompt shows a member, it names it.** "The huge wooden ship
  in the distance" in a video whose cast has the ship is a mistake: that
  scene is drawn without the ship's picture and shows some other ship. Before
  exporting, read each prompt once more against the cast and replace every
  such phrase with the name.
- **The inside of a place or thing is a member of its own.** A ship's
  picture shows it from outside; a scene below deck drawn with that picture
  comes out as the ship seen from outside. If several scenes are inside,
  add a `place` for it ("the hold": "the dim lower deck of a wooden ship,
  rough plank walls, straw, oil lamps") and name that one there. A part
  shown on its own in several scenes (its door, its bow) is named as the
  whole when the whole is in view (`the door of @ark`); give it a member of
  its own only when it fills the picture.
- At most 12 members. Somebody in one scene only is not cast: nothing has to
  match them. Crowds, "a police officer" who is a different one each time, and
  the weather are never cast.
- A scene is drawn from a photo **or** with the cast, not both, and a map scene
  shows nobody.
- The video needs AI pictures from the local image server (the form's "AI
  pictures (image server)"); it keeps the cast, which nothing else can draw.

## Directing the edit

Without direction, every scene gets the same treatment from the first second
to the last: one music level, no silence, no emphasis. Direct every plan unless
the user asks for a plain one. All of it is optional, and all of it goes in the
same file:

```json
{
  "subject": "John Wayne Gacy",
  "title": {"text": "John Wayne Gacy", "tagline": "The house on Summerdale Avenue", "scene": 12},
  "scenes": [
    {
      "narration": "December, nineteen seventy eight. A quiet ranch house just outside Chicago.",
      "prompt": "...",
      "card": {"title": "December 1978", "subtitle": "West Summerdale Avenue"},
      "ambience": "wind"
    },
    {
      "narration": "The house stands in Norwood Park, on the north west edge of the city.",
      "map": {"lat": 41.99, "lon": -87.81, "label": "Norwood Park", "sublabel": "Chicago, Illinois", "zoom": "area"}
    },
    {
      "narration": "He starts to dig.",
      "prompt": "...",
      "music": "off",
      "ambience": "room",
      "pause_after": 1.0
    },
    {
      "narration": "Only a few inches down, his shovel finds something that is not soil. It is human remains.",
      "prompt": "...",
      "music": "off",
      "ambience": "room",
      "impact": "end"
    }
  ]
}
```

| Field | Where | What it does |
| --- | --- | --- |
| `title` | top level | The video's title, large and centred over a dimmed picture, for as long as scene number `scene` (counting from 1) is spoken. `text` is at most 40 characters; `tagline` is one short line under it. A low impact lands with it. With `"on": "black"` the title is instead alone on a black frame, in a serif over a short red rule, during the silence before that scene: give the scene before it a `pause_after` of 3 to 4 seconds, or the title only gets the first seconds of its own scene. With `"score": "cold open"` the video opens with a score made for it, from the first frame up to the title: a low drone, slow chords, a heartbeat, a clock, a piano note on each cut, a riser and one large impact on the title. The video's own music then comes in after the title instead of at the start. |
| `stat` | a scene | A **figure** the narration has just said, large in the lower left under a short red rule, with a line of small capitals saying what it counts: `figure` (at most 16 characters, digits not words: `"7 bodies"`, `"$87,000"`, `"60 signatures"`) and `caption` (at most 48). Also written `"7 bodies \| Found in her garden in three days"`. It is up while the scene is spoken, between about two and five seconds. |
| `card` | a scene | A small card in the top-left corner for six seconds from the start of this scene: `title` (at most 40 characters) and `subtitle` (at most 60). |
| `pause_after` | a scene | Seconds of real silence recorded after this scene's narration, 0.2 to 4. The picture stays on screen through it. |
| `impact` | a scene | A low hit: `"end"` lands just after the scene's last word, `"start"` just before its first. |
| `music` | a scene | `"off"`: no music under this scene. It fades out before the scene and returns after it; neighbouring `"off"` scenes make one stretch. |
| `ambience` | a scene | `"wind"` (exteriors, cold, open places) or `"room"` (a low, close interior tone) under this scene. Neighbouring scenes with the same ambience make one stretch. |
| `map` | a scene | This scene's picture is a **locator map** the app draws, not a generated image: dark land and sea, a red marker, the place name, and a small inset showing where on the continent it is. `lat`, `lon` and `label` (at most 40 characters) are required. Optional: `sublabel` (one short line), `zoom` (`city`, `area`, `region`, `country`, `continent` or `world`; default `region`), `width_km` (the exact width of the view, 40 to 18000, in place of `zoom`), `also` (up to six other places, each `lat`, `lon`, `label`, shown as small dots), `modern: false` (hide today's borders and country names). A map scene needs no `prompt`. |
| `sound` | a scene | A **sound effect** from the catalogue below, by its name: `"sound": "boom"`. `"boom@end"` lands it after the scene's last word instead of before its first. In full: `{"name": "riser_short", "at": "start", "level": -4}` (`level` is decibels, -18 to +6). Several: `"sounds": ["riser_short", "boom@end"]`. A sound that *leads up* to its moment (a riser, a reverse swell) ends there: `"riser_short"` on a scene is heard during the two seconds before that scene is spoken. |
| `effect` | a scene | An **effect on the picture** from the list below: `"effect": "flash"`. A *moment* (flash, shake) lands where the scene starts to be spoken, or with `"flash@end"` where it ends. A *stretch* (black and white, blur) is on for the whole scene; give the same one to neighbouring scenes to keep it on. In full: `{"name": "shake", "at": "end", "strength": 1.5, "seconds": 0.8}` (`strength` 0.5 to 1.5). Several: `"effects": ["flash", "bw"]`. |
| `camera` | a scene | A **camera move** on this scene's picture or animated clip, from the list below: `{"move": "push_in", "x": 0.5, "y": 0.35, "amount": 0.3}`. `x` and `y` say where in the frame the move goes, from 0 to 1 counted from the top left corner (a face in a portrait frame is usually about `"y": 0.3`); `amount` is how far it zooms, 0.08 to 0.8. A `pan` also takes `x2`, `y2`, where it ends. Just the name works too: `"camera": "push_in"` goes to the middle. |
| `media` | a scene | A **video file of the user's own** (the channel's opening clip, a jingle, something filmed elsewhere) plays just before this scene, with its own picture and sound: `"media": "C:/Users/me/Videos/intro.mp4"`, the full path of the file on this machine. `"media": "C:/Users/me/Videos/intro.mp4@after"` plays it after the scene instead (on the last scene, to close the video); in full, `{"file": "C:/Users/me/Videos/intro.mp4", "at": "after"}`. The file is copied into the video's own folder. The narration and the music wait while it plays, so the video is longer by the clip. |
| `timeline` | a scene | A date on a **timeline strip** along the bottom of the frame: an axis from the earliest date to the latest, a tick for every dated scene, and a marker that slides to this scene's date when it starts to be spoken. `date` (at most 14 characters, with the year in figures: `"1978"`, `"Nov 12, 1988"`, `"Late 1960s"`, `"Fall 1986"`) is shown large above the marker; `label` (at most 36 characters) says what happened and stays for eight seconds. Also written `"Nov 12, 1988 \| Second day of digging"`. The strip is not up all the time: it comes up just before the marker moves, stays for eight seconds after, and is away until the next date (dates closer together than that keep it up). `"timeline": "end"` on a scene takes it off when that scene has been spoken; with no `"end"` it leaves after the last dated scene. Dates after an `"end"` start a new strip with its own axis. |

### What `sound`, `effect` and `camera` can name

Before directing with these, print the lists as this machine has them (the
recorded sounds are files the user has added, so they differ from one machine
to another):

```
.venv/Scripts/python.exe -m app.services.scene_plan --catalogue
```

The sounds the app makes itself are always there:

| Sound | What it is |
| --- | --- |
| `whoosh`, `whoosh_long` | Something passing: for a cut, a move to a new place or time. |
| `riser_short`, `riser_long` | Two or four seconds that rise to the moment and stop dead on it. |
| `reverse_swell` | A swell that grows into the moment. |
| `sub_drop` | A low note falling away: the floor going out. |
| `boom` | A large low hit with a long tail. Heavier than `impact`. |
| `braam` | A low brass blast: the trailer sound. Once a video at most. |
| `heartbeat` | Five seconds of heartbeat. |
| `clock_tick` | Six seconds of a clock. |
| `drone` | Twelve seconds of a low, uneasy tone. |
| `ear_ring` | A high ringing in the ears: shock, aftermath. |
| `monitor_beep`, `flatline` | A heart monitor, and the monitor going flat. |
| `static` | A burst of radio static. |
| `tape_rewind` | A tape winding back: going back in time. |

Recorded sounds, when the catalogue lists them, are things like
`camera_shutter`, `door_knock`, `door_slam`, `key_in_lock`, `typing_fast`,
`typewriter`, `phone_buzz`, `footsteps_wood`, `paper_rustle`, `thunder` and
`rain_heavy`. Only name one the catalogue printed.

| Effect | Kind | What it is |
| --- | --- | --- |
| `flash` | moment | A white flash that fades: a camera, a reveal. |
| `dip` | moment | The picture blinks to black and comes back. |
| `shake` | moment | The frame shakes and settles: an impact. |
| `punch` | moment | A quick jolt in and back: emphasis on one word. |
| `glitch` | moment | Colours split and jump, as a broken signal does. |
| `bw` | stretch | Black and white: a memory, an old record. |
| `blur` | stretch | Out of focus: something not yet known. |
| `vhs` | stretch | Colour fringes and noise, as on a worn tape. |
| `grain` | stretch | Coarse film grain. |
| `vignette` | stretch | Dark edges: closing in. |
| `negative` | stretch | Light and dark swapped: an X-ray, a shock. Keep it short. |

| Camera move | What it is |
| --- | --- |
| `push_in` | Moves slowly in on the point for the whole scene. The default choice. |
| `punch_in` | Jumps in on the point as the scene starts, and holds. |
| `pull_out` | Starts close on the point and opens to the whole picture: a reveal. |
| `pan` | Travels from `x`, `y` to `x2`, `y2`: from one person to another, along a street. |
| `drift` | Stays near the point, wandering a little, as a hand-held camera does. |
| `hold_snap` | Still until the end of the scene, then snaps in on the point. |

How to use them:

- **Sounds.** A sound belongs to something the narration says or the picture
  shows: a `camera_shutter` on the photograph, `typing_fast` when he types,
  a `door_slam` when she leaves, a `riser_short` into the reveal, a `boom` on
  the worst sentence of the story. One every twenty to thirty seconds is a lot;
  a video with a sound on every scene is a cartoon. Do not put a `boom` and an
  `impact` on the same scene, or a sound on a scene that has `"music": "off"`
  for silence: the silence is the effect there.

- **Effects.** Pair a moment with its sound: `flash` with `camera_shutter`,
  `shake` with `boom` or `impact`, `glitch` with `static`. Use a stretch for a
  change of time or of truth: `bw` over a flashback, `vhs` over what was
  recorded on tape, `blur` over what nobody saw. A handful in a video. Never
  the same moment effect on two scenes in a row.

- **Camera.** Without one, every picture drifts the same slow way. Use
  `push_in` on the face when the sentence is about that person, `punch_in` on
  a detail the narration names (the ring, the signature), `pull_out` when the
  sentence widens the view, `pan` across a place. Give `x` and `y` from what
  the prompt puts where: you wrote the prompt, so you know the subject is in
  the upper third or to the left. When unsure, use the middle. Leave most
  scenes without one: a move on every scene is as flat as none. Not on a map
  scene, which already moves.

- **Media clip.** Only when the user asks for one and gives the file (ask
  for its full path; there is no list of them). It goes on the scene that
  starts the story proper, right after the hook or the cold open (the scene
  after the title, when there is one), on scene 1 when the user wants the
  video to open with it, and never in the middle of a sentence: the scene
  before it must end its sentence. A closing one is `"@after"` on the last
  scene. It needs no Finish look.

- **Timeline.** Use it where the story moves through dates faster than a
  viewer can hold them: a biography told in a minute, the months before a
  crime, a manhunt day by day, a trial. Put a date on every scene whose
  narration gives one, in the narration's own order (a step back in time moves
  the marker back), and write the `label` as the event in four or five words,
  not the sentence again. One strip can run for most of a video: start it
  where the story becomes chronological and end it after the last date. Do not
  run it over a cold open that is told out of order. Positions follow the
  dates, so a decade of nothing shows as a gap and a busy month as a cluster;
  give the day or month when you have it. It shares the screen with cards (top
  left) and gives way to the title.

- **Title.** Put it on the line that ends the cold open and sends the story
  back to the start ("To answer that, we have to go back to the beginning."),
  not on the first scene: the first scene is the hook. `text` is the name of
  the person or the case; `tagline` is the angle. The title scene cannot also
  carry a card or a stat. Use `"on": "black"` when the cold open ends on a
  held beat ("This is how it stayed hidden."): put the title on the next
  scene and a `pause_after` of 3 to 4 seconds on the line before it, so the
  name lands alone in the silence.
- **Cold-open score.** Add `"score": "cold open"` to the title when the
  video opens with a cold open of its own, half a minute to a minute and a
  half of the story's worst facts before the title; it goes well with
  `"on": "black"`. It needs the title at least 12 seconds in, and it changes
  with the pictures, so a cold open of short scenes (two to four seconds
  each) gives it more to play on. Up to the title it replaces the music and
  every `impact`, so write no `impact` or `"music": "off"` on those scenes.
  Leave it out for a video whose title is on the first scenes, or one that is
  calm from the start.
- **Stats.** For the numbers a cold open or a summing-up is built on: bodies,
  dollars, years, victims. One per sentence that states a figure, and only
  where the figure is the point of the sentence; three in a row is a strong
  run, more than that in a minute stops being read. Write the figure as the
  viewer should remember it ("$87,000", not "about eighty seven thousand
  dollars") and let the caption carry the hedge ("Approximate total in benefit
  checks"). A stat shares the lower left with the timeline strip, which steps
  aside for it, so avoid putting one on a dated scene.
- **Cards.** About one every ninety seconds at most: three to six in a
  five-minute video, up to nine or ten in a fifteen-minute one. A card names
  what the viewer needs to hold on to: a date and place when the story jumps in
  time, a person when they enter, a location that matters. Put the card on the
  scene where the name or date is spoken. Leave at least seven seconds between
  two cards. Write years as digits on a card ("December 1978"), though the
  narration spells them out.
- **A card is a claim.** It is on screen in large type with nobody's voice to
  soften it. Write on it only what the narration says, or what you have
  checked as carefully as the script: a person's office and dates, a place, a
  year. If you cannot check a subtitle, leave it out and keep the name alone.
  Tell the user which card texts are not taken from the narration.
- **Pauses.** One second after a line that should hang in the air ("He never
  came back."), half a second before a turn. Five to ten in a fifteen-minute
  video; a pause after every line is just a slow narrator. Never pause in the
  middle of a thought.
- **Impacts.** At most one for every two minutes, on the lines the story turns
  on: the discovery, the name, the evidence that breaks the case, the verdict.
  They stop landing when there are many. An impact works best at the `"end"` of
  the line that delivers the fact, with the music already off.
- **Music off.** For the two or three sequences that should feel exposed: the
  moment of discovery, a disappearance, a death. Mark every scene of the
  sequence, usually three to six scenes. What matters is the time: the music
  takes four seconds to fade, so a stretch under about six seconds is
  swallowed by the fade, and one short scene alone is never enough. A shorter
  silence of two or three scenes works in one place, right before the title.
  The music takes a few seconds to return, so do not mark sequences closer
  than about twenty seconds apart. A longer video can carry one more sequence,
  for example the closing lines.
- **Ambience.** Under a music-off sequence, so the silence is a place and not a
  dropout: `"room"` for a crawl space, a cell, an interview room; `"wind"` for a
  winter street, a riverbank, a graveyard. Also under establishing exteriors.
  It is quiet by design; do not put it under every scene.
- **Maps.** When the story names a place the viewer cannot picture: the first
  time the setting is named, when the story moves somewhere new, when distance
  matters (how far apart two places are, how far someone travelled). One to
  three in a video; a map is information, and a video that keeps cutting to
  maps feels like a lecture. Put it on the scene whose narration says the
  place.
  - `zoom` decides what the viewer learns. `city` (120 km across) shows a
    city and its surroundings; `area` (400 km) an island or a stretch of
    coast; `region` (900 km) a state or a small country; `country` (2200 km) a
    large country; `continent` (6500 km) and `world` (17000 km) the big
    picture. Pick the level at which the place is recognisable against its
    surroundings. When none fits, give `width_km` instead; it wins over
    `zoom`. Up to `country` the app adds the continent inset by itself. The
    picture also pushes in slowly while it is on screen, like every other
    scene.
  - `label` is the place as the story calls it; `sublabel` is what locates it
    for a modern viewer ("North Carolina", "Hatteras Island today").
  - Use `also` when the point is a relationship: where the colonists were, and
    where the message said they had gone.
  - For a story set before the modern states existed, consider
    `"modern": false`: a map of Rome in 897 should not say "Italy" and
    "Kosovo". Keep the modern borders when they are how the viewer will find
    the place ("what is now North Carolina").
  - **Coordinates are claims, and you are writing them from memory.** The
    checker prints where each map's point really is, as a country and the
    nearest named town with the distance. Read that line for every map. If it
    says the point is at sea, in the wrong country, or hundreds of kilometres
    from where the place should be, the numbers are wrong. To check a pair of
    numbers before writing the plan:

    ```
    .venv/Scripts/python.exe -m app.services.locator_map <lat> <lon>
    ```

    If you are not sure where a place was (a lost settlement, a disputed
    site), do not put a marker on a guess: map the nearest place that is
    certain and say so in the `sublabel`, or leave the map out.
  - A map scene cannot also be a `"photo"` scene. It can carry a `card`, but
    the map already names the place, so usually it should not.
- **Respect.** With real victims, direction should make the moment quieter,
  not louder. No impact on a victim's name or on a death itself; drop the music
  and pause instead.

What the app needs for it to work, which you should tell the user:

- a **Finish look** is needed: the plan's `"look"`, or one chosen in the
  new-video form. Without one the classic renderer runs: pauses are still
  recorded, everything else in the direction is ignored. A plan with direction
  should therefore name its look.
- **Pauses** are recorded with Edge voices and Chatterbox. Other voices read
  straight through.
- If a scene's narration is rewritten in the editor and re-recorded, the
  direction on that scene is skipped, because it is found by its words.

## Check it, then hand it over

The app refuses a plan that breaks any of these, so check them yourself first:

- it is valid JSON: one object with a `scenes` list, straight double quotes,
  no comments, no trailing commas, quotes inside text escaped as `\"`;
- between 1 and 600 scenes;
- every scene has a non-empty `narration` and a non-empty `prompt`;
- the scenes' narrations, joined in order, are the script exactly: no full
  stop or capital letter added where a sentence was divided between pictures;
- the last `narration` ends with a full stop, question mark or exclamation
  mark, and so does every scene that has a `pause_after`;
- `image` is exactly `"text"` or `"photo"`;
- every `"photo"` scene has `photo_kind` (`person`, `place` or `thing`) and at
  least one of `photo_name` and `photo_search`;
- `pause_after` is a number from 0.2 to 4; `impact` is `"start"` or `"end"`;
  `music` is `"off"` or absent; `ambience` is `"wind"` or `"room"`;
- every `sound` is a name the catalogue printed, landing `"start"` or `"end"`,
  with a `level` from -18 to 6 if it has one; every `effect` is one of the
  eleven above, at `"start"`, `"end"` or `"whole"`, with a `strength` from 0.5
  to 1.5; every `camera` has a `move` that is one of the six above, `x`, `y`
  (and `x2`, `y2`) from 0 to 1 and an `amount` from 0.08 to 0.8;
- every `media` is the full path of a video file that exists on this
  machine, playing `"before"` or `"after"` its scene;
- every `map` has `lat` from -85 to 85, `lon` from -180 to 180 and a `label`
  of at most 40 characters; `zoom`, if given, is one of `city`, `area`,
  `region`, `country`, `continent`, `world`; `width_km`, if given, is from 40
  to 18000; a map scene is not also a photo scene;
- every `card` has a `title` of at most 40 characters; the `title` has a
  `text` of at most 40 characters and a `scene` that exists and has no card;
- the whole file is under 400,000 characters.

Inside the repository, also run the checker; it reads the file the same way
the app will:

```
.venv/Scripts/python.exe -m app.services.scene_plan storage/scene_plans/<short-slug>.json
```

It prints the number of scenes, the estimated length, which scenes are drawn
from photos, any scene that holds one picture too long, which sentences are
spoken whole across more than one picture, and a `direction:`
line listing the title, cards, pauses, impacts, music-off scenes, ambience,
sound effects, picture effects and camera moves it read, and one `map on scene N:` line for each map saying where its
coordinates really are. Under that it remarks on direction that breaks the
rules above:
more cards or impacts than the length carries, two cards on screen at once, a
music-off stretch too short to hear, two stretches the music cannot return
between. Those are remarks, not refusals: fix each one, or be able to say why
it is right here. Fix what it reports and run it again until it passes; read
the direction line against what you meant. Outside the repository, estimate the
length yourself at about 2.3 spoken words per second.

Then tell the user:

- where the plan is (the file's path, or the block to copy), the number of
  scenes, the estimated length, and how many scenes are drawn from photos;
- what you directed, in one or two lines: the title, how many cards, pauses
  and impacts, and which sequences play without music;
- which look the plan sets, or, if it sets none, to choose a Finish look in
  the form, since the direction needs it;
- to open the editor's new-video form, leave the script box empty, open
  **More script settings**, and paste the file's contents into **Scene plan**;
- that the video stops before any picture is drawn, so they can read the
  prompts, pick the photos, and change anything first;
- that once the narration is recorded, the editor plays the direction back:
  the title and cards appear over the preview, the impacts, ambience and
  music dropouts are heard, and a **Direction** track on the timeline shows
  where each one lands. The first time it takes a few minutes to appear,
  while the app times it against the recording. The colour grade and the
  final sound balance are only in the rendered video.

Do not start the video yourself, and do not call the app's API.

## A video over a real recording

Some videos have no narrator: the sound is a recording that already exists (a
police interview, an emergency call, a court hearing) and the pictures show
what the person is describing. The plan is the same file; what changes is where
the words come from. You do not write them, you write down what is said.

1. **Find the parts.** The user gives a YouTube address and says roughly which
   part they want ("where he describes what he did"). Read the video's own
   captions to find it; nothing is downloaded but the captions:

   ```
   .venv/Scripts/python.exe -m app.services.recording <YouTube address> --captions
   .venv/Scripts/python.exe -m app.services.recording <YouTube address> --captions hammer kitchen
   ```

   Each line is a time in the video and what is said from there; `>>` marks a
   change of speaker. With words after `--captions`, only the lines holding
   one of them are printed, which is the quick way to find a moment in an
   hour-long video and to get the exact time a sentence starts. Take only
   stretches where the recording itself is heard: a channel that publishes
   such a video adds its own narrator and music between the excerpts, and
   those are the channel's work, not the recording. Leave them out, and any
   digression, by naming several parts; they are joined in the order written.
   Start each part about half a second before its first word and end it
   before the next speaker's; times take decimals (`18:55.6`).

2. **Get the sound and hear it.**

   ```
   .venv/Scripts/python.exe -m app.services.recording <YouTube address> "18:55.6-23:09, 23:42.4-24:05.2"
   ```

   It saves the sound as one mp3 under `storage/recordings/` and prints what
   is heard in it, a breath at a time, each with its time **in the recording**
   (not in the YouTube video). It takes about as long as half the recording.
   Read the first and last lines and the lines around each join: if a part
   starts or ends in the middle of a sentence, or catches the channel's
   narrator, move its times and run it again; expect to do that once or
   twice. At most 30 minutes together. Delete the trial files from
   `storage/recordings/` once the parts are right.

3. **Write the narration from what was heard.** Every scene's `narration` is
   words from the recording, in the order they are said, both voices (the
   detective's questions and the answers). Work from both listings: the
   captions and what the command heard each get some words wrong, and usually
   not the same ones. The rules that change:
   - A channel often mutes a word (the verb in "and then I ... him too").
     Write only what can be heard, and tell the user where; do not fill it in.
   - Never add a word nobody says, and never reorder: the narration is shown
     as the subtitles, and each scene is put on screen by finding its words in
     the recording.
   - You may correct what the listing misheard (a name, a mumbled word) and
     leave out fillers ("um", a repeated "okay"). A scene needs most of its
     words to be found, not all of them.
   - Punctuate it as speech: a full stop where a speaker stops. Short answers
     ("A hammer." "Yes.") are their own sentences but rarely their own scenes;
     keep question and answer in one scene unless the picture should change.
   - Leave numbers as they are said; nothing is being read aloud by a voice.
4. **Prompts show what is described, not the room it is said in.** The viewer
   hears an interview and sees the event: the house, the street, the people,
   the hours passing. Cut to the interview room now and then (two people at a
   table, described in full each time) on questions and on lines that describe
   nothing. The respect rule holds exactly as before: no act of violence, no
   wounds, no bodies. When the line is the act itself, show the moment before
   it, the object, the room afterwards, or the speaker's face as he says it.
5. **Direction.** Cards, stats, impacts, `"music": "off"`, ambience, maps and
   the timeline work as usual. Leave out `pause_after`: there is no narrator to
   pause (a pause can be spliced in afterwards with a direction file). A
   recording like this is usually best with no music under most of it; say so
   to the user rather than marking every scene.
6. **Check it against the recording**, after the usual checker:

   ```
   .venv/Scripts/python.exe -m app.services.recording storage/recordings/<file>.mp3 --plan storage/scene_plans/<short-slug>.json
   ```

   Each line is a scene, when it comes on screen, and for how long. Divide a
   scene marked long; join one marked very short to its neighbour. The last
   line says what share of the plan's words were found in the recording: under
   about 85%, look for the scenes whose times look wrong and fix their words.
   The plan checker's estimated length is for a narrator; ignore it here.
7. **Say in the plan which recording it is.** At the top of the file, beside
   `subject`:

   ```json
   "recording": {"url": "<YouTube address>", "parts": "18:55.6-23:09, 23:42.4-24:05.2"}
   ```

   with exactly the parts the narration was written from. The app fetches
   that sound itself when the video is made and uses it in place of a
   narrator; the user uploads nothing and chooses nothing under Voice.

Tell the user, in addition to the usual:

- the plan names its recording, so nothing is chosen under **Voice**;
- the app listens to the recording to time the plan against it, which adds a
  minute or two before the scenes appear;
- which parts of the video you took and what you left out, and that the
  channel's own narration and music are not in it.

### A narrated video with the recording inside it

More often the video has a narrator, and the real sound is played at a few
moments: the confession, the emergency call, the verdict being read. It is an
ordinary narrated plan, written as every section above says, with two
additions.

At the top, the video the sound comes from (no `parts` here):

```json
"recording": {"url": "<YouTube address>"}
```

and, on each scene that should be **heard from the video instead of read by
the narrator**, the part to play:

```json
{ "narration": "What did you use? A hammer.",
  "prompt": "...",
  "recording": "19:36.5-19:48" }
```

- The scene's `narration` is what is said in that part, word for word, by the
  rules of step 3 above. It is shown as the subtitle, and it is how the
  picture is put on screen at the right moment. It is not read aloud.
- An excerpt longer than one picture should hold (about 8 seconds) is several
  scenes in a row, **each with the same `recording` value**; they are played
  as one piece and each picture comes on as its words are said. Two different
  values in a row are two pieces.
- An excerpt starts where the narrator has finished a sentence, and ends on a
  sentence of its own. No `pause_after` on a scene that plays the recording
  (put one on the narrated scene before it if the moment needs air; the app
  already leaves a breath on each side).
- Lead into it in the narration ("This is what he told them.") so the change
  of voice is expected, and keep excerpts short and few: the strongest one or
  two moments, 10 to 40 seconds each. Marking them `"music": "off"` usually
  suits them.
- A scene can name another video with
  `"recording": {"url": "...", "parts": "..."}`.
- Find the parts and write down the words with steps 1 to 3. Without those
  commands (writing the plan somewhere the app is not installed), take the
  words and the times from the video's own captions, and tell the user the
  times are from the captions and may be a second off. If you cannot read
  what is said at all, leave the recording out and say so: an excerpt whose
  `narration` is your own sentence gives a subtitle nobody says.

What happens in the app: the voice reads the narrated scenes, the excerpts
are fetched from YouTube, and they are joined in the plan's order at the same
loudness. Because part of the sound is not the voice's, the whole narration is
timed by listening to it (a minute or two more), and one line cannot be
re-recorded on its own afterwards. Tell the user which moments play the real
sound and how long they are.

## Directing a video that already exists

When the narration is recorded and the user wants a title, cards or sound
added or changed, or wants the narrator to pause where it reads straight
through, the scenes stay as they are. You write a **direction file** that says
what goes on which scene, and one command stores it with the video.
This only works for a video that was made from a scene plan.

The user can also do this by hand in the editor, on any video with a Finish
look: **+ Direction** above the timeline adds a title, a title card, a stat,
an impact, ambience or a stretch without music at the playhead, and each one
is then dragged, stretched or deleted on the Direction track. (A video of
the user's own is a clip of its own on the Video track, between the scenes:
**+ Video** uploads a file and puts it at the cut nearest the playhead, it is
dragged to another cut, and Delete removes it. It needs no Finish look.) What they change
there is kept in `direction.json` in the video's folder, and while that file
exists it decides the title, the stats and the sounds: a direction file
written here for those is stored but not used (the command says so when it
runs). Cards, maps, pauses and timeline dates written here still apply. If the
user has already directed the video in the editor, ask before writing a
direction file over it.

1. List the video's scenes. The task is the id in the editor's address
   (`...?task=<id>`); the whole address works too:

   ```
   .venv/Scripts/python.exe -m app.services.direction_preview <task>
   ```

   Each line is a scene number, roughly when it is spoken, the direction it
   already carries in square brackets, and its narration. Read all of it before
   choosing anything.

2. Write the direction file next to the plans, as
   `storage/scene_plans/<short-slug>.direction.json`:

   ```json
   {
     "title": {"text": "The Cadaver Synod", "tagline": "Rome, 897", "scene": 8},
     "scenes": {
       "1": {"card": {"title": "January 897", "subtitle": "Rome"}},
       "1-7": {"ambience": "room"},
       "5-7": {"music": "off"},
       "48": {"impact": "end"}
     }
   }
   ```

   A `"look"` next to `"title"` (`"look": "cinematic"`) sets the video's
   Finish to that look; without it the Finish stays as it is.

   `scenes` is keyed by scene number, or by a run like `"5-7"`. A scene named
   by several keys gets all of them. The fields are `card`, `stat`, `impact`,
   `music`, `ambience`, `pause_after`, `map`, `timeline`, `sound` (or
   `sounds`), `effect` (or `effects`), `camera` and `media`, with the same
   meanings and the same rules as above. A `camera` or a `media` is put on
   the scene that says that line; leaving it out of the next file takes it
   off. The title takes `"on": "black"` and
   `"score": "cold open"` here too.

3. Store it:

   ```
   .venv/Scripts/python.exe -m app.services.direction_preview <task> storage/scene_plans/<short-slug>.direction.json
   ```

   It prints the same `direction:` line and remarks as the checker. Fix what it
   remarks on and run it again; running it again is how you change anything.

What to know, and tell the user:

- **The file is the whole direction.** Whatever the video's plan directed
  before is replaced, so when changing one card, start from the earlier
  direction file, or rebuild it from the listing.
- **Pauses are spliced into the recording.** A `pause_after` here does not
  re-record anything: real silence is cut into the narration after that
  scene's last word, at the quietest point of the gap, and the subtitles, the
  word timings and the timeline move with it. The picture showing that line
  holds for the pause, and the video gets longer by the sum of the pauses.
  Because it is rebuilt from the untouched recording each time, changing a
  pause or leaving it out of the next file is all it takes to change or remove
  it. A pause that was recorded with the voice when the video was made cannot
  be removed or shortened this way.
- **A map replaces that scene's picture.** The scene that speaks the line gets
  the map in place of the image it had. The earlier picture is not lost: it is
  in the scene's picture history in the editor and can be put back there.
  Leaving the map out of the next file does not put it back by itself; the
  command says so. Tell the user which pictures were replaced.
- A pause needs the narration to have been timed word by word. If it never
  was, the command does that first, which takes a few minutes.
- Without pauses in the file, nothing else changes: not the narration, the
  pictures or the timeline. The video's file as it was before the first change
  is kept beside it as `script.before-direction.json`; the untouched narration
  and subtitles are kept as `narration.before-pauses.mp3` and
  `subtitle.before-pauses.srt`.
- The editor shows the new direction on its **Direction** track as soon as the
  page is reloaded. The finished video changes only when it is rendered again.
- The command says so if the video has no **Finish look** (nothing would be
  rendered), or if a `title-cards.json` in the video's folder overrides the
  cards.
