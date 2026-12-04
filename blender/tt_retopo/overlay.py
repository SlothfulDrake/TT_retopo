"""Viewport overlay: colors the vertices of the spots marked for Claude (core.mark) in MARK_COLOR
on every visible version of the part. Nothing is written to the meshes; batches are rebuilt only
when the marks, the mesh or its transform change."""
import bpy
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader

from . import core

POINT_SIZE = 6.0
_state = {"handle": None, "key": None, "objs": [], "batches": {}}


def _marked_objects():
    try:
        m = core.cached_manifest()
    except (RuntimeError, OSError, KeyError):
        return []
    key = core._cache.get("key")
    if _state["key"] != key:              # manifest changed: marks may have been added or cleared
        ids = {it["id"] for it in m["items"] if it.get("marks")}
        _state["objs"] = [o.name for o in bpy.data.objects
                          if o.type == "MESH" and o.get("ttr_id") in ids] if ids else []
        _state["key"] = key
        _state["batches"].clear()
    return _state["objs"]


def _batch(obj, shader):
    me = obj.data
    key = (me.as_pointer(), len(me.vertices), tuple(map(tuple, obj.matrix_world)), obj.mode)
    cached = _state["batches"].get(obj.name)
    if cached and cached[0] == key:
        return cached[1]
    co, hit = core.marked_mask(obj)
    pts = co[hit].astype(np.float32)
    out = batch_for_shader(shader, "POINTS", {"pos": pts}) if len(pts) else None
    _state["batches"][obj.name] = (key, out)
    return out


def draw():
    objs = _marked_objects()
    if not objs:
        return
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    gpu.state.depth_test_set("LESS_EQUAL")
    gpu.state.point_size_set(POINT_SIZE)
    try:
        shader.bind()
        shader.uniform_float("color", core.MARK_COLOR)
        for name in objs:
            obj = bpy.data.objects.get(name)
            if obj is None or not obj.visible_get():
                continue
            pts = _batch(obj, shader)
            if pts:
                pts.draw(shader)
    finally:
        gpu.state.point_size_set(1.0)
        gpu.state.depth_test_set("NONE")


def register():
    if _state["handle"] is None:
        _state["handle"] = bpy.types.SpaceView3D.draw_handler_add(draw, (), "WINDOW", "POST_VIEW")


def unregister():
    if _state["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_state["handle"], "WINDOW")
        _state["handle"] = None
    _state["batches"].clear()
    _state["key"] = None
