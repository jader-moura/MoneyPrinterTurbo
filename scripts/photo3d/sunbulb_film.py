"""Blender scenes of the short "A light bulb of the sun".

Run inside Blender:

    blender -b --factory-startup -P sunbulb_film.py -- --home <folder> [--scale 0.4]
        [--frames 0-1013 | --stills 10,80,200]

The film goes back and forth between a dark studio with a table lamp (metres)
and the sun (radius R at the origin). Each visit is its own scene; both are
drawn with Eevee.
"""
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kit import *  # noqa: E402,F401,F403 - the kit is this script's vocabulary

END = 33.8

# Where each visit starts, in seconds (from words.json).
T_FLY = 1.05  # "flew to the sun, scooped out a ball the size of a light bulb"
T_HOME = 4.95  # "and brought it home as a lamp"
T_SURFACE = 7.00  # "From the surface, you'd carry almost nothing..."
T_FLASH = 13.05  # "One flash, and it's gone"
T_CORE = 15.40  # "So you dig down to the core"
T_HEAVY = 17.60  # "Now your bulb weighs almost forty pounds..."
CUTS = (T_FLY, T_HOME, T_SURFACE, T_FLASH, T_CORE, T_HEAVY)

# Moments inside the last visit to the studio.
T_DROP = 18.50  # "weighs": the lamp gives way
T_BLAST = 23.70  # "explodes"
T_HOLD = 26.50  # "And if you could hold it together?"
T_COMPOST = 30.10  # "a handful of compost"
T_NIGHT = 32.40  # "a night light"

BULB_AT = Vector((0, 0, 0.235))
BULB_R = 0.03
STEM = 0.165  # the lamp's stem, base to socket
HOLD_AT = Vector((0, 0, 0.085))
COMPOST_AT = Vector((-0.062, -0.01, 0))
NIGHT_AT = Vector((0.062, -0.01, 0))


# ------------------------------------------------------------------ the studio

def crushed(t):
    """How far the lamp has given way under the ball, 0..1."""
    return ease_out(span(t, T_DROP, T_DROP + 0.22), 2)


def orb(t):
    """The ball from the sun in the studio: place, size, heat, power, how solid."""
    if t < T_HOME:
        return BULB_AT, 0.0, 0.0, 0.0, 0.0
    if t < T_SURFACE:  # it comes down into the socket
        fall = ease_out(span(t, T_HOME + 0.15, T_HOME + 0.9), 3)
        return BULB_AT + Z * (0.42 * (1 - fall)), 1.0, 0.0, 9.0, 1.0
    if t < T_CORE:  # a wisp of the surface: one flash, then nothing
        flash = span(t, 13.40, 13.48) * (1 - span(t, 13.48, 13.75))
        gone = 1 - smooth(span(t, 13.55, 13.95))
        return BULB_AT, 1.0 + 0.5 * flash, 0.0, 2.5 + 70.0 * flash, (0.3 + 0.7 * flash) * gone
    if t < T_BLAST:  # a ball of the core, far too heavy for the lamp
        return BULB_AT - Z * (STEM * 0.88 * crushed(t)), 1.0, 1.0, 26.0, 1.0
    if t < T_HOLD + 0.3:
        return BULB_AT - Z * (STEM * 0.88), 0.0, 1.0, 26.0, 0.0
    dim = lerp(14.0, 5.0, smooth(span(t, T_COMPOST, END)))
    return HOLD_AT, ease_back(span(t, T_HOLD + 0.3, T_HOLD + 0.7)), 1.0, dim, 1.0


STUDIO_FLIGHT = [  # the last visit: time, camera, looks at
    (T_HEAVY, Vector((-0.12, -0.50, 0.30)), Vector((0, 0, 0.20))),
    (T_DROP, Vector((-0.08, -0.46, 0.27)), Vector((0, 0, 0.20))),
    (19.0, Vector((0.0, -0.50, 0.16)), Vector((0, 0, 0.05))),
    (22.3, Vector((0.12, -0.44, 0.15)), Vector((0, 0, 0.05))),
    (T_BLAST - 0.1, Vector((0.2, -0.62, 0.2)), Vector((0, 0, 0.08))),
    (T_HOLD, Vector((0.0, -0.72, 0.2)), Vector((0, 0, 0.08))),
    (27.3, Vector((-0.1, -0.52, 0.11)), Vector((0, 0, 0.0))),
    (31.0, Vector((0.06, -0.50, 0.09)), Vector((0, 0, 0.0))),
    (END, Vector((0.1, -0.47, 0.085)), Vector((0, 0, 0.0))),
]


def studio_camera(t):
    if t < T_FLY:  # toward the lamp, into its bulb
        x = span(t, 0, T_FLY) ** 1.6
        return Vector((0.22, -0.72, 0.30)).lerp(Vector((0.02, -0.10, 0.24)), x), BULB_AT, 34
    if t < T_SURFACE:
        x = smooth(span(t, T_HOME, T_SURFACE))
        return Vector((-0.2, -0.62, 0.30)).lerp(Vector((-0.06, -0.5, 0.26)), x), Vector((0, 0, 0.19)), 34
    if t < T_CORE:
        x = smooth(span(t, T_FLASH, T_CORE))
        return Vector((0.16, -0.42, 0.28)).lerp(Vector((0.10, -0.34, 0.25)), x), BULB_AT, 34
    pos = spline([(k[0], k[1]) for k in STUDIO_FLIGHT], t)
    look_at = spline([(k[0], k[2]) for k in STUDIO_FLIGHT], t)
    jolt = span(t, T_DROP + 0.18, T_DROP + 0.24) * (1 - span(t, T_DROP + 0.24, T_DROP + 0.7))
    pos = pos + Z * (0.007 * jolt * math.sin(t * 70.0))
    return pos, look_at, lerp(37, 44, smooth(span(t, T_HOLD, 27.3)))


def cylinder(name, radius, depth, z, material, vertices=64):
    """A smooth cylinder standing with its foot at height z; its origin is its foot."""
    bpy.ops.mesh.primitive_cylinder_add(vertices=vertices, radius=radius, depth=depth, location=(0, 0, depth / 2))
    thing = bpy.context.active_object
    thing.name = name
    bpy.ops.object.transform_apply(location=True)
    bpy.ops.object.shade_auto_smooth()
    thing.data.materials.append(material)
    thing.location = (0, 0, z)
    return thing


def build_studio(assets, first, last):
    scene, camera = studio_scene(fast=True, backdrop=(0.05, 0.06, 0.09), stand=(0.9, 0.3, 0.02))
    for node in scene.world.node_tree.nodes:
        if node.type == "BACKGROUND":
            node.inputs["Strength"].default_value = 0.22
    for thing in scene.objects:
        if thing.type == "LIGHT":
            thing.data.energy = 14.0 if thing.name.startswith("key") else 22.0

    dark = plain_material("lamp", (0.07, 0.07, 0.08), rough=0.3)
    brass = plain_material("socket", (0.75, 0.52, 0.18), rough=0.3)
    base = cylinder("base", 0.05, 0.012, 0.0, dark)
    stem = cylinder("stem", 0.006, STEM, 0.012, dark, vertices=32)
    socket_ = cylinder("socket", 0.017, 0.03, 0.012 + STEM, brass)
    lamp = (base, stem, socket_)

    warm, _, warm_power, _ = ember_material("bulb", cool=(1.0, 0.82, 0.55))
    warm_power.outputs[0].default_value = 7.0
    bulb = sphere(scene, "bulb", BULB_R, warm, segments=64, shadow=False)
    bulb.location = BULB_AT
    shine, heat, power, there = ember_material("orb")
    ball = sphere(scene, "orb", BULB_R, shine, segments=64, shadow=False)
    glow_data = bpy.data.lights.new("glow", "POINT")
    glow_data.shadow_soft_size = BULB_R
    glow = bpy.data.objects.new("glow", glow_data)
    scene.collection.objects.link(glow)

    blaze, clock, blaze_there = fire_material("fireball", dark=(0.3, 0.02, 0.0), bright=(1.0, 0.55, 0.08), grain=3.0, strength=1.5)
    fireball = sphere(scene, "fireball", 1.0, blaze, segments=96, shadow=False)
    cage_look, cage_there = glow_material("cage", (0.3, 0.85, 1.0), 2.6, [(0.0, 0.05), (0.6, 0.12), (0.92, 0.9), (1.0, 0.5)])
    cage = sphere(scene, "cage", 0.043, cage_look, segments=64, shadow=False)
    cage.location = HOLD_AT

    rng = random.Random(3)
    soil = [plain_material(f"soil{i}", colour, rough=0.95)
            for i, colour in enumerate(((0.10, 0.06, 0.03), (0.17, 0.10, 0.05), (0.06, 0.04, 0.02)))]
    compost = bpy.data.objects.new("compost", None)
    scene.collection.objects.link(compost)
    compost.location = COMPOST_AT
    for i in range(90):
        far = rng.uniform(0, 0.03) * rng.uniform(0.4, 1.0)
        turn = rng.uniform(0, 2 * math.pi)
        size = rng.uniform(0.004, 0.0085)
        high = max(size * 0.7, (0.03 - far) * rng.uniform(0.1, 0.95))
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=1, radius=size,
                                              location=(far * math.cos(turn), far * math.sin(turn), high))
        crumb = bpy.context.active_object
        crumb.scale = (rng.uniform(0.7, 1.3), rng.uniform(0.7, 1.3), rng.uniform(0.5, 0.9))
        crumb.rotation_euler = (rng.uniform(0, 3), rng.uniform(0, 3), rng.uniform(0, 3))
        crumb.data.materials.append(rng.choice(soil))
        crumb.parent = compost

    white = plain_material("night_body", (0.9, 0.9, 0.88), rough=0.4)
    milk = plain_material("night_dome", (0.55, 0.55, 0.52), rough=0.25)
    night = bpy.data.objects.new("night", None)
    scene.collection.objects.link(night)
    night.location = NIGHT_AT
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, 0.014))
    body = bpy.context.active_object
    body.scale = (0.036, 0.022, 0.028)
    edge = body.modifiers.new("edge", "BEVEL")
    edge.width = 0.004
    edge.segments = 4
    body.data.materials.append(white)
    body.parent = night
    dome = sphere(scene, "dome", 0.019, milk, segments=48)
    dome.location = (0, 0, 0.034)
    dome.scale = (1.0, 0.62, 1.25)
    dome.parent = night

    ink = plain_material("counter", (0.86, 0.94, 1.0), rough=0.4, glow=3.0)
    pounds = label(scene, "pounds", "0 LB", 0.034, ink, camera)
    degrees = label(scene, "degrees", "0°", 0.021, ink, camera)
    tons = label(scene, "tons", "0 TONS", 0.0046, ink, camera)
    of_tnt = label(scene, "of_tnt", "OF TNT", 0.003, ink, camera)
    watts_ball = label(scene, "watts_ball", "0.03 W", 0.019, ink, camera)
    watts_compost = label(scene, "watts_compost", "0.03 W", 0.013, ink, camera)

    def counters(now, *_):
        t = now.frame_current / FPS
        pounds.data.body = f"{counter(t, 18.95, 19.6, 40)} LB"
        degrees.data.body = f"{counter(t, 20.45, 21.4, 15_000_000):,}°"
        tons.data.body = f"{counter(t, 24.3, 25.5, 1000):,} TONS"

    bpy.app.handlers.frame_change_pre.append(counters)

    spin = None
    for frame in range(first - 1, last + 2):
        t = frame / FPS
        pos, look_at, angle = studio_camera(t)
        stop = lerp(2.8, 300.0, smooth(span(t, T_BLAST - 0.3, T_BLAST)) - smooth(span(t, T_HOLD, T_HOLD + 0.4)))
        spin = aim(camera, pos, look_at, Z, angle, stop, frame, whip(t, CUTS), spin)
        f = (look_at - pos).normalized()
        cam_up = f.cross(Z).normalized().cross(f)

        place, size, hot, bright, solid = orb(t)
        key(ball, "location", place, frame)
        key(ball, "scale", (size,) * 3, frame)
        key_value(heat, hot, frame)
        key_value(power, bright, frame)
        key_value(there, solid, frame)
        ordinary = t < T_HOME
        key(bulb, "scale", (1.0 if ordinary else 0.0,) * 3, frame)
        key(glow, "location", place, frame)
        key(glow_data, "energy", 3.0 if ordinary else 0.13 * bright * solid * min(size, 1.0), frame)
        key(glow_data, "color", (1.0, 0.8, 0.55) if ordinary else ((0.7, 0.85, 1.0) if hot else (1.0, 0.55, 0.2)), frame)

        standing = 0.0 if t >= T_BLAST + 0.2 else 1.0
        give = crushed(t) if t >= T_HEAVY else 0.0
        key(base, "scale", (standing,) * 3, frame)
        key(stem, "scale", (standing, standing, standing * (1 - 0.88 * give)), frame)
        key(socket_, "scale", (standing,) * 3, frame)
        key(socket_, "location", (0, 0, 0.012 + STEM * (1 - 0.88 * give)), frame)

        burst = ease_out(span(t, T_BLAST, T_BLAST + 0.45), 3) if t >= T_BLAST else 0.0
        key(fireball, "scale", ((BULB_R + 0.5 * burst) if burst else 0.0,) * 3, frame)
        key(fireball, "location", BULB_AT - Z * (STEM * 0.88), frame)
        key_value(clock, t * 0.7, frame)
        key_value(blaze_there, 1 - smooth(span(t, T_HOLD - 0.15, T_HOLD + 0.4)), frame)

        held = ease_back(span(t, T_HOLD + 0.35, T_HOLD + 0.75))
        key(cage, "scale", (held,) * 3, frame)
        key(compost, "scale", (ease_back(span(t, T_COMPOST - 0.1, T_COMPOST + 0.25)),) * 3, frame)
        key(night, "scale", (ease_back(span(t, T_NIGHT - 0.1, T_NIGHT + 0.25)),) * 3, frame)

        low = BULB_AT - Z * (STEM * 0.88)
        pop = ease_back(span(t, 18.9, 19.15)) * (1 - smooth(span(t, 20.1, 20.3)))
        key(pounds, "scale", (pop,) * 3, frame)
        key(pounds, "location", low + cam_up * 0.085, frame)
        pop = ease_back(span(t, 20.35, 20.6)) * (1 - smooth(span(t, 22.5, 22.8)))
        key(degrees, "scale", (pop,) * 3, frame)
        key(degrees, "location", low + cam_up * 0.085, frame)
        pop = ease_back(span(t, 24.2, 24.45)) * (1 - smooth(span(t, T_HOLD - 0.2, T_HOLD + 0.1)))
        key(tons, "scale", (pop,) * 3, frame)
        key(tons, "location", pos + f * 0.12 + cam_up * 0.011, frame)
        key(of_tnt, "scale", (pop,) * 3, frame)
        key(of_tnt, "location", pos + f * 0.12 + cam_up * 0.004, frame)
        pop = ease_back(span(t, 28.9, 29.15))
        key(watts_ball, "scale", (pop,) * 3, frame)
        key(watts_ball, "location", HOLD_AT + cam_up * 0.068, frame)
        pop = ease_back(span(t, 30.5, 30.75))
        key(watts_compost, "scale", (pop,) * 3, frame)
        key(watts_compost, "location", COMPOST_AT + Z * 0.03 + cam_up * 0.028, frame)
    return scene


# --------------------------------------------------------------------- the sun

def ring(angle, radius, height):
    """A point round the sun's equator, as seen from the studio side (-Y)."""
    return Vector((radius * math.sin(angle), -radius * math.cos(angle), height))


def sun_camera(t):
    """Where the camera is, what it looks at, its view angle and its up."""
    if t < T_HOME:  # in toward the sun, then waiting for the ball
        near = ease_out(span(t, T_FLY, 2.5), 2.2)
        pos = Vector((0, -900, 160)).lerp(Vector((0, -330, 60)), near) + Vector((40, 0, 0)) * span(t, 2.5, T_HOME)
        look_at = ORIGIN.lerp(scooped(t), smooth(span(t, 2.8, 3.6)))
        return pos, look_at, 45, Z
    if t < T_FLASH:  # low over the surface
        a = lerp(0.0, 0.22, span(t, T_SURFACE, T_FLASH))
        pos = ring(a, 104, 3)
        return pos, wisp_at(t) - pos.normalized() * 1.5, 50, pos.normalized()
    pos = spline([(T_CORE, Vector((0, -520, 120))), (16.9, Vector((40, -430, 90))), (T_HEAVY, Vector((0, -24, 4)))], t)
    return pos, ORIGIN, 45, Z


def scooped(t):
    """The ball taken from the sun's face, on its way to the camera."""
    start = Vector((0, -1, 0.3)).normalized() * R
    end = Vector((40, -330, 60)) + Vector((-0.1, 1, -0.17)).normalized() * 7
    return start.lerp(end, span(t, 2.6, T_HOME - 0.05) ** 1.5)


def wisp_at(t):
    """The ball taken from the surface: it rises ahead of the camera."""
    a = lerp(0.0, 0.22, span(t, T_SURFACE, T_FLASH)) + 0.28
    return ring(a, 100 + 11.0 * smooth(span(t, 7.3, 9.0)), 4)


def build_sun(assets, first, last):
    scene, camera = space_scene()
    clock, solid, halo = add_sun(scene)
    shine, heat, power, there = ember_material("scoop", cool=(1.0, 0.7, 0.2))
    power.outputs[0].default_value = 10.0
    ball = sphere(scene, "scoop", 2.5, shine, segments=64, shadow=False)
    wisp_look, wisp_there = glow_material("wisp", (1.0, 0.8, 0.5), 2.0, [(0.0, 0.1), (0.6, 0.2), (0.92, 0.85), (1.0, 0.4)])
    wisp = sphere(scene, "wisp", 1.5, wisp_look, segments=64, shadow=False)
    ink = plain_material("counter", (0.86, 0.94, 1.0), rough=0.4, glow=3.0)
    red = plain_material("arrow", (0.86, 0.06, 0.1), rough=0.25, glow=0.6)
    size_note = label(scene, "size_note", "BULB SIZE", 1.0, ink, camera)
    thin_note = label(scene, "thin_note", "THINNER THAN AIR", 0.8, ink, camera)
    core_note = label(scene, "core_note", "CORE", 13.0, ink, camera)
    pointer = arrow(scene, red)
    pointer.rotation_mode = "QUATERNION"

    spin = None
    for frame in range(first - 1, last + 2):
        t = frame / FPS
        pos, look_at, angle, up = sun_camera(t)
        spin = aim(camera, pos, look_at, up, angle, 16, frame, whip(t, CUTS), spin)
        f = (look_at - pos).normalized()
        cam_up = f.cross(up).normalized().cross(f)
        key_value(clock, t * 0.1, frame)
        key_value(halo, 0.0 if T_SURFACE <= t < T_FLASH else 1.0, frame)
        key_value(solid, 1 - 0.78 * smooth(span(t, T_CORE + 0.2, T_CORE + 1.1)) if t >= T_CORE else 1.0, frame)

        out = scooped(t)
        grown = ease_back(span(t, 2.6, 2.95)) if t < T_HOME else 0.0
        key(ball, "location", out, frame)
        key(ball, "scale", (grown,) * 3, frame)
        far = (out - pos).length
        pop = ease_back(span(t, 3.3, 3.55)) * (1 - smooth(span(t, 4.4, 4.7))) if t < T_HOME else 0.0
        key(size_note, "scale", (pop * far * 0.035,) * 3, frame)
        key(size_note, "location", out + cam_up * (3.2 + far * 0.04), frame)

        skimming = T_SURFACE <= t < T_FLASH
        key(wisp, "location", wisp_at(t), frame)
        key(wisp, "scale", (smooth(span(t, 7.5, 8.2)) if skimming else 0.0,) * 3, frame)
        pop = ease_back(span(t, 10.8, 11.1)) if skimming else 0.0
        key(thin_note, "scale", (pop,) * 3, frame)
        key(thin_note, "location", wisp_at(t) + cam_up * 3.3, frame)

        digging = t >= T_CORE
        pop = ease_back(span(t, 16.25, 16.5)) if digging else 0.0
        key(core_note, "scale", (pop,) * 3, frame)
        key(core_note, "location", cam_up * 52.0 - f * 24.0, frame)
        tip = cam_up * (25.0 + 2.0 * math.sin(t * 9.0)) - f * 22.0
        key(pointer, "scale", (7.0 * pop,) * 3, frame)
        key(pointer, "location", tip, frame)
        key(pointer, "rotation_quaternion", cam_up.to_track_quat("Z", "Y"), frame)
    return scene


def at(seconds):
    return int(round(seconds * FPS))


run(END, [(0, build_studio), (at(T_FLY), build_sun), (at(T_HOME), build_studio), (at(T_SURFACE), build_sun),
          (at(T_FLASH), build_studio), (at(T_CORE), build_sun), (at(T_HEAVY), build_studio)])
