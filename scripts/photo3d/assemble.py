"""Turn a short's rendered frames, narration and captions into the finished video.

usage: python assemble.py <folder> <music file> [frames per second]

<folder> holds frames/f_0000.jpg ..., vo.mp3, words.json (narrate.py),
captions.txt and sounds.json; it gets captions.ass and final.mp4.

captions.txt: one caption per line, in the narration's own words; a line
"eight hundred and sixty => 860" is shown as its right side while its left side
is spoken. Each caption appears on its first word and stays until the next.

sounds.json: [{"t": seconds, "kind": "whoosh" | "pop" | "ticks", "for": seconds}]
"""
import json
import subprocess
import sys
from pathlib import Path

WIDTH, HEIGHT = 1080, 1920
CAPTION_Y = int(HEIGHT * 0.78)


def stamp(seconds: float) -> str:
    hundredths = int(round(seconds * 100))
    return f"{hundredths // 360000}:{hundredths // 6000 % 60:02d}:{hundredths // 100 % 60:02d}.{hundredths % 100:02d}"


def captions(home: Path, end: float) -> None:
    words = json.loads((home / "words.json").read_text(encoding="utf-8"))
    shown, at = [], 0
    for line in (home / "captions.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        spoken, _, text = line.partition("=>")
        count = len(spoken.split())
        if at + count > len(words):
            raise SystemExit(f"captions.txt has more words than the narration, at: {line}")
        shown.append((words[at]["t0"], (text or spoken).strip()))
        at += count
    if at != len(words):
        raise SystemExit(f"captions.txt covers {at} of the narration's {len(words)} words")
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Plain,Tahoma,70,&H00FFFFFF,&H00FFFFFF,&H00000000,&H66000000,-1,0,0,0,100,100,0,0,1,3.5,2,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for i, (start, text) in enumerate(shown):
        until = shown[i + 1][0] if i + 1 < len(shown) else end
        lines.append(f"Dialogue: 0,{stamp(start)},{stamp(until)},Plain,,0,0,0,,{{\\pos({WIDTH // 2},{CAPTION_Y})}}{text}")
    (home / "captions.ass").write_text(head + "\n".join(lines) + "\n", encoding="utf-8")


def sound_inputs(sounds: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """ffmpeg inputs and filters that make each sound effect and place it in time."""
    inputs, filters, names = [], [], []
    for i, sound in enumerate(sounds):
        n = i + 2  # after the narration and the music
        long = float(sound.get("for", 0.4))
        delay = int(sound["t"] * 1000)
        if sound["kind"] == "whoosh":
            inputs += ["-f", "lavfi", "-t", f"{long}", "-i", "anoisesrc=color=pink:amplitude=0.9:sample_rate=44100"]
            shape = (f"bandpass=f=900:width_type=o:w=2.2,"
                     f"volume='0.9*sin(PI*t/{long})^2':eval=frame,"
                     f"aphaser=in_gain=0.6:out_gain=0.8:delay=2:decay=0.5:speed=1.4")
        elif sound["kind"] == "pop":
            inputs += ["-f", "lavfi", "-t", "0.22", "-i", "aevalsrc='sin(2*PI*(160+900*t)*t)*exp(-14*t)':s=44100"]
            shape = "volume=0.8"
        else:  # ticks while a number counts up
            inputs += ["-f", "lavfi", "-t", f"{long}",
                       "-i", "aevalsrc='sin(2*PI*2100*t)*exp(-90*mod(t,0.07))*0.5':s=44100"]
            shape = "volume=0.5"
        filters.append(f"[{n}:a]{shape},aformat=channel_layouts=stereo,adelay={delay}|{delay}[s{i}]")
        names.append(f"[s{i}]")
    return inputs, filters, names


def main(folder: str, music: str, fps: str = "30") -> None:
    home = Path(folder).resolve()
    count = len(list((home / "frames").glob("f_*.jpg")))
    end = count / float(fps)
    captions(home, end)
    sounds = json.loads((home / "sounds.json").read_text(encoding="utf-8"))
    extra, sound_filters, sound_names = sound_inputs(sounds)
    video = len(sounds) + 2
    picture = (
        f"[{video}:v]format=gbrp,split[sharp][soft];"  # in RGB: a screen blend of YUV planes tints the picture
        "[soft]curves=all='0/0 0.72/0 1/1',gblur=sigma=22[halo];"
        "[sharp][halo]blend=all_mode=screen:all_opacity=0.55,"
        "vignette=angle=PI/8,format=yuv420p,noise=c0s=3:c0f=t,"
        "subtitles=captions.ass:fontsdir='C\\:/Windows/Fonts',format=yuv420p[v]"
    )
    sound = (
        "[0:a]aformat=channel_layouts=stereo,loudnorm=I=-16:TP=-1.5:LRA=7[voice];"
        f"[1:a]aformat=channel_layouts=stereo,atrim=0:{end},loudnorm=I=-29:TP=-6,"
        f"afade=t=in:d=0.3,afade=t=out:st={end - 0.6}:d=0.6[bed];"
        + ";".join(sound_filters) + ";"
        + f"[voice][bed]{''.join(sound_names)}amix=inputs={2 + len(sounds)}:normalize=0:duration=longest,"
        f"alimiter=limit=0.95,atrim=0:{end}[a]"
    )
    command = ["ffmpeg", "-v", "error", "-y", "-i", "vo.mp3", "-ss", "8", "-i", str(Path(music).resolve()), *extra,
               "-framerate", fps, "-i", "frames/f_%04d.jpg",
               "-filter_complex", picture + ";" + sound, "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-crf", "18", "-preset", "slow", "-r", fps,
               "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "final.mp4"]
    subprocess.run(command, cwd=home, check=True)
    print("made", home / "final.mp4", f"{end:.2f}s")


if __name__ == "__main__":
    main(*sys.argv[1:])
