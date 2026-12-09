"""Cutout animation: narrated 2D stories rendered by Blender, not by a video model.

A scene drawn by Wan 2.2 is generated motion, and characters melt. Here a
character is drawn once, split into parts (body, head, arms) and moved by
Blender like a paper puppet: blinks, breathing, small head tilts, gestures,
slides, and a parallax camera. A rendered scene is a video clip like any other,
so it goes on the timeline the way a Wan clip does.

Modules
-------
``blender``       find Blender and render a scene JSON to an MP4
``overlays``      aligned overlay layers (closed eyes) from edited copies of a head
``placeholders``  stand-in art, so the renderer can be checked without the models

The renderer itself is ``local_services/blender/render_scene.py``; it runs in
Blender's own Python. See docs/cutout-animation.md.
"""
