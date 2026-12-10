"""The shared kit of the 3D explainer shorts: what every film's Blender script uses.

A film script imports this, says where things are at each moment as plain
functions of the time in seconds, writes one key per frame, and calls run().
Run inside Blender (see .claude/skills/explainer-3d/SKILL.md).
"""
import math
import sys
from pathlib import Path

import bpy
from mathutils import Matrix, Vector

FPS = 30
R = 100.0  # the Earth's radius in scene units
FONT = "C:/Windows/Fonts/tahomabd.ttf"
Z = Vector((0, 0, 1))
ORIGIN = Vector((0, 0, 0))


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def span(t, a, b):
    """How far t is from a to b, 0..1."""
    return clamp((t - a) / (b - a)) if b > a else float(t >= b)


def smooth(x):
    x = clamp(x)
    return x * x * (3 - 2 * x)


def ease_out(x, power=3):
    return 1 - (1 - clamp(x)) ** power


def ease_back(x, s=1.6):
    x = clamp(x) - 1
    return x * x * ((s + 1) * x + s) + 1


def lerp(a, b, x):
    return a + (b - a) * x


def globe(lat, lon, radius=R):
    """A place on the Earth as a point (the textures are read the same way)."""
    la, lo = math.radians(lat), math.radians(lon)
    return Vector((math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la))) * radius


def local(site, east=0.0, north=0.0, up=0.0):
    """A point given by its distance east, north and above a place on the ground."""
    n = globe(*site, 1.0)
    e = Z.cross(n).normalized()
    return n * R + e * east + n.cross(e) * north + n * up


def spline(keys, t):
    """A smooth path through (time, value) keys; the values are Vectors or numbers."""
    if t <= keys[0][0]:
        return keys[0][1]
    if t >= keys[-1][0]:
        return keys[-1][1]
    i = max(k for k in range(len(keys) - 1) if keys[k][0] <= t)
    (t0, p0), (t1, p1) = keys[i], keys[i + 1]

    def secant(a):
        return (keys[a + 1][1] - keys[a][1]) * (1.0 / (keys[a + 1][0] - keys[a][0]))

    def slope(k):
        # The slower of the two neighbouring stretches, so a fast stretch
        # cannot throw the path past a key it should only pass through.
        if k == 0:
            return secant(0)
        if k == len(keys) - 1:
            return secant(k - 1)
        before, after = secant(k - 1), secant(k)
        if isinstance(before, Vector):
            if before.dot(after) <= 0:
                return before * 0.0
            return before if before.length < after.length else after
        if before * after <= 0:
            return 0.0
        return before if abs(before) < abs(after) else after

    h = t1 - t0
    x = (t - t0) / h
    x2, x3 = x * x, x * x * x
    return (p0 * (2 * x3 - 3 * x2 + 1) + slope(i) * ((x3 - 2 * x2 + x) * h)
            + p1 * (-2 * x3 + 3 * x2) + slope(i + 1) * ((x3 - x2) * h))


def counter(t, start, end, total):
    return int(round(total * ease_out(span(t, start, end), 2)))


def put(owner, name, value):
    """Set a property that this Blender may or may not have."""
    try:
        setattr(owner, name, value)
        return True
    except (AttributeError, TypeError) as error:
        print(f"photo3d: {type(owner).__name__}.{name} not set ({error})")
        return False


def socket(node, *names):
    for name in names:
        if name in node.inputs:
            return node.inputs[name]
    raise KeyError(names)


def new_material(name, blended=False):
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    material.node_tree.nodes.clear()
    if blended:
        put(material, "surface_render_method", "BLENDED")
        put(material, "use_transparency_overlap", False)
    return material, material.node_tree.nodes, material.node_tree.links


def value_node(nodes, name, start=0.0):
    node = nodes.new("ShaderNodeValue")
    node.name = node.label = name
    node.outputs[0].default_value = start
    return node


def image(path, colour=True):
    picture = bpy.data.images.load(str(path), check_existing=True)
    if not colour:
        picture.colorspace_settings.name = "Non-Color"
    return picture


def sphere(scene, name, radius, material, segments=96, shadow=True):
    bpy.ops.mesh.primitive_uv_sphere_add(segments=segments, ring_count=segments // 2, radius=radius)
    thing = bpy.context.active_object
    thing.name = name
    bpy.ops.object.shade_smooth()
    thing.data.materials.append(material)
    if not shadow:
        put(thing, "visible_shadow", False)
    return thing


def map_lookup(nodes, links):
    """The direction from the Earth's centre, turned to how the maps are stored."""
    coords = nodes.new("ShaderNodeTexCoord")
    split = nodes.new("ShaderNodeSeparateXYZ")
    flip = nodes.new("ShaderNodeMath")
    flip.operation = "MULTIPLY"
    flip.inputs[1].default_value = -1.0
    join = nodes.new("ShaderNodeCombineXYZ")
    links.new(coords.outputs["Object"], split.inputs[0])
    links.new(split.outputs["X"], join.inputs["X"])
    links.new(split.outputs["Y"], flip.inputs[0])
    links.new(flip.outputs[0], join.inputs["Y"])
    links.new(split.outputs["Z"], join.inputs["Z"])
    return coords, join


def env(nodes, links, lookup, picture):
    node = nodes.new("ShaderNodeTexEnvironment")
    node.image = picture
    links.new(lookup.outputs[0], node.inputs[0])
    return node


def earth_material(assets):
    material, nodes, links = new_material("earth")
    coords, lookup = map_lookup(nodes, links)
    wet = env(nodes, links, lookup, image(assets / "nasa_day21k.jpg"))
    dry = env(nodes, links, lookup, image(assets / "dry.jpg"))
    sea = env(nodes, links, lookup, image(assets / "sea.png", colour=False))
    gone = value_node(nodes, "drained")

    # Shallow water goes first: the lighter the sea floor, the sooner it shows.
    light = nodes.new("ShaderNodeRGBToBW")
    links.new(dry.outputs[0], light.inputs[0])
    depth = nodes.new("ShaderNodeMapRange")
    depth.inputs["From Min"].default_value = 0.08
    depth.inputs["From Max"].default_value = 0.42
    links.new(light.outputs[0], depth.inputs["Value"])
    level = nodes.new("ShaderNodeMath")
    level.operation = "MULTIPLY_ADD"  # drained * 1.4 + depth
    level.inputs[1].default_value = 1.4
    links.new(gone.outputs[0], level.inputs[0])
    links.new(depth.outputs[0], level.inputs[2])
    shown = nodes.new("ShaderNodeMapRange")
    shown.inputs["From Min"].default_value = 1.0
    shown.inputs["From Max"].default_value = 1.4
    links.new(level.outputs[0], shown.inputs["Value"])

    mix = nodes.new("ShaderNodeMix")
    mix.data_type = "RGBA"
    links.new(shown.outputs[0], mix.inputs[0])
    links.new(wet.outputs[0], mix.inputs[6])
    links.new(dry.outputs[0], mix.inputs[7])

    # Fine grain the maps are too coarse to hold, for the shots near the ground.
    grain = nodes.new("ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value = 0.9
    grain.inputs["Detail"].default_value = 9.0
    grain.inputs["Roughness"].default_value = 0.62
    links.new(coords.outputs["Object"], grain.inputs["Vector"])
    shade = nodes.new("ShaderNodeMapRange")
    shade.inputs["To Min"].default_value = 0.78
    shade.inputs["To Max"].default_value = 1.2
    links.new(grain.outputs[0], shade.inputs["Value"])
    grained = nodes.new("ShaderNodeMix")
    grained.data_type = "RGBA"
    grained.blend_type = "MULTIPLY"
    links.new(shown.outputs[0], grained.inputs[0])
    links.new(mix.outputs[2], grained.inputs[6])
    links.new(shade.outputs[0], grained.inputs[7])
    bump = nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.35
    links.new(grain.outputs[0], bump.inputs["Height"])

    still_wet = nodes.new("ShaderNodeMath")  # sea * (1 - shown)
    still_wet.operation = "SUBTRACT"
    still_wet.use_clamp = True
    links.new(sea.outputs[0], still_wet.inputs[0])
    links.new(shown.outputs[0], still_wet.inputs[1])
    rough = nodes.new("ShaderNodeMapRange")
    rough.inputs["To Min"].default_value = 0.9
    rough.inputs["To Max"].default_value = 0.3
    links.new(still_wet.outputs[0], rough.inputs["Value"])

    surface = nodes.new("ShaderNodeBsdfPrincipled")
    links.new(grained.outputs[2], surface.inputs["Base Color"])
    links.new(rough.outputs[0], surface.inputs["Roughness"])
    links.new(bump.outputs[0], surface.inputs["Normal"])
    edge = nodes.new("ShaderNodeLayerWeight")
    edge.inputs["Blend"].default_value = 0.2
    haze = nodes.new("ShaderNodeMath")
    haze.operation = "POWER"
    haze.inputs[1].default_value = 2.2
    links.new(edge.outputs["Facing"], haze.inputs[0])
    glow = nodes.new("ShaderNodeMix")
    glow.data_type = "RGBA"
    links.new(haze.outputs[0], glow.inputs[0])
    dim = nodes.new("ShaderNodeMix")
    dim.data_type = "RGBA"
    dim.blend_type = "MULTIPLY"
    dim.inputs[0].default_value = 1.0
    dim.inputs[7].default_value = (0.06, 0.06, 0.06, 1)
    links.new(mix.outputs[2], dim.inputs[6])
    links.new(dim.outputs[2], glow.inputs[6])
    glow.inputs[7].default_value = (0.16, 0.42, 1.0, 1)
    links.new(glow.outputs[2], socket(surface, "Emission Color", "Emission"))
    surface.inputs["Emission Strength"].default_value = 1.0
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(surface.outputs[0], out.inputs[0])
    return material, gone


def cloud_material(assets):
    material, nodes, links = new_material("clouds", blended=True)
    _, lookup = map_lookup(nodes, links)
    cover = env(nodes, links, lookup, image(assets / "clouds.png", colour=False))
    there = value_node(nodes, "clouds", 1.0)
    alpha = nodes.new("ShaderNodeMath")
    alpha.operation = "MULTIPLY"
    links.new(cover.outputs[0], alpha.inputs[0])
    links.new(there.outputs[0], alpha.inputs[1])
    surface = nodes.new("ShaderNodeBsdfPrincipled")
    surface.inputs["Base Color"].default_value = (1, 1, 1, 1)
    surface.inputs["Roughness"].default_value = 1.0
    links.new(alpha.outputs[0], surface.inputs["Alpha"])
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(surface.outputs[0], out.inputs[0])
    return material, there


def glow_material(name, colour, strength, stops, amount=1.0):
    """A shell that glows by how edge-on it is seen: air around the planet, a hologram."""
    material, nodes, links = new_material(name, blended=True)
    edge = nodes.new("ShaderNodeLayerWeight")
    edge.inputs["Blend"].default_value = 0.35
    ramp = nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = stops[0][0]
    ramp.color_ramp.elements[0].color = (stops[0][1],) * 3 + (1,)
    ramp.color_ramp.elements[1].position = stops[1][0]
    ramp.color_ramp.elements[1].color = (stops[1][1],) * 3 + (1,)
    for position, level in stops[2:]:
        stop = ramp.color_ramp.elements.new(position)
        stop.color = (level,) * 3 + (1,)
    links.new(edge.outputs["Facing"], ramp.inputs[0])
    there = value_node(nodes, "amount", amount)
    alpha = nodes.new("ShaderNodeMath")
    alpha.operation = "MULTIPLY"
    links.new(ramp.outputs[0], alpha.inputs[0])
    links.new(there.outputs[0], alpha.inputs[1])
    light = nodes.new("ShaderNodeEmission")
    light.inputs["Color"].default_value = (*colour, 1)
    light.inputs["Strength"].default_value = strength
    clear = nodes.new("ShaderNodeBsdfTransparent")
    blend = nodes.new("ShaderNodeMixShader")
    links.new(alpha.outputs[0], blend.inputs[0])
    links.new(clear.outputs[0], blend.inputs[1])
    links.new(light.outputs[0], blend.inputs[2])
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(blend.outputs[0], out.inputs[0])
    return material, there


def water_material():
    material, nodes, links = new_material("water")
    surface = nodes.new("ShaderNodeBsdfPrincipled")
    surface.inputs["Base Color"].default_value = (0.02, 0.22, 0.75, 1)
    surface.inputs["Roughness"].default_value = 0.06
    socket(surface, "Emission Color", "Emission").default_value = (0.02, 0.2, 0.8, 1)
    surface.inputs["Emission Strength"].default_value = 0.35
    socket(surface, "Coat Weight", "Coat", "Clearcoat").default_value = 1.0
    edge = nodes.new("ShaderNodeLayerWeight")
    edge.inputs["Blend"].default_value = 0.25
    tint = nodes.new("ShaderNodeValToRGB")
    tint.color_ramp.elements[0].color = (0.01, 0.1, 0.55, 1)
    tint.color_ramp.elements[1].color = (0.25, 0.7, 1.0, 1)
    links.new(edge.outputs["Facing"], tint.inputs[0])
    links.new(tint.outputs[0], surface.inputs["Base Color"])
    links.new(tint.outputs[0], socket(surface, "Emission Color", "Emission"))
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(surface.outputs[0], out.inputs[0])
    return material


def plain_material(name, colour, rough=0.5, glow=0.0):
    material, nodes, links = new_material(name)
    surface = nodes.new("ShaderNodeBsdfPrincipled")
    surface.inputs["Base Color"].default_value = (*colour, 1)
    surface.inputs["Roughness"].default_value = rough
    if glow:
        socket(surface, "Emission Color", "Emission").default_value = (*colour, 1)
        surface.inputs["Emission Strength"].default_value = glow
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(surface.outputs[0], out.inputs[0])
    return material


def space_world():
    world = bpy.data.worlds.new("space")
    world.use_nodes = True
    nodes, links = world.node_tree.nodes, world.node_tree.links
    nodes.clear()
    coords = nodes.new("ShaderNodeTexCoord")
    cells = nodes.new("ShaderNodeTexVoronoi")
    cells.inputs["Scale"].default_value = 260.0
    links.new(coords.outputs["Generated"], cells.inputs["Vector"])
    dots = nodes.new("ShaderNodeValToRGB")
    dots.color_ramp.elements[0].position = 0.0
    dots.color_ramp.elements[0].color = (1, 1, 1, 1)
    dots.color_ramp.elements[1].position = 0.055
    dots.color_ramp.elements[1].color = (0, 0, 0, 1)
    links.new(cells.outputs["Distance"], dots.inputs[0])
    bright = nodes.new("ShaderNodeSeparateColor")
    links.new(cells.outputs["Color"], bright.inputs[0])
    power = nodes.new("ShaderNodeMath")
    power.operation = "POWER"
    power.inputs[1].default_value = 3.0
    links.new(bright.outputs[0], power.inputs[0])
    star = nodes.new("ShaderNodeMath")
    star.operation = "MULTIPLY"
    links.new(dots.outputs[0], star.inputs[0])
    links.new(power.outputs[0], star.inputs[1])
    glow = nodes.new("ShaderNodeMath")
    glow.operation = "MULTIPLY_ADD"
    glow.inputs[1].default_value = 9.0
    glow.inputs[2].default_value = 0.008
    links.new(star.outputs[0], glow.inputs[0])
    back = nodes.new("ShaderNodeBackground")
    back.inputs["Color"].default_value = (0.75, 0.85, 1, 1)
    links.new(glow.outputs[0], back.inputs["Strength"])
    out = nodes.new("ShaderNodeOutputWorld")
    links.new(back.outputs[0], out.inputs[0])
    return world


def label(scene, name, body, size, material, camera):
    curve = bpy.data.curves.new(name, "FONT")
    curve.body = body
    curve.align_x = "CENTER"
    curve.align_y = "CENTER"
    curve.size = size
    curve.extrude = size * 0.04
    curve.bevel_depth = size * 0.008
    try:
        curve.font = bpy.data.fonts.load(FONT, check_existing=True)
    except RuntimeError:
        print("photo3d: Tahoma Bold not found, using Blender's font")
    text = bpy.data.objects.new(name, curve)
    scene.collection.objects.link(text)
    curve.materials.append(material)
    faces = text.constraints.new("COPY_ROTATION")
    faces.target = camera
    put(text, "visible_shadow", False)
    return text


def arrow(scene, material):
    """A chunky arrow pointing down its own -Z, its tip at its origin."""
    bpy.ops.mesh.primitive_cone_add(vertices=48, radius1=0.55, radius2=0.0, depth=0.9, location=(0, 0, 0.45),
                                    rotation=(math.pi, 0, 0))
    head = bpy.context.active_object
    bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=0.24, depth=1.3, location=(0, 0, 1.5))
    shaft = bpy.context.active_object
    head.select_set(True)
    shaft.select_set(True)
    bpy.context.view_layer.objects.active = head
    bpy.ops.object.join()
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    bpy.ops.object.shade_auto_smooth() if hasattr(bpy.ops.object, "shade_auto_smooth") else None
    head.name = "arrow"
    head.data.materials.append(material)
    return head


def new_camera(scene, name):
    data = bpy.data.cameras.new(name)
    data.sensor_fit = "VERTICAL"
    data.sensor_height = 24.0
    data.dof.use_dof = True
    camera = bpy.data.objects.new(name, data)
    scene.collection.objects.link(camera)
    camera.rotation_mode = "QUATERNION"
    scene.camera = camera
    return camera


def aim(camera, pos, look, up, angle, stop, frame, turn=0.0, last=None):
    forward = (look - pos).normalized()
    side = forward.cross(up).normalized()
    top = side.cross(forward)
    turned = Matrix.Rotation(math.radians(turn), 3, top) if turn else Matrix.Identity(3)
    frame_of = turned @ Matrix((side, top, -forward)).transposed()
    spin = frame_of.to_quaternion()
    if last is not None and spin.dot(last) < 0:
        spin.negate()
    camera.location = pos
    camera.rotation_quaternion = spin
    camera.data.lens = 12.0 / math.tan(math.radians(angle) / 2)
    camera.data.dof.focus_distance = (look - pos).length
    camera.data.dof.aperture_fstop = stop
    camera.keyframe_insert("location", frame=frame)
    camera.keyframe_insert("rotation_quaternion", frame=frame)
    camera.data.keyframe_insert("lens", frame=frame)
    camera.data.dof.keyframe_insert("focus_distance", frame=frame)
    camera.data.dof.keyframe_insert("aperture_fstop", frame=frame)
    return spin


def key(owner, name, value, frame):
    setattr(owner, name, value)
    owner.keyframe_insert(name, frame=frame)


def key_value(node, value, frame):
    node.outputs[0].default_value = value
    node.outputs[0].keyframe_insert("default_value", frame=frame)


def film_look(scene, width, height):
    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = 100
    scene.render.fps = FPS
    scene.render.image_settings.file_format = "JPEG"
    scene.render.image_settings.quality = 95
    scene.render.use_motion_blur = True
    put(scene.render, "motion_blur_shutter", 0.6)
    for name in ("Khronos PBR Neutral", "AgX", "Filmic"):
        if put(scene.view_settings, "view_transform", name):
            break


def ember_material(name, cool=(1.0, 0.45, 0.05), hot=(0.75, 0.88, 1.0)):
    """A thing that shines by itself. Returns the material and three value nodes
    to key: heat (0 = the cool colour, 1 = the hot one), power (how bright),
    there (0 = not there, 1 = solid)."""
    material, nodes, links = new_material(name, blended=True)
    heat = value_node(nodes, "heat", 0.0)
    power = value_node(nodes, "power", 5.0)
    there = value_node(nodes, "there", 1.0)
    colour = nodes.new("ShaderNodeMix")
    colour.data_type = "RGBA"
    colour.inputs[6].default_value = (*cool, 1)
    colour.inputs[7].default_value = (*hot, 1)
    links.new(heat.outputs[0], colour.inputs[0])
    light = nodes.new("ShaderNodeEmission")
    links.new(colour.outputs[2], light.inputs["Color"])
    links.new(power.outputs[0], light.inputs["Strength"])
    clear = nodes.new("ShaderNodeBsdfTransparent")
    blend = nodes.new("ShaderNodeMixShader")
    links.new(there.outputs[0], blend.inputs[0])
    links.new(clear.outputs[0], blend.inputs[1])
    links.new(light.outputs[0], blend.inputs[2])
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(blend.outputs[0], out.inputs[0])
    return material, heat, power, there


def fire_material(name, dark=(0.7, 0.1, 0.0), bright=(1.0, 0.7, 0.18), grain=0.12, strength=1.9):
    """Boiling fire seen from outside or inside: the face of a star, a fireball.
    grain: how fine the boiling is, per scene unit. Returns the material and
    two value nodes to key: clock (move it to make the fire boil) and there
    (0 = see-through, 1 = solid)."""
    material, nodes, links = new_material(name, blended=True)
    clock = value_node(nodes, "clock", 0.0)
    there = value_node(nodes, "there", 1.0)
    coords = nodes.new("ShaderNodeTexCoord")
    boil = nodes.new("ShaderNodeTexNoise")
    boil.noise_dimensions = "4D"
    boil.inputs["Scale"].default_value = grain
    boil.inputs["Detail"].default_value = 10.0
    boil.inputs["Roughness"].default_value = 0.68
    links.new(coords.outputs["Object"], boil.inputs["Vector"])
    links.new(clock.outputs[0], boil.inputs["W"])
    ramp = nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.36
    ramp.color_ramp.elements[0].color = (*dark, 1)
    ramp.color_ramp.elements[1].position = 0.7
    ramp.color_ramp.elements[1].color = (*bright, 1)
    middle = ramp.color_ramp.elements.new(0.52)
    middle.color = ((dark[0] + bright[0]) / 2 + 0.2, (dark[1] + bright[1]) / 2, dark[2], 1)
    fine = nodes.new("ShaderNodeTexNoise")  # the small grain a close look needs
    fine.noise_dimensions = "4D"
    fine.inputs["Scale"].default_value = grain * 7.0
    fine.inputs["Detail"].default_value = 6.0
    links.new(coords.outputs["Object"], fine.inputs["Vector"])
    links.new(clock.outputs[0], fine.inputs["W"])
    coarse = nodes.new("ShaderNodeMath")
    coarse.operation = "MULTIPLY"
    coarse.inputs[1].default_value = 0.68
    links.new(boil.outputs[0], coarse.inputs[0])
    both = nodes.new("ShaderNodeMath")
    both.operation = "MULTIPLY_ADD"
    both.inputs[1].default_value = 0.32
    links.new(fine.outputs[0], both.inputs[0])
    links.new(coarse.outputs[0], both.inputs[2])
    links.new(both.outputs[0], ramp.inputs[0])
    edge = nodes.new("ShaderNodeLayerWeight")
    edge.inputs["Blend"].default_value = 0.3
    limb = nodes.new("ShaderNodeMapRange")  # dimmer toward the edge, as a star is
    limb.inputs["To Min"].default_value = strength
    limb.inputs["To Max"].default_value = strength * 0.45
    links.new(edge.outputs["Facing"], limb.inputs["Value"])
    light = nodes.new("ShaderNodeEmission")
    links.new(ramp.outputs[0], light.inputs["Color"])
    links.new(limb.outputs[0], light.inputs["Strength"])
    clear = nodes.new("ShaderNodeBsdfTransparent")
    blend = nodes.new("ShaderNodeMixShader")
    links.new(there.outputs[0], blend.inputs[0])
    links.new(clear.outputs[0], blend.inputs[1])
    links.new(light.outputs[0], blend.inputs[2])
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(blend.outputs[0], out.inputs[0])
    return material, clock, there


def add_sun(scene, radius=R):
    """The sun at the origin, with its core (a fifth of its radius) inside.
    Returns three value nodes to key: clock (its boiling; a tenth of the time
    in seconds looks right), solid (below 1 the core shows through) and halo
    (the glow round it; set it to 0 when the camera is close to the surface,
    where it shows as a band)."""
    face, clock, solid = fire_material("sun", grain=12.0 / radius)
    sphere(scene, "sun", radius, face, segments=192, shadow=False)
    halo, halo_there = glow_material("corona", (1.0, 0.5, 0.1), 2.0, [(0.0, 0.0), (0.5, 0.0), (0.82, 0.4), (1.0, 0.0)])
    sphere(scene, "corona", radius * 1.07, halo, segments=128, shadow=False)
    heart, _, power, _ = ember_material("core", cool=(0.85, 0.93, 1.0))
    power.outputs[0].default_value = 9.0
    put(heart, "surface_render_method", "DITHERED")
    sphere(scene, "core", radius * 0.21, heart, segments=96, shadow=False)
    return clock, solid, halo_there


def whip(t, cuts, reach=0.17, wide=48.0):
    """A fast turn of the camera into and out of each cut, in degrees."""
    for cut in cuts:
        if cut - reach <= t < cut:
            return wide * span(t, cut - reach, cut) ** 2
        if cut <= t < cut + reach:
            return -wide * (1 - span(t, cut, cut + reach)) ** 2
    return 0.0


def space_scene(name="space", samples=48):
    """A scene in space, drawn fast (Eevee): stars, a camera. Returns scene, camera."""
    scene = bpy.data.scenes.new(name)
    bpy.context.window.scene = scene
    scene.world = space_world()
    for engine in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        if put(scene.render, "engine", engine):
            break
    put(scene.eevee, "taa_render_samples", samples)
    put(scene.eevee, "use_raytracing", True)
    put(scene.eevee, "motion_blur_steps", 3)
    scene.view_settings.exposure = 0.0

    camera = new_camera(scene, "space_camera")
    camera.data.clip_start = 0.05
    camera.data.clip_end = 6000.0
    return scene, camera


def add_earth(scene, assets, sun_site=(16.0, -104.0)):
    """The Earth (radius R at the origin), its clouds, air and sun.

    Returns three value nodes to key with key_value: how much of the sea is
    drained (0..1), how much cloud is there (0..1), how much the air glows
    (fade it out when the camera is near the ground)."""
    sun_data = bpy.data.lights.new("sun", "SUN")
    sun_data.energy = 4.5
    sun_data.angle = math.radians(2.0)
    sun = bpy.data.objects.new("sun", sun_data)
    scene.collection.objects.link(sun)
    sun.rotation_mode = "QUATERNION"
    sun.rotation_quaternion = globe(*sun_site, 1.0).to_track_quat("Z", "Y")
    fill_data = bpy.data.lights.new("fill", "SUN")
    fill_data.energy = 0.35
    fill_data.color = (0.6, 0.75, 1.0)
    put(fill_data, "use_shadow", False)
    fill = bpy.data.objects.new("fill", fill_data)
    scene.collection.objects.link(fill)
    fill.rotation_mode = "QUATERNION"
    fill.rotation_quaternion = globe(40, 150, 1.0).to_track_quat("Z", "Y")

    earth_look, gone = earth_material(assets)
    sphere(scene, "earth", R, earth_look, segments=256)
    cloud_look, cloud_there = cloud_material(assets)
    sphere(scene, "clouds", R + 0.35, cloud_look, segments=128, shadow=False)
    air_look, air_there = glow_material("air", (0.3, 0.6, 1.0), 1.3, [(0.0, 0.0), (0.45, 0.0), (0.8, 0.32), (1.0, 0.0)])
    sphere(scene, "air", R * 1.028, air_look, segments=128, shadow=False)
    return gone, cloud_there, air_there


def studio_scene(name="studio", samples=96, backdrop=(0.86, 0.83, 0.78), stand=(0.9, 0.3, 0.02), fast=False):
    """A product-shot studio: a seamless backdrop, a round stand 26 cm across with
    its top at height 0, two lamps (objects "key" and "rim"), a camera. Things are
    in metres. Drawn slowly and truly (Cycles, about 9 s a frame: glass, liquids),
    or with fast=True quickly (Eevee: solid and glowing things). Returns scene, camera."""
    scene = bpy.data.scenes.new(name)
    bpy.context.window.scene = scene
    if fast:
        for engine in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
            if put(scene.render, "engine", engine):
                break
        put(scene.eevee, "taa_render_samples", 48)
        put(scene.eevee, "use_raytracing", True)
        put(scene.eevee, "motion_blur_steps", 3)
    else:
        scene.render.engine = "CYCLES"
    scene.cycles.samples = samples
    put(scene.cycles, "use_denoising", True)
    put(scene.cycles, "device", "GPU")
    put(scene.cycles, "transmission_bounces", 12)
    put(scene.cycles, "max_bounces", 16)
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        for kind in ("OPTIX", "CUDA"):
            try:
                prefs.compute_device_type = kind
                break
            except TypeError:
                continue
        prefs.get_devices()
        for device in prefs.devices:
            device.use = device.type != "CPU"
    except Exception as error:  # noqa: BLE001 - the CPU renders it, only slower
        print("photo3d: no graphics card for Cycles:", error)

    world = bpy.data.worlds.new("studio")
    world.use_nodes = True
    nodes, links = world.node_tree.nodes, world.node_tree.links
    nodes.clear()
    back = nodes.new("ShaderNodeBackground")
    back.inputs["Color"].default_value = (1.0, 0.97, 0.93, 1)
    back.inputs["Strength"].default_value = 0.8
    out = nodes.new("ShaderNodeOutputWorld")
    links.new(back.outputs[0], out.inputs[0])
    scene.world = world

    camera = new_camera(scene, "studio_camera")
    camera.data.clip_start = 0.002
    camera.data.clip_end = 50.0

    # The backdrop: one sheet, floor curving up into wall, in the channel's colour.
    wall = plain_material("backdrop", backdrop, rough=0.6)
    bpy.ops.mesh.primitive_plane_add(size=1.0)
    sheet = bpy.context.active_object
    points = []
    steps = 24
    for side in (-3.0, 3.0):
        row = [(side, -3.0, 0.0), (side, 0.9, 0.0)]
        for i in range(1, steps + 1):
            a = math.pi / 2 * i / steps
            row.append((side, 0.9 + 0.7 * math.sin(a), 0.7 - 0.7 * math.cos(a)))
        row.append((side, 1.6, 4.0))
        points.append(row)
    count = len(points[0])
    mesh = bpy.data.meshes.new("backdrop")
    mesh.from_pydata(points[0] + points[1], [],
                     [(i, i + 1, count + i + 1, count + i) for i in range(count - 1)])
    sheet.data = mesh
    sheet.name = "backdrop"
    for face in mesh.polygons:
        face.use_smooth = True
    mesh.materials.append(wall)
    probe = Vector((0, 0, 1))
    if mesh.polygons[0].normal.dot(probe) < 0:
        mesh.flip_normals()

    white = plain_material("stand", stand, rough=0.35)
    bpy.ops.mesh.primitive_cylinder_add(vertices=96, radius=0.13, depth=0.03, location=(0, 0, -0.015))
    stand = bpy.context.active_object
    bpy.ops.object.shade_auto_smooth() if hasattr(bpy.ops.object, "shade_auto_smooth") else None
    stand.data.materials.append(white)
    bevel = stand.modifiers.new("edge", "BEVEL")
    bevel.width = 0.004
    bevel.segments = 4

    lamp_data = bpy.data.lights.new("key", "AREA")
    lamp_data.energy = 25.0
    lamp_data.size = 0.9
    lamp = bpy.data.objects.new("key", lamp_data)
    scene.collection.objects.link(lamp)
    lamp.location = (-0.9, -0.6, 1.1)
    lamp.rotation_mode = "QUATERNION"
    lamp.rotation_quaternion = Vector(lamp.location).to_track_quat("Z", "Y")
    rim_data = bpy.data.lights.new("rim", "AREA")
    rim_data.energy = 30.0
    rim_data.size = 0.5
    rim = bpy.data.objects.new("rim", rim_data)
    scene.collection.objects.link(rim)
    rim.location = (0.8, 0.7, 0.5)
    rim.rotation_mode = "QUATERNION"
    rim.rotation_quaternion = Vector(rim.location).to_track_quat("Z", "Y")
    return scene, camera


def glass_of_water(scene):
    """A tumbler of blue water standing at the origin, 14 cm tall."""
    glass_look, nodes, links = new_material("glass")
    # A thin shell that only shines: light passes straight through it, so the
    # water alone bends what is seen behind.
    clear = nodes.new("ShaderNodeBsdfTransparent")
    clear.inputs["Color"].default_value = (0.97, 0.99, 1.0, 1)
    shine = nodes.new("ShaderNodeBsdfGlossy")
    shine.inputs["Roughness"].default_value = 0.02
    edge = nodes.new("ShaderNodeFresnel")
    edge.inputs["IOR"].default_value = 1.5
    shell = nodes.new("ShaderNodeMixShader")
    links.new(edge.outputs[0], shell.inputs[0])
    links.new(clear.outputs[0], shell.inputs[1])
    links.new(shine.outputs[0], shell.inputs[2])
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(shell.outputs[0], out.inputs[0])
    liquid_look, nodes, links = new_material("liquid")
    liquid = nodes.new("ShaderNodeBsdfGlass")
    liquid.inputs["IOR"].default_value = 1.33
    liquid.inputs["Color"].default_value = (0.16, 0.5, 1.0, 1)
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(liquid.outputs[0], out.inputs["Surface"])

    # The glass: a profile turned round its axis, thick at the foot.
    profile = [(0.0, 0.0), (0.036, 0.0), (0.0385, 0.004), (0.043, 0.14), (0.0405, 0.14), (0.0362, 0.012),
               (0.0, 0.012)]
    turned = bpy.data.meshes.new("glass")
    turned.from_pydata([(x, 0.0, z) for x, z in profile], [(i, i + 1) for i in range(len(profile) - 1)], [])
    glass = bpy.data.objects.new("glass", turned)
    scene.collection.objects.link(glass)
    screw = glass.modifiers.new("turn", "SCREW")
    screw.steps = screw.render_steps = 96
    screw.use_merge_vertices = True
    screw.use_smooth_shade = True
    screw.use_normal_calculate = True
    turned.materials.append(glass_look)
    # Smooth round the glass but not over the corners of its profile, or the
    # whole wall shades as one curve and mirrors the room.
    bpy.ops.object.select_all(action="DESELECT")
    glass.select_set(True)
    bpy.context.view_layer.objects.active = glass
    bpy.ops.object.shade_auto_smooth(angle=math.radians(30))
    # The water reaches a hair into the glass, so no film of air sits between them.
    bpy.ops.mesh.primitive_cone_add(vertices=96, radius1=0.0355, radius2=0.0388, depth=0.098,
                                    location=(0, 0, 0.0115 + 0.049))
    water = bpy.context.active_object
    water.name = "water"
    bpy.ops.object.shade_auto_smooth() if hasattr(bpy.ops.object, "shade_auto_smooth") else None
    water.data.materials.append(liquid_look)
    return glass, water


def run(end, parts):
    """Render a film. end: its length in seconds. parts: [(first frame, build)] in
    order, where build(assets, first, last) makes the scene that plays from that
    frame and writes one key per frame from first - 1 to last + 1."""
    args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    options = dict(zip(args[::2], args[1::2]))
    home = Path(options["--home"]).resolve()
    scale = float(options.get("--scale", 1.0))
    width, height = int(1080 * scale) // 2 * 2, int(1920 * scale) // 2 * 2
    total = int(round(end * FPS))
    if "--stills" in options:
        wanted = sorted(int(f) for f in options["--stills"].split(","))
        first, last = wanted[0], wanted[-1]
    else:
        first, last = (int(f) for f in options.get("--frames", f"0-{total - 1}").split("-"))
        wanted = None
    frames = home / "frames"
    frames.mkdir(exist_ok=True)

    scenes = []
    for i, (begins, build) in enumerate(parts):
        until = parts[i + 1][0] - 1 if i + 1 < len(parts) else total - 1
        start, stop = max(first, begins), min(last, until)
        if start <= stop:
            scenes.append((build(home / "assets", start, stop), start, stop))
    for scene, start, stop in scenes:
        film_look(scene, width, height)
        bpy.context.window.scene = scene
        if wanted is None:
            scene.frame_start, scene.frame_end = start, stop
            scene.render.filepath = str(frames / "f_")
            bpy.ops.render.render(animation=True, scene=scene.name)
            continue
        for frame in wanted:
            if start <= frame <= stop:
                scene.frame_set(frame)
                scene.render.filepath = str(frames / f"still_{frame:04d}.jpg")
                bpy.ops.render.render(write_still=True, scene=scene.name)
    print("photo3d: done")
