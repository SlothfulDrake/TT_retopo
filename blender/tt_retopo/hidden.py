"""Runs inside the hidden Blender that Claude Edit works in, never in the user's Blender:

    blender -b <work>/in.blend --python hidden.py -- <port> <job_dir> <parent_pid>

in.blend holds copies of the objects to edit (bpy.data.libraries.write, not linked to a scene). This
links them into the scene and serves the Blender MCP bridge protocol on <port> with the MCP add-on's
own blocking server. Background Blender has no screen, so the screenshot tools would fail: those
requests get a Workbench render of the objects instead, aimed by scene["ttr_shot"]. Exits when the
user's Blender (parent_pid) goes away.
"""
import base64
import ctypes
import json
import os
import re
import sys
import tempfile
import threading

import bpy
from mathutils import Vector

SHOT_KEY = "ttr_shot"
SHOT_SIGNATURE = "Screenshots are not available in background mode"   # in both screenshot tools' code
DEFAULT_SHOT_BYTES = 750_000
SHOT_SIZE = (960, 720)


def _refs():
    """Names of the read-only reference objects (Subdiv / Realtime of the selected parts), from refs.json."""
    try:
        with open(os.path.join(os.path.dirname(bpy.data.filepath), "refs.json"), encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def _setup(job_dir):
    scene = bpy.context.scene
    refs = _refs()
    for o in bpy.data.objects:
        if not o.users_collection:
            scene.collection.objects.link(o)
        o.use_fake_user = False
    for o in scene.objects:
        o.select_set(o.type == "MESH" and o.name not in refs)
        if o.name in refs:                  # they overlap the parts: hidden, so also left out of renders
            o.hide_set(True)
    meshes = [o for o in scene.objects if o.type == "MESH" and o.name not in refs]
    if meshes:
        bpy.context.view_layer.objects.active = meshes[0]
    try:                                    # ttr.marks()/mark_verts() read the job's manifest
        import tt_retopo.core as ttr
        ttr._state["job_dir"] = job_dir
    except ImportError:
        pass


def _shot_box(spec):
    if spec.get("min") and spec.get("max"):
        return Vector(spec["min"]), Vector(spec["max"])
    names = spec.get("objects") or [o.name for o in bpy.context.scene.objects if o.type == "MESH" and o.visible_get()]
    pts = [o.matrix_world @ Vector(c) for n in names if (o := bpy.data.objects.get(n)) and o.type == "MESH"
           for c in o.bound_box]
    if not pts:
        return Vector((-1, -1, -1)), Vector((1, 1, 1))
    return (Vector([min(p[i] for p in pts) for i in range(3)]),
            Vector([max(p[i] for p in pts) for i in range(3)]))


def render_png(size_limit):
    """Workbench render framing scene["ttr_shot"] = {"objects": [...] or "min"/"max": world box,
    "dir": camera direction from the center (default (1, -1, 0.7)), "zoom": >1 closer,
    "wire": False to leave out the wireframe drawn over the shaded mesh}. Returns PNG bytes."""
    scene = bpy.context.scene
    spec = dict(scene.get(SHOT_KEY) or {})
    lo, hi = _shot_box(spec)
    center, diag = (lo + hi) / 2, max((hi - lo).length, 1e-6)
    d = Vector(spec.get("dir") or (1.0, -1.0, 0.7)).normalized()
    cam = bpy.data.objects.get("TTR_shot_cam")
    if cam is None:
        cam = bpy.data.objects.new("TTR_shot_cam", bpy.data.cameras.new("TTR_shot_cam"))
        scene.collection.objects.link(cam)
    cam.data.type = "ORTHO"
    cam.data.ortho_scale = diag * 1.05 / float(spec.get("zoom") or 1.0)
    cam.data.clip_start, cam.data.clip_end = diag * 0.001, diag * 10
    cam.location = center + d * diag * 3
    cam.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
    scene.camera = cam
    r = scene.render
    r.engine = "BLENDER_WORKBENCH"
    r.resolution_x, r.resolution_y = SHOT_SIZE
    r.resolution_percentage = 100
    r.film_transparent = False
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGB"
    sh = scene.display.shading
    sh.light, sh.color_type, sh.single_color = "STUDIO", "OBJECT", (0.75, 0.75, 0.75)
    sh.show_cavity, sh.cavity_type = True, "BOTH"
    sh.show_object_outline = True
    scene.display.render_aa = "8"
    # in the work folder (inside the job, next to in.blend), so nothing lands outside the scene folder
    path = os.path.join(os.path.dirname(bpy.data.filepath) or tempfile.gettempdir(), "shot.png")
    # a render has no overlays, so the wireframe is drawn by temporary dark wire copies of each mesh
    px = cam.data.ortho_scale / SHOT_SIZE[0]            # one pixel in scene units, at full size
    # renders ignore viewport hiding: leave out what's hidden (e.g. the reference objects)
    render_hidden = [(o, o.hide_render) for o in scene.objects if o.type == "MESH"]
    for o, _h in render_hidden:
        o.hide_render = o.hide_render or not o.visible_get()
    wires = _add_wires(px * WIRE_PX) if spec.get("wire", True) else []
    try:
        pct = 100
        while True:
            r.resolution_percentage = pct
            r.filepath = path
            bpy.ops.render.render(write_still=True)
            with open(path, "rb") as f:
                data = f.read()
            if len(data) <= size_limit or pct <= 25:
                return data
            pct = int(pct * 0.75)
    finally:
        _remove_wires(wires)
        for o, h in render_hidden:
            o.hide_render = h


WIRE_PX = 0.9                     # wire thickness in pixels of the full-size shot
WIRE_COLOR = (0.08, 0.08, 0.08, 1.0)
MESH_COLOR = (0.75, 0.75, 0.75, 1.0)


def _add_wires(thickness):
    """For every visible mesh: grey object color, plus a linked copy with a Wireframe modifier in dark.
    Returns [(original, old color, wire copy)] for _remove_wires."""
    added = []
    for o in [o for o in bpy.context.scene.objects if o.type == "MESH" and o.visible_get()]:
        w = bpy.data.objects.new("TTR_wire_" + o.name, o.data)
        w.matrix_world = o.matrix_world.copy()
        bpy.context.scene.collection.objects.link(w)
        mod = w.modifiers.new("wire", "WIREFRAME")
        mod.thickness, mod.use_relative_offset, mod.offset = thickness, False, 0.0
        mod.use_even_offset, mod.use_boundary = False, True
        w.color = WIRE_COLOR
        added.append((o, tuple(o.color), w))
        o.color = MESH_COLOR
    return added


def _remove_wires(added):
    for o, color, w in added:
        o.color = color
        bpy.data.objects.remove(w)


_shown = [0]


def show_user(objects=None, min=None, max=None, dir=None, zoom=None):  # pylint: disable=redefined-builtin
    """For the chat window: render the spot (same aiming as scene["ttr_shot"]; arguments override it)
    at full size into the work folder as ask_<n>.png and open it in the user's image viewer, since the
    chat window can't show images. Returns the file's path."""
    scene = bpy.context.scene
    spec = dict(scene.get(SHOT_KEY) or {})
    given = {"objects": objects, "min": min, "max": max, "dir": dir, "zoom": zoom}
    if objects or min:
        spec.pop("objects", None), spec.pop("min", None), spec.pop("max", None)
    spec.update({k: v for k, v in given.items() if v is not None})
    scene[SHOT_KEY] = spec
    data = render_png(10_000_000)
    _shown[0] += 1
    path = os.path.join(os.path.dirname(bpy.data.filepath) or tempfile.gettempdir(), "ask_%02d.png" % _shown[0])
    with open(path, "wb") as f:
        f.write(data)
    try:
        os.startfile(path)
    except OSError:
        pass
    return path


_opened = [0]


def open_copy():
    """Save this hidden Blender's current state as look_<n>.blend in the work folder and open it in a
    normal Blender window, so the user can look around. It's a copy: changes there don't come back.
    Returns the file's path."""
    import subprocess
    _opened[0] += 1
    path = os.path.join(os.path.dirname(bpy.data.filepath) or tempfile.gettempdir(), "look_%02d.blend" % _opened[0])
    refs = _refs()
    hidden = {o.name: o.hide_get() for o in bpy.context.scene.objects}
    for o in bpy.context.scene.objects:          # the copy opens with the edited objects in view
        if o.name not in refs and o.type == "MESH":
            o.hide_set(False)
    bpy.ops.wm.save_as_mainfile(filepath=path, copy=True)
    for o in bpy.context.scene.objects:
        if o.name in hidden:
            o.hide_set(hidden[o.name])
    subprocess.Popen([bpy.app.binary_path, path])
    return path


def _patch_server(server):
    """Answer screenshot requests with a render; everything else runs as usual."""
    execute = server._execute_code

    def _execute_code(code, strict_json):
        if SHOT_SIGNATURE not in code:
            return execute(code, strict_json)
        m = re.search(r"size_limit_in_bytes=(\d+)", code)
        limit = int(m.group(1)) if m and int(m.group(1)) > 0 else DEFAULT_SHOT_BYTES
        try:
            data = render_png(limit)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            return server._ExecResult({"status": "ok", "result": {"status": "error", "message": "Render failed: %s" % ex}})
        return server._ExecResult({"status": "ok", "result": {"status": "ok",
                                                              "image_base64": base64.b64encode(data).decode()}})
    server._execute_code = _execute_code


def _exit_with_parent(pid):
    """Windows: wait on the user's Blender process and quit with it."""
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x00100000, False, pid)        # SYNCHRONIZE
    if not h:
        os._exit(0)
    k32.WaitForSingleObject(h, 0xFFFFFFFF)
    os._exit(0)


def main():
    port, job_dir, parent = sys.argv[sys.argv.index("--") + 1:][:3]
    threading.Thread(target=_exit_with_parent, args=(int(parent),), daemon=True).start()
    _setup(job_dir)
    import builtins
    builtins.show_user = show_user          # callable from any execute_blender_code call
    builtins.open_copy = open_copy
    pkg =next((n for n in sys.modules if n.endswith(".mcp") and n.startswith("bl_ext.")), None)
    if pkg is None:
        print("TTR_HIDDEN_ERROR: the Blender MCP add-on isn't enabled", flush=True)
        os._exit(1)
    server = sys.modules[pkg + ".mcp_to_blender_server"] if pkg + ".mcp_to_blender_server" in sys.modules else \
        __import__(pkg + ".mcp_to_blender_server", fromlist=["x"])
    blocking = __import__(pkg + ".execute_blocking", fromlist=["x"])
    _patch_server(server)
    server.start("localhost", int(port))
    print("TTR_HIDDEN_READY %s" % port, flush=True)
    try:
        blocking.run()
    finally:
        server.stop()


main()
