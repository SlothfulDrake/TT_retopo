"""OBJ writer for the trip back to Maya: object space, Y-up, Maya scene units, many parts per file.

Reading uses Blender's native importer (see core.load_job); writing is done here so the output
ignores each object's placement in Blender and matches what tt_retopo_maya.read_obj expects.
"""
import os

import bpy
import numpy as np

NO_MATERIAL = "TTR_NONE"


def _to_maya(a):
    # Blender Z-up -> Maya Y-up: (x, y, z) -> (x, z, -y)
    return np.column_stack((a[:, 0], a[:, 2], -a[:, 1]))


def _write_block(f, obj, obj_name, to_meters, off):
    """Write one object as shown, with its modifiers (e.g. Smooth by Angle) applied; `off` holds
    the file's running [v, vt, vn] counts and is advanced."""
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    try:
        return _write_mesh(f, obj, ev.to_mesh(), obj_name, to_meters, off)
    finally:
        ev.to_mesh_clear()


def _write_mesh(f, obj, me, obj_name, to_meters, off):
    co = np.empty(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = _to_maya(co.reshape(-1, 3).astype(np.float64)) / to_meters

    n_loops = len(me.loops)
    loop_vert = np.empty(n_loops, np.int32)
    me.loops.foreach_get("vertex_index", loop_vert)

    nrm = np.empty(n_loops * 3, np.float32)
    me.corner_normals.foreach_get("vector", nrm)
    nrm_u, nrm_i = np.unique(np.round(_to_maya(nrm.reshape(-1, 3)), 6), axis=0, return_inverse=True)

    uv_layer = me.uv_layers.active
    if uv_layer:
        uv = np.empty(n_loops * 2, np.float32)
        uv_layer.data.foreach_get("uv", uv)
        uv_u, uv_i = np.unique(np.round(uv.reshape(-1, 2).astype(np.float64), 7), axis=0, return_inverse=True)
        toks = ["%d/%d/%d" % t for t in zip(loop_vert + 1 + off[0], uv_i.ravel() + 1 + off[1],
                                             nrm_i.ravel() + 1 + off[2])]
    else:
        uv_u = np.empty((0, 2))
        toks = ["%d//%d" % t for t in zip(loop_vert + 1 + off[0], nrm_i.ravel() + 1 + off[2])]

    n_polys = len(me.polygons)
    starts = np.empty(n_polys, np.int32)
    totals = np.empty(n_polys, np.int32)
    mat_idx = np.empty(n_polys, np.int32)
    me.polygons.foreach_get("loop_start", starts)
    me.polygons.foreach_get("loop_total", totals)
    me.polygons.foreach_get("material_index", mat_idx)
    # the UV Checker view puts a checker on top of the slots (link OBJECT): Maya gets the mesh's own
    def _mat(i, s):
        m = s.material
        if m is not None and m.name.startswith("TTR_UV_Checker") and i < len(obj.data.materials):
            m = obj.data.materials[i]
        return m.name if m else NO_MATERIAL
    mats = [_mat(i, s).replace(" ", "_") for i, s in enumerate(obj.material_slots)]
    mats = mats or [NO_MATERIAL]

    f.write("o %s\n" % obj_name)
    np.savetxt(f, co, fmt="v %.9g %.9g %.9g")
    if len(uv_u):
        np.savetxt(f, uv_u, fmt="vt %.9g %.9g")
    np.savetxt(f, nrm_u, fmt="vn %.7g %.7g %.7g")
    cur = None
    lines = []
    for s, t, m in zip(starts, totals, mat_idx):
        if m != cur:
            lines.append("usemtl %s\n" % mats[min(m, len(mats) - 1)])
            cur = m
        lines.append("f " + " ".join(toks[s:s + t]) + "\n")
    f.writelines(lines)

    off[0] += len(co)
    off[1] += len(uv_u)
    off[2] += len(nrm_u)
    return set(mats)


def write_obj(path, entries, to_meters):
    """Write [(obj_name, blender_object), ...] into one OBJ (+ .mtl)."""
    mtl_name = os.path.splitext(os.path.basename(path))[0] + ".mtl"
    off = [0, 0, 0]
    used = set()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# TT_retopo OBJ: object space, Maya units, Y-up\nmtllib %s\n" % mtl_name)
        for obj_name, obj in entries:
            used |= _write_block(f, obj, obj_name, to_meters, off)
    with open(os.path.join(os.path.dirname(path), mtl_name), "w", encoding="utf-8", newline="\n") as f:
        for m in sorted(used):
            f.write("newmtl %s\nKd 0.7 0.7 0.7\n\n" % m)
