---
name: scene-plan
description: Write a scene plan for a MoneyPrinterTurbo video - the narration divided into scenes, one image prompt per scene, which scenes are drawn from a real photo (image-to-image) instead of from text, and the direction of the edit (title, title cards, pauses, impacts, music dropouts, ambience, locator maps) - and export it as a JSON file to paste into the editor's new-video form. Also plan a narrated video that plays real sound from a YouTube video at some moments (a confession, an emergency call), or a video made entirely over such a recording, where the pictures show what is being said. Also add or change the direction of a video that already exists, without re-recording it. Use when asked to plan, storyboard, direct or divide a video into scenes, to turn a topic or a finished script into a scene plan, or to add a title, cards, impacts, pauses, silence, ambience or a map to an existing video.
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
   the model has never seen the other pictures.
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
| `timeline` | a scene | A date on a **timeline strip** along the bottom of the frame: an axis from the earliest date to the latest, a tick for every dated scene, and a marker that slides to this scene's date when it starts to be spoken. `date` (at most 14 characters, with the year in figures: `"1978"`, `"Nov 12, 1988"`, `"Late 1960s"`, `"Fall 1986"`) is shown large above the marker; `label` (at most 36 characters) says what happened and stays for eight seconds. Also written `"Nov 12, 1988 \| Second day of digging"`. The strip is not up all the time: it comes up just before the marker moves, stays for eight seconds after, and is away until the next date (dates closer together than that keep it up). `"timeline": "end"` on a scene takes it off when that scene has been spoken; with no `"end"` it leaves after the last dated scene. Dates after an `"end"` start a new strip with its own axis. |

How to use them:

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
line listing the title, cards, pauses, impacts, music-off scenes and ambience
it read, and one `map on scene N:` line for each map saying where its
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
is then dragged, stretched or deleted on the Direction track. What they change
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
   `music`, `ambience`, `pause_after`, `map` and `timeline`, with the same
   meanings and the same rules as above. The title takes `"on": "black"` and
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
