"""Blender scenes of the short "How big is all the water on Earth?".

Run inside Blender:

    blender -b --factory-startup -P water_film.py -- --home <folder> [--scale 0.5]
        [--frames 0-944 | --stills 10,80,200]

<folder> holds assets/ (textures made by dry_earth.py) and gets
frames/f_0000.jpg ... Every moving thing is a function of the time in seconds,
written as one key per frame, so a frame is the same however it is reached and
the renderer can blur what moves.
"""
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kit import *  # noqa: E402,F401,F403 - the kit is this script's vocabulary

END = 31.5
KM = R / 6371.0
BALL_R = 1385.0 / 2 * KM  # all the water (USGS: about 860 miles across)
LAKE_R = 56.2 / 2 * KM  # lakes and rivers (USGS: about 35 miles across)
GIANT_R = 170.0

# Where each part of the narration starts, in seconds (from words.json).
T_SPACE = 1.90  # "every ocean"
T_ROLL = 4.50  # "and rolled it into a single ball"
T_EXPECT = 6.55  # "you'd expect something enormous"
T_COVERS = 8.50  # "After all, water covers almost three quarters"
T_BUT = 12.25  # "But that ball would be only about 860 miles wide"
T_SIT = 16.05  # "small enough to sit on the western United States"
T_FRESH = 18.95  # "And the fresh water you can actually reach"
T_THATS = 23.15  # "That's a ball just thirty-five miles across"
T_SO = 26.20  # "So the blue planet is really a dry rock"
T_FILM = 29.20  # "a thin wet film on top"

BALL_SITE = (40.0, -108.0)
LAKE_SITE = (31.0, -100.0)
SUN_SITE = (16.0, -104.0)

BALL_AT = local(BALL_SITE, up=BALL_R)
LAKE_AT = local(LAKE_SITE, up=LAKE_R)
GATHER_AT = globe(40, -110, 190)


def lake_place(t):
    """The small ball leaves the big one and comes down on its own place."""
    leave = BALL_AT + (LAKE_AT - BALL_AT).normalized() * (BALL_R * 0.96)
    x = smooth(span(t, T_FRESH + 0.35, T_FRESH + 2.5))
    lift = globe(*LAKE_SITE, 1.0) * (math.sin(x * math.pi) * 2.2)
    return leave.lerp(LAKE_AT, x) + lift


def whip_at(t):
    return whip(t, (T_EXPECT, T_COVERS, T_BUT))


FLIGHT = [  # the one long flight from "But that ball" to the end: time, camera, looks at, view angle, f-stop
    (T_BUT, globe(25, -110, 470), ORIGIN, 45, 16),
    (13.6, globe(27, -110, 330), BALL_AT * 0.6, 45, 16),
    (T_SIT, local(BALL_SITE, 5, -70, 38), BALL_AT + globe(*BALL_SITE, 4), 40, 0.35),
    (T_FRESH, local(BALL_SITE, 40, -42, 14), BALL_AT, 40, 0.3),
    (20.3, local(LAKE_SITE, 10, -16, 7), lake_place(20.3), 38, 0.6),
    (21.6, local(LAKE_SITE, -3, -8, 2.5), LAKE_AT, 36, 1.4),
    (T_THATS, local(LAKE_SITE, -4.6, -1.6, 1.1), LAKE_AT + globe(*LAKE_SITE, 0.45), 35, 1.4),
    (25.45, local(LAKE_SITE, -4.2, -2.6, 1.3), LAKE_AT + globe(*LAKE_SITE, 0.45), 35, 1.4),
    (T_SO, local(LAKE_SITE, -4, -38, 22), local(BALL_SITE, 0, -8, 6), 45, 2.0),
    (28.3, globe(24, -105, 330), ORIGIN, 45, 16),
    (END, globe(18, -88, 520), ORIGIN, 45, 16),
]


def camera_at(t):
    """Where the space camera is, what it looks at, its view angle, f-stop and up."""
    up = Z
    if t < T_ROLL:  # straight up out of the Pacific until the whole planet shows
        x = span(t, T_SPACE, T_ROLL)
        far = lerp(100.9, 540.0, ease_out(x, 2.4))
        pos = globe(lerp(8, 24, smooth(x)), lerp(-138, -112, smooth(x)), far)
        spin = Matrix.Rotation(math.radians(lerp(70, 0, ease_out(x, 2))), 3, pos.normalized())
        return pos, ORIGIN, 45, 16, spin @ Z
    if t < T_EXPECT:  # the drops rise; the camera tilts up after them
        x = span(t, T_ROLL, T_EXPECT)
        pos = globe(lerp(27, 28.5, x), lerp(-126, -124, x), 155)
        look = globe(38, -108, 100).lerp(GATHER_AT, smooth(x * 1.25))
        return pos, look, 50, 16, pos.normalized()
    if t < T_COVERS:  # the ball you would expect, beside the planet
        x = span(t, T_EXPECT, T_COVERS)
        pos = globe(22, lerp(-108, -100, x), lerp(980, 860, x))
        f = (-pos).normalized()
        u = f.cross(Z).normalized().cross(f)
        return pos, u * 150, 50, 16, Z
    if t < T_BUT:  # the wet planet turning under "71%"
        x = span(t, T_COVERS, T_BUT)
        pos = globe(22, lerp(-150, -80, x), lerp(560, 520, x))
        f = (-pos).normalized()
        u = f.cross(Z).normalized().cross(f)
        return pos, u * 22, 45, 16, Z
    pos = spline([(k[0], k[1]) for k in FLIGHT], t)
    look = spline([(k[0], k[2]) for k in FLIGHT], t)
    if T_FRESH + 0.35 < t < 21.6:  # keep the small ball in view while it travels
        look = look.lerp(lake_place(t), 0.6)
    angle = spline([(k[0], k[3]) for k in FLIGHT], t)
    stop = max(0.2, spline([(k[0], k[4]) for k in FLIGHT], t))
    near = 1 - smooth(span(pos.length - R, 110, 260))  # close to the ground, up is away from it
    up = Z.lerp(pos.normalized(), near).normalized()
    return pos, look, angle, stop, up


def studio_camera_at(t):
    """The opening: around a glass of water, then into it."""
    look = Vector((0, 0, 0.078))
    x = span(t, 0.0, T_SPACE)
    turn = math.radians(lerp(-62, -98, x))
    far = lerp(0.5, 0.27, smooth(span(t, 0, 1.45))) * lerp(1.0, 0.03, span(t, 1.45, T_SPACE) ** 2)
    high = lerp(0.21, 0.085, smooth(span(t, 0, 1.6)))
    pos = Vector((math.cos(turn) * far, math.sin(turn) * far, high))
    return pos, look, 34, 3.2, Z


def drained(t):
    """How much of the sea is gone, 0..1."""
    return smooth(span(t, T_BUT + 0.1, T_BUT + 1.25)) - smooth(span(t, T_FILM, T_FILM + 1.5))


def ball_size(t):
    return ease_back(span(t, T_BUT + 0.3, T_BUT + 1.3)) * (1 - smooth(span(t, T_FILM, T_FILM + 1.4)))


def lake_size(t):
    return smooth(span(t, T_FRESH + 0.35, T_FRESH + 0.9)) * (1 - smooth(span(t, T_FILM, T_FILM + 1.2)))


def build_space(assets, first, last):
    scene, camera = space_scene()
    gone, cloud_there, air_there = add_earth(scene, assets, SUN_SITE)

    water = water_material()
    ball = sphere(scene, "ball", 1.0, water, segments=128)
    lake = sphere(scene, "lake", 1.0, water, segments=96)
    gather = sphere(scene, "gather", 1.0, water, segments=96)
    giant_look, giant_there = glow_material(
        "giant", (0.35, 0.8, 1.0), 2.4, [(0.0, 0.07), (0.55, 0.14), (0.9, 0.9), (1.0, 0.5)])
    giant = sphere(scene, "giant", 1.0, giant_look, segments=128, shadow=False)

    ink = plain_material("counter", (0.82, 0.93, 1.0), rough=0.4, glow=2.4)
    red = plain_material("arrow", (0.86, 0.06, 0.1), rough=0.25, glow=0.25)
    share = label(scene, "share", "0%", 62.0, ink, camera)
    share_note = label(scene, "share_note", "OF THE SURFACE", 15.0, ink, camera)
    miles = label(scene, "miles", "0 MILES", BALL_R * 0.42, ink, camera)
    small = label(scene, "small", "0 MILES", LAKE_R * 0.6, ink, camera)
    pointer = arrow(scene, red)

    rng = random.Random(7)
    drops = []
    for i in range(110):
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=1.0)
        drop = bpy.context.active_object
        drop.name = f"drop{i:03d}"
        bpy.ops.object.shade_smooth()
        drop.data.materials.append(water)
        start = globe(40 + rng.uniform(-17, 15), -110 + rng.uniform(-24, 22), R + 0.3)
        drops.append((drop, start, rng.uniform(0.0, 0.5), rng.uniform(0.4, 0.5), rng.uniform(0.5, 1.5),
                      Vector((rng.uniform(-1, 1), rng.uniform(-1, 1), rng.uniform(-1, 1))) * 6.0))

    def counters(now, *_):
        t = now.frame_current / FPS
        share.data.body = f"{counter(t, 9.45, 10.75, 71)}%"
        miles.data.body = f"{counter(t, 13.75, 15.0, 860)} MILES"
        small.data.body = f"{counter(t, 23.75, 24.7, 35)} MILES"

    bpy.app.handlers.frame_change_pre.append(counters)

    spin = None
    for frame in range(first - 1, last + 2):
        t = frame / FPS
        pos, look_at, angle, stop, up = camera_at(t)
        spin = aim(camera, pos, look_at, up, angle, stop, frame, whip_at(t), spin)
        f = (look_at - pos).normalized()
        cam_up = f.cross(up).normalized().cross(f)

        key_value(gone, drained(t), frame)
        key_value(air_there, smooth(span(pos.length - R, 70, 260)), frame)
        key_value(cloud_there, 1 - smooth(span(t, T_BUT + 0.1, T_BUT + 0.9)) + smooth(span(t, T_FILM + 0.5, T_FILM + 1.8)),
                  frame)
        size = ball_size(t)
        key(ball, "scale", (BALL_R * size,) * 3, frame)
        key(ball, "location", local(BALL_SITE, up=BALL_R * size), frame)
        size = lake_size(t)
        key(lake, "scale", (LAKE_R * size,) * 3, frame)
        key(lake, "location", lake_place(t), frame)

        rolling = T_ROLL <= t < T_EXPECT
        x = span(t, T_ROLL, T_EXPECT)
        grown = 14.0 * ease_out(span(x, 0.25, 1.0), 2) if rolling else 0.0
        key(gather, "scale", (grown,) * 3, frame)
        key(gather, "location", GATHER_AT, frame)
        for drop, start, wait, takes, width, drift in drops:
            y = span(x, wait, wait + takes) if rolling else 0.0
            going = 0.0 < y < 1.0
            way = y * y
            place = start.lerp(GATHER_AT, way) + drift * math.sin(way * math.pi)
            key(drop, "location", place, frame)
            key(drop, "scale", ((width * (1 - 0.4 * way)) if going else 0.0,) * 3, frame)

        expecting = T_EXPECT <= t < T_COVERS
        grow = ease_back(span(t, T_EXPECT + 0.05, T_EXPECT + 0.8)) if expecting else 0.0
        key(giant, "scale", (GIANT_R * grow,) * 3, frame)
        key(giant, "location", cam_up * 265.0 - f * 40.0, frame)

        covering = T_COVERS <= t < T_BUT
        pop = ease_back(span(t, 9.3, 9.7)) if covering else 0.0
        key(share, "scale", (pop,) * 3, frame)
        key(share, "location", cam_up * 178.0 - f * 120.0, frame)
        key(share_note, "scale", (pop,) * 3, frame)
        key(share_note, "location", cam_up * 138.0 - f * 120.0, frame)

        pop = ease_back(span(t, 13.6, 13.95)) * (1 - smooth(span(t, T_FRESH + 0.2, T_FRESH + 0.7)))
        key(miles, "scale", (pop,) * 3, frame)
        key(miles, "location", BALL_AT + cam_up * (BALL_R * 1.42), frame)

        pop = ease_back(span(t, 23.6, 23.9)) * (1 - smooth(span(t, T_SO + 1.2, T_SO + 1.8)))
        key(small, "scale", (pop,) * 3, frame)
        key(small, "location", LAKE_AT + cam_up * (LAKE_R * 3.3), frame)
        aside = f.cross(cam_up)
        bob = 0.12 * math.sin(t * 9.0)
        tip = LAKE_AT + (cam_up * 0.86 + aside * 0.5).normalized() * (LAKE_R * (1.5 + bob))
        key(pointer, "scale", (LAKE_R * 0.9 * pop,) * 3, frame)
        key(pointer, "location", tip, frame)
        pointer.rotation_mode = "QUATERNION"
        key(pointer, "rotation_quaternion", (tip - LAKE_AT).to_track_quat("Z", "Y"), frame)
    return scene


def build_studio(assets, first, last):
    scene, camera = studio_scene()
    glass_of_water(scene)

    spin = None
    for frame in range(first - 1, last + 2):
        pos, look_at, angle, stop, up = studio_camera_at(frame / FPS)
        spin = aim(camera, pos, look_at, up, angle, stop, frame, 0.0, spin)
    return scene


run(END, [(0, build_studio), (int(round(T_SPACE * FPS)), build_space)])
