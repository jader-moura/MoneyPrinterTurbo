"""Cutout animation renderer: a scene JSON in, an MP4 out.

Runs inside Blender (5.x), headless:

    blender -b --factory-startup -P local_services/blender/render_scene.py -- \
        --scene scene.json --out scene.mp4 [--engine EEVEE] [--scale 0.5]

The app starts it through ``app.services.cutout.blender``; nothing here imports
the app, because this file runs in Blender's own Python.

Conventions (see docs/cutout-animation.md for the scene schema)
-----------
* Every character part and overlay is a full-canvas RGBA PNG, the same size for
  every file of one character (what Qwen-Image-Layered outputs), so a pixel in
  one layer lines up with the same pixel in every other: nothing is aligned by
  hand. Pivots are canvas pixels, kept in the character's ``character.json``.
* The stage at depth 0 is 16 x 9 units: x goes right, z goes up, the camera
  looks along +Y. A bigger ``depth`` is further away; a negative one is in front
  of the characters (foreground).
* Motion is authored in seconds and baked at the scene's fps (12: each drawing
  is then held for two frames of the 24 fps delivery, the hand-made "on twos").
* Paths in the scene are relative to the scene file, or absolute (the shared
  library under storage/cutout is addressed by absolute paths).

Adapted from the cutout-animator reference renderer (tested on Blender 5.3.1).
"""

import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import wave

import bpy

STAGE_W, STAGE_H = 16.0, 9.0
CAM_DIST = 20.0
SENSOR_W = 36.0
BASE_LENS = SENSOR_W * CAM_DIST / STAGE_W  # the lens that shows 16 units at depth 0

# Rhubarb shapes, and the shape to show when a character has not got one.
# (Dialogue mode only: a narrated scene has no "lines".)
MOUTH_FALLBACK = {"G": "B", "H": "C", "X": None, "A": None}


# ---------------------------------------------------------------- utils
def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else argv[1:]
    p = argparse.ArgumentParser()
    p.add_argument("--scene", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--engine", default="EEVEE", choices=["CYCLES", "EEVEE"])
    p.add_argument("--samples", type=int, default=32)
    p.add_argument("--scale", type=float, default=1.0, help="resolution scale, 0.5 for previews")
    p.add_argument("--out-fps", type=int, default=24, help="delivery fps; drawings are held to fill it")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--keep-frames", action="store_true")
    p.add_argument("--save-blend", help="also save the built .blend, to open it in Blender")
    return p.parse_args(argv)


def say(kind, **fields):
    """One line the app reads: ``@cutout {"kind": ...}``."""
    print("@cutout " + json.dumps({"kind": kind, **fields}), flush=True)


def sec_to_frame(t, fps):
    return int(round(t * fps)) + 1


def set_interp(kind):
    bpy.context.preferences.edit.keyframe_new_interpolation_type = kind


def resolve(base_dir, path):
    full = path if os.path.isabs(path) else os.path.join(base_dir, path)
    if not os.path.isfile(full):
        raise FileNotFoundError(f"the scene names a file that is not there: {full}")
    return full


def ffprobe_of(ffmpeg):
    folder, name = os.path.split(ffmpeg)
    probe = os.path.join(folder, name.replace("ffmpeg", "ffprobe")) if folder else "ffprobe"
    return probe if (not folder or os.path.isfile(probe)) else "ffprobe"


def blurred_copy(path, sigma, tmpdir, ffmpeg):
    """A blurred copy of a background, made by ffmpeg (Blender has no PIL)."""
    if not sigma:
        return path
    out = os.path.join(tmpdir, f"blur_{sigma}_{len(os.listdir(tmpdir))}_{os.path.basename(path)}")
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", path,
                    "-vf", f"gblur=sigma={sigma}", out], check=True)
    return out


# ---------------------------------------------------------------- scene setup
def reset_scene(cfg, args):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.fps = cfg.get("fps", 12)
    w, h = cfg.get("resolution", [1920, 1080])
    sc.render.resolution_x, sc.render.resolution_y = w, h
    sc.render.resolution_percentage = max(10, int(round(100 * args.scale)))
    sc.view_settings.view_transform = "Standard"  # the drawings' colours, untouched
    sc.view_settings.look = "None"

    if args.engine == "CYCLES":
        sc.render.engine = "CYCLES"
        sc.cycles.device = "GPU" if cfg.get("gpu", True) else "CPU"
        sc.cycles.samples = args.samples
        sc.cycles.use_denoising = False
        sc.cycles.max_bounces = 0
        sc.cycles.transparent_max_bounces = 64
        sc.cycles.use_adaptive_sampling = False
    else:
        try:
            sc.render.engine = "BLENDER_EEVEE"
        except TypeError:  # Blender 4.2-4.4 name
            sc.render.engine = "BLENDER_EEVEE_NEXT"
        try:
            sc.eevee.taa_render_samples = args.samples
        except AttributeError:
            pass

    world = bpy.data.worlds.new("World")
    world.use_nodes = True
    world.node_tree.nodes["Background"].inputs[0].default_value = (0, 0, 0, 1)
    sc.world = world
    return sc


def image_material(name, img_path):
    img = bpy.data.images.load(img_path, check_existing=True)
    img.alpha_mode = "STRAIGHT"
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    try:
        mat.surface_render_method = "DITHERED"  # EEVEE: layers sort by depth
    except AttributeError:
        pass
    nt = mat.node_tree
    nt.nodes.clear()
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.interpolation = "Linear"
    tex.extension = "CLIP"
    emit = nt.nodes.new("ShaderNodeEmission")
    transp = nt.nodes.new("ShaderNodeBsdfTransparent")
    mix = nt.nodes.new("ShaderNodeMixShader")
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    nt.links.new(tex.outputs["Color"], emit.inputs["Color"])
    nt.links.new(tex.outputs["Alpha"], mix.inputs["Fac"])
    nt.links.new(transp.outputs[0], mix.inputs[1])
    nt.links.new(emit.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    return mat, img


def image_plane(name, img_path, units_per_px, pivot_px, canvas=None):
    """A plane in the XZ plane, facing the camera, its origin at ``pivot_px``."""
    mat, img = image_material(name, img_path)
    W, H = canvas or img.size
    px, py = pivot_px
    s = units_per_px
    x0, x1 = (0 - px) * s, (W - px) * s
    z0, z1 = (py - H) * s, (py - 0) * s
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(x0, 0, z0), (x1, 0, z0), (x1, 0, z1), (x0, 0, z1)], [], [(0, 1, 2, 3)])
    uv = mesh.uv_layers.new()
    for i, co in enumerate([(0, 0), (1, 0), (1, 1), (0, 1)]):
        uv.data[i].uv = co
    mesh.materials.append(mat)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def empty(name, parent=None):
    e = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(e)
    e.parent = parent
    return e


# ---------------------------------------------------------------- camera / backgrounds
def build_camera(cfg, fps):
    cam_data = bpy.data.cameras.new("Camera")
    cam_data.sensor_fit = "HORIZONTAL"
    cam_data.sensor_width = SENSOR_W
    cam_data.lens = BASE_LENS
    cam_data.clip_end = 500
    cam = bpy.data.objects.new("Camera", cam_data)
    bpy.context.scene.collection.objects.link(cam)
    cam.rotation_euler = (math.radians(90), 0, 0)  # look along +Y
    cam.location = (0, -CAM_DIST, 0)
    bpy.context.scene.camera = cam

    keys = cfg.get("camera") or [{"t": 0, "x": 0, "y": 0, "zoom": 1}]
    set_interp(cfg.get("camera_interpolation", "BEZIER"))
    for k in keys:
        f = sec_to_frame(k["t"], fps)
        cam.location = (k.get("x", 0), -CAM_DIST, k.get("y", 0))
        cam_data.lens = BASE_LENS * k.get("zoom", 1)
        cam.keyframe_insert("location", frame=f)
        cam_data.keyframe_insert("lens", frame=f)
    return cam


def build_backgrounds(cfg, base_dir, tmpdir, ffmpeg):
    for i, bg in enumerate(cfg.get("background", [])):
        path = blurred_copy(resolve(base_dir, bg["image"]), bg.get("blur", 0), tmpdir, ffmpeg)
        depth = bg.get("depth", 5)
        img = bpy.data.images.load(path, check_existing=True)
        w, h = img.size
        # Fill the frame at that depth, with room for camera pans and zoom-outs.
        scale = (CAM_DIST + depth) / CAM_DIST * bg.get("overscan", 1.25)
        units_per_px = max(STAGE_W * scale / w, STAGE_H * scale / h)
        obj = image_plane(f"bg_{i}", path, units_per_px, (w / 2, h / 2))
        obj.location = (bg.get("x", 0), depth, bg.get("y", 0))


# ---------------------------------------------------------------- the face kit
def _linear(channel):
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def flat_material(name, rgb):
    """One flat colour, as the drawings show it (sRGB in, Standard view out)."""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    try:
        mat.surface_render_method = "DITHERED"
    except AttributeError:
        pass
    nt = mat.node_tree
    nt.nodes.clear()
    emit = nt.nodes.new("ShaderNodeEmission")
    emit.inputs["Color"].default_value = (*[_linear(v) for v in rgb], 1.0)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    nt.links.new(emit.outputs[0], out.inputs["Surface"])
    return mat


def shaped_strip(name, shapes, rgb, parent, location):
    """A strip of quads between a top and a bottom line, with one shape key
    per entry of ``shapes`` ({"Basis": (top, bottom), name: (top, bottom)}),
    every line the same number of (x, z) points. Blending the keys moves the
    lines: a mouth that opens, a lid that comes down."""
    top, bottom = shapes["Basis"]
    n = len(top)
    verts = [(x, 0.0, z) for x, z in top] + [(x, 0.0, z) for x, z in bottom]
    faces = [(i, i + 1, n + i + 1, n + i) for i in range(n - 1)]
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.materials.append(flat_material(name, rgb))
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    obj.parent = parent
    obj.location = location
    obj.shape_key_add(name="Basis", from_mix=False)
    for key, (t, b) in shapes.items():
        if key == "Basis":
            continue
        block = obj.shape_key_add(name=key, from_mix=False)
        for i, (x, z) in enumerate(list(t) + list(b)):
            block.data[i].co = (x, 0.0, z)
    return obj


def disk(name, radius, rgb, parent, location, segments=28):
    verts = [(0.0, 0.0, 0.0)] + [(radius * math.cos(2 * math.pi * k / segments), 0.0,
                                  radius * math.sin(2 * math.pi * k / segments))
                                 for k in range(segments)]
    faces = [(0, 1 + k, 1 + (k + 1) % segments) for k in range(segments)]
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.materials.append(flat_material(name, rgb))
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    obj.parent = parent
    obj.location = location
    return obj


#: Each expression as the kit's channels: the mouth's shape keys, how far the
#: lids are down (1 = shut), the brows raised (in eye radii) and tilted
#: (degrees, positive = the inner ends up, as in sadness).
EXPRESSIONS = {
    "neutral": {"mouth": {}, "lid": 0.0, "raise": 0.0, "tilt": 0.0},
    "happy": {"mouth": {"grin": 0.85}, "lid": 0.18, "raise": 0.12, "tilt": 0.0},
    "sad": {"mouth": {"frown": 1.0}, "lid": 0.32, "raise": 0.05, "tilt": 14.0},
    "surprised": {"mouth": {"o": 1.0}, "lid": 0.0, "raise": 0.5, "tilt": 0.0},
    "scared": {"mouth": {"open": 0.55, "frown": 0.4}, "lid": 0.0, "raise": 0.42, "tilt": 9.0},
    "angry": {"mouth": {"frown": 0.7}, "lid": 0.25, "raise": -0.18, "tilt": -15.0},
    "sleepy": {"mouth": {}, "lid": 0.58, "raise": -0.05, "tilt": 0.0},
    "asleep": {"mouth": {"o": 0.15}, "lid": 1.0, "raise": -0.08, "tilt": 0.0},
    "worried": {"mouth": {"frown": 0.4}, "lid": 0.1, "raise": 0.22, "tilt": 10.0},
}
MOUTH_KEYS = ("smile", "grin", "frown", "open", "o")


class FaceKit:
    """The face Blender draws on a head (``face.kit`` of character.json, made by
    app/services/cutout/face.py): pupils, lids, a mouth, and the brow parts."""

    def __init__(self, puppet, kit, host, pivot):
        self.p, self.kit, self.host = puppet, kit, host
        upp = puppet.upp
        hx, hy = pivot

        def at(point, dz):
            return ((point[0] - hx) * upp, dz, (hy - point[1]) * upp)

        line = (22, 18, 18)
        skin = tuple(kit.get("skin", (220, 160, 120)))
        cid = puppet.inst["id"]
        self.pupils, self.lids, self.reach = [], [], []
        for n, eye in enumerate(kit["eyes"]):
            r = eye["r"] * upp
            pr = min(eye.get("pupil_r", eye["r"] * 0.6), eye["r"] * 0.75) * upp
            pupil = disk(f"{cid}_pupil{n}", pr, line, host, at(eye["c"], -0.002))
            disk(f"{cid}_shine{n}", pr * 0.3, (255, 255, 255), pupil, (-pr * 0.35, -0.0004, pr * 0.38), 16)
            self.pupils.append((pupil, tuple(pupil.location)))
            self.reach.append(max(0.0, r - pr - 0.08 * r))
            # The lid: the eye's top arc, and a lower edge that comes down
            # from it to the bottom arc ("closed"); its dark edge is the same
            # shape a line's width lower, behind it.
            # It covers the white and its outline; a dark arc keeps the
            # outline's top over it, and the skin stops a line's width short
            # of the lid's lower edge, so a shut eye is a curved line.
            k = 17
            angles = [math.pi * i / (k - 1) for i in range(k)]
            ring = max(eye.get("ring", 0.18 * eye["r"]), 2.0) * upp
            rr = r + ring + 1.5 * upp
            topline = [(rr * math.cos(a), rr * math.sin(a)) for a in angles]
            shut = [(x, -z) for x, z in topline]
            lifted = [(x, min(zt, -zt + ring * 1.2)) for (x, zt) in topline]
            for kind, colour, lower, dz in (("edge", line, shut, -0.0030),
                                            ("skin", skin, lifted, -0.0036)):
                lid = shaped_strip(f"{cid}_lid{n}_{kind}",
                                   {"Basis": (topline, topline), "closed": (topline, lower)},
                                   colour, host, at(eye["c"], dz))
                self.lids.append(lid.data.shape_keys.key_blocks["closed"])
            # (Thinner as the lid comes down, gone when shut: a shut eye is
            # only the curve at the bottom.)
            inner = [((rr - ring) * math.cos(a), (rr - ring) * math.sin(a)) for a in angles]
            rim = shaped_strip(f"{cid}_lid{n}_rim",
                               {"Basis": (topline, inner), "closed": (topline, topline)},
                               line, host, at(eye["c"], -0.0042))
            self.lids.append(rim.data.shape_keys.key_blocks["closed"])
        self.mouth = None
        if kit.get("mouth"):
            self.mouth = self.build_mouth(kit["mouth"], at, line, cid)
        self.brows = []
        for brow in kit.get("brows") or []:
            if brow and brow.get("part") in puppet.parts:
                obj = puppet.parts[brow["part"]]
                self.brows.append((obj, tuple(obj.location), 1 if brow["part"] == "brow_r" else -1))
        self.eye_r = max(e["r"] for e in kit["eyes"]) * upp

    def build_mouth(self, mouth, at, line, cid):
        upp = self.p.upp
        w = mouth["w"] * upp
        lw = max(mouth.get("line", 4.0), 3.0) * upp
        n = 15
        xs = [(-0.5 + i / (n - 1)) for i in range(n)]  # -0.5 .. 0.5 of the width

        def shape(width, upper, lower):
            """Centre lines: upper(u) and lower(u) in units, u from -0.5 to 0.5."""
            return [(u * width, upper(u)) for u in xs], [(u * width, lower(u)) for u in xs]

        def bowl(depth):
            return lambda u: depth * ((2 * u) ** 2 - 0.4)

        def lens(height):
            return lambda u: height * math.sqrt(max(0.0, 1 - (2 * u) ** 2))

        flat = lambda u: 0.0  # noqa: E731
        centre = {
            "Basis": shape(w, flat, flat),
            "smile": shape(w * 1.08, bowl(0.12 * w), bowl(0.12 * w)),
            "grin": shape(w * 1.15, bowl(0.10 * w),
                          lambda u: bowl(0.10 * w)(u) - 0.30 * w * (1 - (2 * u) ** 2)),
            "frown": shape(w * 0.95, bowl(-0.11 * w), bowl(-0.11 * w)),
            "open": shape(w * 0.8, lens(0.16 * w), lambda u: -lens(0.22 * w)(u)),
            "o": shape(w * 0.5, lens(0.24 * w), lambda u: -lens(0.30 * w)(u)),
        }
        outline, inside = {}, {}
        for key, (upper, lower) in centre.items():
            ends = lambda pts, grow: [(x * (1 + grow), z) for x, z in pts]  # noqa: E731
            grow = lw / max(w, 1e-6)
            outline[key] = (ends([(x, z + lw / 2) for x, z in upper], grow),
                            ends([(x, z - lw / 2) for x, z in lower], grow))
            # The inside: each line pulled in by half the line's width; where
            # they cross, the mouth is closed there and the inside has no height.
            top, bottom = [], []
            for (x, zu), (_, zl) in zip(upper, lower):
                a, b = zu - lw / 2, zl + lw / 2
                if a < b:
                    a = b = (zu + zl) / 2
                top.append((x, a))
                bottom.append((x, b))
            inside[key] = (top, bottom)
        pos = at(mouth["c"], -0.0020)
        dark = shaped_strip(f"{cid}_mouth_line", outline, line, self.host, pos)
        pos_in = (pos[0], -0.0026, pos[2])
        inner = shaped_strip(f"{cid}_mouth_in", inside, (120, 38, 40), self.host, pos_in)
        return [dark.data.shape_keys.key_blocks, inner.data.shape_keys.key_blocks]

    # ---- channels
    def set_mouth(self, weights, frame):
        if not self.mouth:
            return
        for blocks in self.mouth:
            for key in MOUTH_KEYS:
                blocks[key].value = float(weights.get(key, 0.0))
                blocks[key].keyframe_insert("value", frame=frame)

    def set_open(self, value, frame):
        if not self.mouth:
            return
        for blocks in self.mouth:
            blocks["open"].value = value
            blocks["open"].keyframe_insert("value", frame=frame)

    def set_lid(self, value, frame):
        for block in self.lids:
            block.value = max(0.0, min(1.0, value))
            block.keyframe_insert("value", frame=frame)

    def set_brows(self, raise_r, tilt, frame):
        for obj, base, side in self.brows:
            obj.location = (base[0], base[1], base[2] + raise_r * self.eye_r)
            obj.keyframe_insert("location", index=2, frame=frame)
            obj.rotation_euler[1] = math.radians(-tilt * side)
            obj.keyframe_insert("rotation_euler", index=1, frame=frame)

    def set_look(self, x, frame):
        for (pupil, base), reach in zip(self.pupils, self.reach):
            pupil.location = (base[0] + x * reach, base[1], base[2])
            pupil.keyframe_insert("location", index=0, frame=frame)

    def pose(self, name, frame, mouth=True):
        e = EXPRESSIONS.get(name, EXPRESSIONS["neutral"])
        if mouth:
            self.set_mouth(e["mouth"], frame)
        self.set_lid(e["lid"], frame)
        self.set_brows(e["raise"], e["tilt"], frame)

    def animate(self, inst, duration, fps, rng, talking):
        set_interp("BEZIER")
        changes = sorted(inst.get("expressions") or [], key=lambda c: c["t"])
        mood = changes[0]["face"] if changes and changes[0]["t"] <= 0.05 else inst.get("mood", "neutral")
        self.pose(mood, 1)
        timeline = [(0.0, mood)]
        current = mood
        for change in changes:
            if change["t"] <= 0.05 or change["face"] == current:
                continue
            t = float(change["t"])
            self.pose(current, sec_to_frame(t, fps))
            self.pose(change["face"], sec_to_frame(t + 0.3, fps))
            timeline.append((t, change["face"]))
            current = change["face"]

        def face_at(t):
            found = mood
            for start, name in timeline:
                if start <= t:
                    found = name
            return found

        # Blinks: the lid down and up again, from wherever it is.
        if inst.get("blink", True):
            t = rng.uniform(0.6, 2.0)
            while t < duration - 0.3:
                name = face_at(t)
                near = any(abs(t - s) < 0.6 for s, _ in timeline[1:])
                rest = EXPRESSIONS.get(name, EXPRESSIONS["neutral"])["lid"]
                if rest < 0.9 and not near:
                    self.set_lid(rest, sec_to_frame(t, fps))
                    self.set_lid(1.0, sec_to_frame(t + 0.07, fps))
                    self.set_lid(rest, sec_to_frame(t + 0.2, fps))
                t += rng.uniform(2.2, 4.5)

        # Talking: the mouth opens and closes with the words.
        for s, e in talking:
            self.set_open(0.0, sec_to_frame(s, fps))
            t = s + 0.05
            while t < e - 0.08:
                self.set_open(rng.uniform(0.35, 1.0), sec_to_frame(t, fps))
                self.set_open(rng.uniform(0.0, 0.2), sec_to_frame(t + rng.uniform(0.08, 0.13), fps))
                t += rng.uniform(0.16, 0.26)
            base = EXPRESSIONS.get(face_at(e), EXPRESSIONS["neutral"])["mouth"].get("open", 0.0)
            self.set_open(base, sec_to_frame(e + 0.05, fps))

        # The eyes look: towards whoever else is there, now and then back
        # to the viewer. Asleep, they stay put under the lids.
        gaze = float(inst.get("gaze", 0.0))
        self.set_look(0.0, 1)
        t = rng.uniform(0.3, 1.2)
        towards = True
        while t < duration:
            x = gaze * rng.uniform(0.6, 1.0) if towards and gaze else rng.uniform(-0.35, 0.35)
            self.set_look(x, sec_to_frame(t, fps))
            self.set_look(x, sec_to_frame(t + rng.uniform(0.9, 2.2), fps))
            t += rng.uniform(1.4, 3.0)
            towards = not towards


# ---------------------------------------------------------------- effects
def beam_material(name, rgb, softness=1.6):
    """Light, not paint: a warm colour whose cover fades to nothing at the
    beam's sides and towards its foot. The returned node's value is the
    beam's strength (0 = not there), for keyframes."""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    try:
        # Blended, not dithered: a faint dithered light is a cloud of specks.
        mat.surface_render_method = "BLENDED"
    except (AttributeError, TypeError):
        pass
    nt = mat.node_tree
    nt.nodes.clear()
    coords = nt.nodes.new("ShaderNodeTexCoord")
    split = nt.nodes.new("ShaderNodeSeparateXYZ")
    nt.links.new(coords.outputs["UV"], split.inputs[0])

    def math(op, a, b=None, value=None):
        node = nt.nodes.new("ShaderNodeMath")
        node.operation = op
        for slot, given in ((0, a), (1, b)):
            if given is None:
                continue
            if isinstance(given, (int, float)):
                node.inputs[slot].default_value = given
            else:
                nt.links.new(given, node.inputs[slot])
        return node.outputs[0]

    # Across: 1 in the middle, 0 at the edges, softened.
    across = math("POWER", math("SUBTRACT", 1.0, math("ABSOLUTE", math("SUBTRACT",
                  math("MULTIPLY", split.outputs["X"], 2.0), 1.0))), softness)
    # Down: strongest at the top (v = 1), a quarter left at the foot.
    down = math("ADD", 0.25, math("MULTIPLY", split.outputs["Y"], 0.75))
    strength = nt.nodes.new("ShaderNodeValue")
    strength.outputs[0].default_value = 0.0
    cover = math("MINIMUM", math("MULTIPLY", math("MULTIPLY", across, down), strength.outputs[0]), 1.0)
    emit = nt.nodes.new("ShaderNodeEmission")
    emit.inputs["Color"].default_value = (*[_linear(v) for v in rgb], 1.0)
    emit.inputs["Strength"].default_value = 1.4
    transp = nt.nodes.new("ShaderNodeBsdfTransparent")
    mix = nt.nodes.new("ShaderNodeMixShader")
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    nt.links.new(cover, mix.inputs["Fac"])
    nt.links.new(transp.outputs[0], mix.inputs[1])
    nt.links.new(emit.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    return mat, strength


def beam(name, x, top, bottom, top_w, bottom_w, depth, rgb):
    """A trapezoid of light hanging from (x, top), its origin at the top so it
    can sway from there."""
    mesh = bpy.data.meshes.new(name)
    h = top - bottom
    mesh.from_pydata([(-bottom_w / 2, 0, -h), (bottom_w / 2, 0, -h), (top_w / 2, 0, 0), (-top_w / 2, 0, 0)],
                     [], [(0, 1, 2, 3)])
    uv = mesh.uv_layers.new()
    for i, co in enumerate([(0, 0), (1, 0), (1, 1), (0, 1)]):
        uv.data[i].uv = co
    mat, strength = beam_material(name, rgb)
    mesh.materials.append(mat)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    obj.location = (x, depth, top)
    return obj, strength


def heaven_light(effect, fps, rng, n):
    """Light from above on someone: God speaks. A broad soft beam from the top
    of the frame down onto them, thinner rays swaying inside it; it fades in
    and out."""
    x = float(effect.get("x", 0.0))
    t0, t1 = float(effect["t0"]), float(effect["t1"])
    fade = min(0.7, max(0.2, (t1 - t0) / 4))
    warm = (255, 236, 170)
    top, foot = STAGE_H / 2 + 1.5, -STAGE_H / 2 - 0.3
    # Behind the person (between them and the background), so the light
    # falls on the place round them; a faint veil in front lights them too.
    beams = [beam(f"light{n}_main", x, top, foot, 2.2, 8.0, 1.0, warm) + (0.8, 0.0),
             beam(f"light{n}_veil", x, top, foot, 2.0, 5.5, -1.2, warm) + (0.18, 0.0)]
    for k in range(4):
        spread = (k - 1.5) * 0.55
        beams.append(beam(f"light{n}_ray{k}", x + spread * 0.6, top, foot, 0.35, 1.6,
                          0.9 - 0.01 * k, (255, 248, 210)) + (0.4, spread * 4.0))
    # A pool of light on the floor at their feet: a flat beam, wide and low.
    pool = beam(f"light{n}_pool", x, -STAGE_H / 2 + 0.9, -STAGE_H / 2 - 0.4, 5.0, 6.5, 0.5, warm)
    beams.append(pool + (0.5, 0.0))
    set_interp("BEZIER")
    for obj, strength, peak, tilt in beams:
        socket = strength.outputs[0]
        for t, value in ((t0, 0.0), (t0 + fade, peak), (t1 - fade, peak), (t1, 0.0)):
            socket.default_value = value
            socket.keyframe_insert("default_value", frame=sec_to_frame(t, fps))
        if obj is pool[0]:
            continue
        # A slow sway from the top, each ray on its own beat.
        t, side = t0, rng.choice([-1, 1])
        while t <= t1:
            obj.rotation_euler[1] = math.radians(tilt + side * rng.uniform(1.5, 3.5))
            obj.keyframe_insert("rotation_euler", index=1, frame=sec_to_frame(t, fps))
            t += rng.uniform(1.2, 2.0)
            side = -side


def build_effects(cfg, fps):
    rng = random.Random(cfg.get("seed", 7) + 99)
    for n, effect in enumerate(cfg.get("effects", [])):
        if effect.get("kind") == "heaven_light":
            heaven_light(effect, fps, rng, n)
        else:
            say("warning", text=f"there is no effect {effect.get('kind')!r}")


# ---------------------------------------------------------------- characters
def rig_pivot(rig, part_id, default):
    for q in rig["parts"]:
        if q["id"] == part_id:
            return q.get("pivot", default)
    raise KeyError(part_id)


class Puppet:
    def __init__(self, inst, base_dir, fps, seed):
        self.inst, self.fps = inst, fps
        self.rng = random.Random(seed)
        self.dir = inst["path"] if os.path.isabs(inst["path"]) else os.path.join(base_dir, inst["path"])
        with open(resolve(self.dir, "character.json"), encoding="utf-8") as f:
            self.rig = json.load(f)
        W, H = self.rig["canvas"]
        self.canvas = (W, H)
        self.upp = inst.get("height", 7.0) / H  # units per pixel
        self.parts = {}
        self.mouths = {}
        self.eyes_closed = None
        self.kit = None
        self.build()

    def p(self, name):
        return resolve(self.dir, name)

    def build(self):
        cid, rig, upp = self.inst["id"], self.rig, self.upp
        W, H = self.canvas
        self.root = empty(f"{cid}_root")
        self.root.location = (self.inst.get("x", 0), self.inst.get("depth", 0), self.inst.get("ground", -4.5))
        if self.inst.get("flip"):
            self.root.scale.x = -1
        foot = (W / 2, H)  # the root sits at the bottom centre of the canvas

        parts = sorted(rig["parts"], key=lambda q: q.get("z", 0))
        for part in parts:
            piv = part.get("pivot", foot)
            obj = image_plane(f"{cid}_{part['id']}", self.p(part["image"]), upp, piv, self.canvas)
            parent_id = part.get("parent")
            ref = rig_pivot(rig, parent_id, foot) if parent_id else foot
            obj.parent = self.parts[parent_id] if parent_id else self.root
            parent_z = next((q.get("z", 0) for q in parts if q["id"] == parent_id), 0) if parent_id else 0
            dz = -0.01 * (part.get("z", 0) - parent_z)  # z is absolute; the offset is relative to the parent
            obj.location = ((piv[0] - ref[0]) * upp, dz, (ref[1] - piv[1]) * upp)
            self.parts[part["id"]] = obj

        # Overlays (eyes, mouths) ride on their part, just in front of it.
        face = rig.get("face", {})
        host_id = face.get("parent", "head")
        if host_id not in self.parts:
            return
        host = self.parts[host_id]
        hp = rig_pivot(rig, host_id, foot)

        def overlay(name, img, dz):
            o = image_plane(f"{cid}_{name}", self.p(img), upp, hp, self.canvas)
            o.parent = host
            o.location = (0, -dz, 0)
            # Hidden until a blink or a mouth cue shows it: a character that
            # does not blink keeps its eyes open.
            o.hide_render = o.hide_viewport = True
            return o

        if face.get("kit") and self.inst.get("face_kit", True):
            # Blender's own face: the picture's blink overlay is not needed.
            self.kit = FaceKit(self, face["kit"], host, hp)
            return
        for shape, img in face.get("mouths", {}).items():
            self.mouths[shape] = overlay(f"mouth_{shape}", img, 0.004)
        if face.get("eyes_closed"):
            self.eyes_closed = overlay("eyes_closed", face["eyes_closed"], 0.003)

    # ---- animation helpers
    def show_only_mouth(self, shape, frame):
        for s, obj in self.mouths.items():
            vis = (s == shape)
            obj.hide_render = not vis
            obj.hide_viewport = not vis
            obj.keyframe_insert("hide_render", frame=frame)
            obj.keyframe_insert("hide_viewport", frame=frame)

    def resolve_mouth(self, shape):
        seen = set()
        while shape is not None and shape not in self.mouths and shape not in seen:
            seen.add(shape)
            shape = MOUTH_FALLBACK.get(shape, "C")
        return shape if shape in self.mouths else None  # None = the face as drawn

    def rotate_key(self, part_id, deg, frame):
        obj = self.parts.get(part_id)
        if obj is None:
            say("warning", text=f"{self.inst['id']} has no part '{part_id}'")
            return
        obj.rotation_euler[1] = math.radians(-deg)  # positive = counter-clockwise on screen
        obj.keyframe_insert("rotation_euler", index=1, frame=frame)

    def animate(self, duration, style, base_dir):
        fps = self.fps
        self.show_span(duration)
        interp = "CONSTANT" if style == "stepped" else "BEZIER"

        # Mouths (dialogue mode): at rest everywhere, then the cues of each line.
        set_interp("CONSTANT")
        if self.mouths:
            self.show_only_mouth(None, 1)
        talking = []
        for line in self.inst.get("lines", []):
            with open(resolve(base_dir, line["cues"]), encoding="utf-8") as f:
                cues = json.load(f)["mouthCues"]
            start = line.get("start", 0)
            for c in cues:
                self.show_only_mouth(self.resolve_mouth(c["value"]), sec_to_frame(start + c["start"], fps))
            end = start + cues[-1]["end"]
            self.show_only_mouth(None, sec_to_frame(end, fps))
            talking.append((start, end))
        # Lines this person says in the narration (no mouth shapes): the head
        # moves with the words all the same.
        for span in self.inst.get("talk", []):
            talking.append((float(span[0]), float(span[1])))
        gestures = self.inst.get("gestures", [])
        walking = self.walks()
        if self.kit:
            self.kit.animate(self.inst, duration, fps, self.rng, talking)

        def taken(part, pad=0.3):
            spans = [(g["t"] - pad, g["t"] + g.get("in", 0.25) + g.get("hold", 1.0)
                      + g.get("out", 0.3) + 0.25 + pad) for g in gestures if g["part"] == part]
            return spans + [(a - pad, b + pad) for a, b in walking]

        def free(a, b, spans):
            return not any(s < b and a < e for s, e in spans)

        # Blinks: shut for ~2 frames every 2.5-5 s.
        if self.eyes_closed and self.inst.get("blink", True):
            o = self.eyes_closed

            def eyes(shut, fr):
                o.hide_render = o.hide_viewport = not shut
                o.keyframe_insert("hide_render", frame=fr)
                o.keyframe_insert("hide_viewport", frame=fr)

            eyes(False, 1)
            t = self.rng.uniform(0.8, 2.5)
            while t < duration - 0.3:
                fr = sec_to_frame(t, fps)
                eyes(True, fr)
                eyes(False, fr + max(2, round(0.15 * fps)))
                t += self.rng.uniform(2.5, 5.0)

        # Breathing: the body scales a little, from the feet.
        set_interp("BEZIER")
        body = self.parts.get(self.rig.get("breathe_part", "body"))
        if body is not None and self.inst.get("breathe", True):
            period, amp = 3.0, 0.012
            t, up = 0.0, False
            while t <= duration + period:
                body.scale = (1, 1, 1 + (amp if up else 0))
                body.keyframe_insert("scale", index=2, frame=sec_to_frame(t, fps))
                t += period / 2
                up = not up

        # The head moves while talking, pose to pose.
        set_interp(interp)
        head = self.rig.get("talk_part", "head")
        if head in self.parts:
            self.rotate_key(head, 0, 1)
            for (s, e) in talking:
                t = s
                while t < e:
                    self.rotate_key(head, self.rng.uniform(-7, 7), sec_to_frame(t, fps))
                    t += self.rng.uniform(0.4, 0.75)
                self.rotate_key(head, 0, sec_to_frame(e + 0.2, fps))

            # Idle: the head tilts one way or the other, holds, comes back,
            # every second or two, so nobody looks frozen. Never while talking.
            if self.inst.get("idle", True):
                busy = [(s - 0.5, e + 0.7) for s, e in talking] + taken(head)
                t = self.rng.uniform(0.3, 1.2)
                while t < duration - 0.8:
                    hold = self.rng.uniform(0.7, 1.5)
                    if free(t, t + hold + 0.4, busy):
                        self.rotate_key(head, 0, sec_to_frame(t, fps))
                        self.rotate_key(head, self.rng.choice([-1, 1]) * self.rng.uniform(4, 9),
                                        sec_to_frame(t + 0.35, fps))
                        self.rotate_key(head, 0, sec_to_frame(t + 0.35 + hold, fps))
                    t += hold + self.rng.uniform(0.8, 2.0)

        # Gestures: turn a part a little past the pose, settle, hold, come back.
        for g in gestures:
            part, t0 = g["part"], g["t"]
            t_in, hold, t_out = g.get("in", 0.25), g.get("hold", 1.0), g.get("out", 0.3)
            rest = g.get("from", 0)
            self.rotate_key(part, rest, sec_to_frame(t0, fps))
            self.rotate_key(part, g["rotate"] * 1.12, sec_to_frame(t0 + t_in, fps))
            self.rotate_key(part, g["rotate"], sec_to_frame(t0 + t_in + 0.17, fps))
            self.rotate_key(part, g["rotate"], sec_to_frame(t0 + t_in + 0.17 + hold, fps))
            self.rotate_key(part, rest, sec_to_frame(t0 + t_in + 0.17 + hold + t_out, fps))

        if self.inst.get("idle", True):
            # Idle arms: each sways out and back on its own beat, so the hands
            # are never pinned to the robe. Not during its gesture or a walk.
            set_interp("BEZIER")
            for arm, outward in (("arm_l", 1), ("arm_r", -1)):
                if arm not in self.parts:
                    continue
                busy = taken(arm)
                t = self.rng.uniform(0.0, 1.2)
                while t < duration:
                    span = self.rng.uniform(1.8, 3.0)
                    if free(t, t + span, busy):
                        self.rotate_key(arm, 0, sec_to_frame(t, fps))
                        self.rotate_key(arm, outward * self.rng.uniform(4, 9),
                                        sec_to_frame(t + span / 2, fps))
                        self.rotate_key(arm, 0, sec_to_frame(t + span, fps))
                    t += span + self.rng.uniform(0.0, 0.6)
            # A slow lean from the feet, one way then the other.
            body_id = self.rig.get("breathe_part", "body")
            if body_id in self.parts:
                busy = taken(body_id)
                t = self.rng.uniform(0.0, 1.0)
                lean = self.rng.choice([-1, 1])
                while t < duration:
                    span = self.rng.uniform(3.0, 4.5)
                    if free(t, t + span, busy):
                        self.rotate_key(body_id, 0, sec_to_frame(t, fps))
                        self.rotate_key(body_id, lean * self.rng.uniform(1.2, 2.2),
                                        sec_to_frame(t + span / 2, fps))
                        self.rotate_key(body_id, 0, sec_to_frame(t + span, fps))
                        lean = -lean
                    t += span

        # Moves of the whole character, and the walk while it moves: a bounce
        # on each step, the body rocking, the arms swinging against it.
        set_interp("BEZIER")
        for mv in self.inst.get("moves", []):
            fr = sec_to_frame(mv["t"], fps)
            self.root.location.x = mv.get("x", self.root.location.x)
            self.root.keyframe_insert("location", index=0, frame=fr)
        ground = self.root.location.z
        step = 0.28
        for a, b in walking:
            self.root.location.z = ground
            self.root.keyframe_insert("location", index=2, frame=sec_to_frame(a, fps))
            t, n = a, 0
            while t + step <= b + 1e-6:
                self.root.location.z = ground + 0.16
                self.root.keyframe_insert("location", index=2, frame=sec_to_frame(t + step / 2, fps))
                self.root.location.z = ground
                self.root.keyframe_insert("location", index=2, frame=sec_to_frame(t + step, fps))
                side = 1 if n % 2 == 0 else -1
                self.rotate_key(self.rig.get("breathe_part", "body"), side * 3,
                                sec_to_frame(t + step / 2, fps))
                for arm, outward in (("arm_l", 1), ("arm_r", -1)):
                    if arm in self.parts:
                        self.rotate_key(arm, side * outward * 14, sec_to_frame(t + step / 2, fps))
                t += step
                n += 1
            for part in (self.rig.get("breathe_part", "body"), "arm_l", "arm_r"):
                if part in self.parts:
                    self.rotate_key(part, 0, sec_to_frame(b + 0.15, fps))

    def show_span(self, duration):
        """``show``: [start, end] in seconds, the puppet is seen only then (the
        same person lying, then up and standing, are two puppets)."""
        span = self.inst.get("show")
        if not span:
            return
        start, end = float(span[0]), float(span[1])
        objects, todo = [], [self.root]
        while todo:
            obj = todo.pop()
            objects.append(obj)
            todo.extend(obj.children)
        set_interp("CONSTANT")
        for obj in objects:
            if getattr(obj, "hide_render", None) is None or obj.type == "EMPTY":
                continue
            if obj.hide_render:
                continue  # an overlay shown only by its own keys (a blink)
            for frame, hidden in ((1, start > 0.01), (sec_to_frame(start, self.fps), False),
                                  (sec_to_frame(end, self.fps), end < duration - 0.01)):
                obj.hide_render = obj.hide_viewport = hidden
                obj.keyframe_insert("hide_render", frame=frame)
                obj.keyframe_insert("hide_viewport", frame=frame)
            obj.hide_render = obj.hide_viewport = start > 0.01

    def walks(self):
        """When this character is on its way somewhere: (start, end) pairs of
        consecutive moves that change its place."""
        moves = sorted(self.inst.get("moves", []), key=lambda m: m["t"])
        spans = []
        for one, two in zip(moves, moves[1:]):
            if abs(two.get("x", 0) - one.get("x", 0)) > 0.3 and two["t"] - one["t"] > 0.2:
                spans.append((float(one["t"]), float(two["t"])))
        return spans


# ---------------------------------------------------------------- audio / output
def audio_length(path, ffmpeg):
    if path.lower().endswith(".wav"):
        try:
            with wave.open(path, "rb") as w:
                return w.getnframes() / float(w.getframerate())
        except wave.Error:
            pass
    r = subprocess.run([ffprobe_of(ffmpeg), "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def scene_duration(cfg, base_dir, ffmpeg):
    if cfg.get("duration"):
        return float(cfg["duration"])
    end = 0.0
    nar = cfg.get("narration")
    if nar:
        end = nar.get("start", 0) + audio_length(resolve(base_dir, nar["audio"]), ffmpeg)
    for ch in cfg.get("characters", []):
        for line in ch.get("lines", []):
            with open(resolve(base_dir, line["cues"]), encoding="utf-8") as f:
                cues = json.load(f)["mouthCues"]
            end = max(end, line.get("start", 0) + cues[-1]["end"])
    return end + cfg.get("tail", 1.0)


def finish_filter(finish, size):
    """The hand-made finish: a static paper grain (one pattern, held, like the
    paper itself) blended over every frame, and a slight vignette."""
    w, h = size
    grain = float(finish.get("grain", 0.0) or 0.0)
    chain = "[0:v]fps={fps},format=gbrp[base]"
    steps = []
    if grain > 0:
        steps.append(f"[1:v]format=gbrp,scale={w}:{h}[paper]")
        steps.append(f"[base][paper]blend=all_mode=overlay:all_opacity={grain:.3f}:shortest=1[grained]")
        last = "[grained]"
    else:
        last = "[base]"
    vignette = float(finish.get("vignette", 0.0) or 0.0)
    if vignette > 0:
        steps.append(f"{last}vignette=angle={vignette:.3f}[vig]")
        last = "[vig]"
    steps.append(f"{last}format=yuv420p[v]")
    return chain, ";".join(steps)


def encode(frames_dir, fps, out_fps, out, audio_items, music, duration, ffmpeg,
           finish=None, size=(1920, 1080)):
    cmd = [ffmpeg, "-loglevel", "error", "-y", "-framerate", str(fps),
           "-i", os.path.join(frames_dir, "f_%05d.png")]
    filters, labels = [], []
    n = 1
    finish = finish or {}
    if float(finish.get("grain", 0.0) or 0.0) > 0:
        # One frame of noise, looped: the grain stays put, like paper.
        cmd += ["-f", "lavfi", "-i",
                f"color=c=gray:s={size[0]}x{size[1]}:d=1,noise=alls=40:allf=u,"
                "loop=loop=-1:size=1:start=0"]
        n = 2
    for path, start, vol in audio_items:
        cmd += ["-i", path]
        ms = int(start * 1000)
        filters.append(f"[{n}:a]adelay={ms}|{ms},volume={vol}[a{n}]")
        labels.append(f"[a{n}]")
        n += 1
    if music:
        cmd += ["-stream_loop", "-1", "-i", music[0]]
        filters.append(f"[{n}:a]volume={music[1]}[a{n}]")
        labels.append(f"[a{n}]")
        n += 1
    # The drawings are held: 12 fps animation delivered at 24 fps.
    if finish:
        head, rest = finish_filter(finish, size)
        vf = head.format(fps=out_fps) + (";" + rest if rest else "")
    else:
        vf = f"[0:v]fps={out_fps},format=yuv420p[v]"
    if labels:
        filters.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0[aout]")
        cmd += ["-filter_complex", ";".join([vf] + filters), "-map", "[v]", "-map", "[aout]",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100"]
    else:
        cmd += ["-filter_complex", vf, "-map", "[v]"]
    cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-r", str(out_fps),
            "-t", f"{duration:.3f}", out]
    subprocess.run(cmd, check=True)


def main():
    args = parse_args()
    scene_path = os.path.abspath(args.scene)
    base_dir = os.path.dirname(scene_path)
    with open(scene_path, encoding="utf-8") as f:
        cfg = json.load(f)
    fps = cfg.get("fps", 12)
    tmpdir = tempfile.mkdtemp(prefix="cutout_")
    try:
        sc = reset_scene(cfg, args)
        duration = scene_duration(cfg, base_dir, args.ffmpeg)
        sc.frame_start, sc.frame_end = 1, sec_to_frame(duration, fps)

        build_camera(cfg, fps)
        build_backgrounds(cfg, base_dir, tmpdir, args.ffmpeg)
        audio = []
        nar = cfg.get("narration")
        if nar:
            audio.append((resolve(base_dir, nar["audio"]), nar.get("start", 0), nar.get("volume", 1.0)))
        for i, ch in enumerate(cfg.get("characters", [])):
            puppet = Puppet(ch, base_dir, fps, seed=cfg.get("seed", 7) + i)
            puppet.animate(duration, cfg.get("style", "smooth"), base_dir)
            for line in ch.get("lines", []):
                if line.get("audio"):
                    audio.append((resolve(base_dir, line["audio"]), line.get("start", 0), line.get("volume", 1.0)))
        build_effects(cfg, fps)
        for sfx in cfg.get("sfx", []):
            audio.append((resolve(base_dir, sfx["audio"]), sfx["t"], sfx.get("volume", 0.8)))
        music = None
        if cfg.get("music"):
            music = (resolve(base_dir, cfg["music"]["audio"]), cfg["music"].get("volume", 0.15))

        if args.save_blend:
            bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(args.save_blend))

        frames_dir = os.path.join(tmpdir, "frames")
        os.makedirs(frames_dir)
        sc.render.image_settings.file_format = "PNG"
        sc.render.filepath = os.path.join(frames_dir, "f_#####")
        total = sc.frame_end
        say("start", frames=total, fps=fps, seconds=round(duration, 3))

        def written(scene, *_):
            say("frame", frame=scene.frame_current, frames=total)

        bpy.app.handlers.render_write.append(written)
        bpy.ops.render.render(animation=True)

        out = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        say("encoding")
        w, h = cfg.get("resolution", [1920, 1080])
        size = (int(round(w * sc.render.resolution_percentage / 100)) // 2 * 2,
                int(round(h * sc.render.resolution_percentage / 100)) // 2 * 2)
        encode(frames_dir, fps, args.out_fps, out, audio, music, duration, args.ffmpeg,
               finish=cfg.get("finish"), size=size)
        if args.keep_frames:
            kept = os.path.splitext(out)[0] + "_frames"
            shutil.rmtree(kept, ignore_errors=True)
            shutil.copytree(frames_dir, kept)
        say("done", out=out, seconds=round(duration, 3))
    except Exception as exc:  # noqa: BLE001 - reported to the app, then a non-zero exit
        say("error", text=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
