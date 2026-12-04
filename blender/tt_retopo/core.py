"""TT_retopo core: whole-asset jobs from Maya, two-stage retopo, review by exception, hand-off back.

Three versions of every part live in Blender, overlapping in place:
  BEFORE   the CAD mesh from Maya
  SUBDIV   clean quads: welded, degenerate/loose geometry removed, triangle pairs joined into
           quads. Same shape and UVs; the base for the realtime mesh.
  RT       realtime, built from SUBDIV: coplanar faces merged, triangulated, collapse-decimated
           to the lowest triangle count within max deviation (measured against BEFORE).
Only RT goes back to Maya. A part is flagged when it fails, can't stay within the tolerance or
barely reduces; everything else can be approved in one click.

Claude (`import tt_retopo.core as ttr`): items(flagged=True), analyze(id),
process(id, max_dev, subdiv={...}, rt={...}), set_note(id, text), set_report(text).
"""
import contextlib
import datetime
import json
import math
import os
import re
import types

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from . import objio

# Maya object space (Y-up) -> Blender (Z-up), the same conversion the OBJ importer applies.
AXIS = Matrix.Rotation(math.radians(90.0), 4, "X")
ROLES = ("before", "subdiv", "rt")
SUFFIX = {"before": "", "subdiv": "_SUBD", "rt": "_RT"}

SUBDIV_DEFAULTS = {
    "merge_dist_rel": 1e-6,     # weld distance, relative to bounding-box diagonal
    "merge_mm": 0.01,           # ...but at least this many mm: CAD seams are often a few microns apart
    "quad_angle": 40.0,         # degrees; max face/shape angle when joining triangle pairs
    "topology_influence": 0.0,  # 0..2, favors a regular quad flow over the best pairs
    "sharp_angle": 30.0,
}
RT_DEFAULTS = {
    "planar_angle": 1.0,        # degrees; merge coplanar faces before triangulating (0 = off)
    "delimit": ["UV", "MATERIAL"],
    "normals": "angle",         # "angle" | "transfer" (copy from BEFORE) | "keep"
    # how "transfer" matches corners: the BEFORE corner whose face points the same way, so corners on
    # hard edges take the right side (nearest-face interpolation smears across them)
    "normals_mapping": "NEAREST_POLYNOR",
    "sharp_angle": 30.0,
    "hidden": "keep",           # "remove": delete faces that can't be seen from outside the part (pipe bores)
    "hidden_rays": 96,          # directions tried per face side before calling it hidden
    "min_ratio": 0.02,          # lowest collapse ratio tried
    "steps": 6,                 # bisection steps for the collapse ratio
}
LOW_GAIN_PCT = 10.0             # RT reduction below this flags the part...
LOW_GAIN_MIN_TRIS = 1000        # ...unless it is this small anyway (bolts, washers, plates)
SAMPLE_LIMIT = 50_000           # points sampled per direction for deviation

_state = {"job_dir": None}


# ---------------------------------------------------------------- jobs / manifest

# Jobs live next to the scenes, in the pipeline's scene folder: <scene folder>/TT_retopo/<time>_<scene>,
# written there by Maya's export. This .blend is saved in that same scene folder, so it finds them
# without any setting. TT_RETOPO_JOBS overrides this. Same rule as the Maya side.
JOBS_FOLDER = "TT_retopo"
LEGACY_ROOT = os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")), "TT_retopo", "jobs")


def jobs_root():
    """<this .blend's folder>/TT_retopo, or None while the file isn't saved."""
    root = os.environ.get("TT_RETOPO_JOBS")
    if not root and bpy.data.filepath:
        root = os.path.join(os.path.dirname(bpy.data.filepath), JOBS_FOLDER)
    return os.path.normpath(root) if root else None


def _job_roots():
    """Where to look for jobs: this file's scene folder, then the old shared folder (jobs made before
    they moved next to the scenes)."""
    roots = [r for r in (jobs_root(), os.path.normpath(LEGACY_ROOT)) if r and os.path.isdir(r)]
    return list(dict.fromkeys(roots))


def _relocated(jd):
    """A job path that may be stale (the job was moved to its scene folder): where it is now, or None."""
    if jd and os.path.isfile(os.path.join(jd, "manifest.json")):
        return jd
    name = os.path.basename(os.path.normpath(jd or ""))
    for root in _job_roots():
        if name and os.path.isfile(os.path.join(root, name, "manifest.json")):
            return os.path.join(root, name)
    return None


# The Maya scene, the Blender file and the job must be the same asset: their names without folder,
# extension, autosave number and version (aerzen_gr_01_v019.ma, aerzen_gr_01_v002.blend and job
# 20261110_162802_aerzen_gr_01_v019 are all "aerzen_gr_01"). Same rule as the Maya side.
_VERSION_RE = re.compile(r"_v\d+(\..*)?$|\.\d+$", re.IGNORECASE)   # _v002, _v002.test, _v019.0001, .0001
_STAMP_RE = re.compile(r"^\d{8}_\d{6}_")


def asset_name(path_or_name):
    """'X:/.../aerzen_gr_01_v002.blend' -> 'aerzen_gr_01' (lower case)."""
    base = os.path.splitext(os.path.basename(path_or_name or ""))[0]
    return _VERSION_RE.sub("", base).lower()


def job_asset(job_dir):
    """The asset a job folder belongs to: its name without the export time stamp and version."""
    return asset_name(_STAMP_RE.sub("", os.path.basename(os.path.normpath(job_dir))))


def file_asset():
    """This .blend's asset, or None while it isn't saved (then any job may be loaded)."""
    return asset_name(bpy.data.filepath) if bpy.data.filepath else None


def check_job_matches(jd):
    """Refuse a job of another asset than this .blend."""
    mine = file_asset()
    if mine is not None and job_asset(jd) != mine:
        raise RuntimeError("Job %s is for %s, but this file is %s: load a job exported from the %s Maya scene "
                           "(or save this file under the job's name)" % (
                               os.path.basename(os.path.normpath(jd)), job_asset(jd), mine, mine))


def on_file_loaded():
    """After a .blend opens: forget the job of the file open before (it stays in memory otherwise), and
    unload this file's job if it belongs to another asset (e.g. the file was saved under a new name).
    Returns a warning, or None."""
    _state["job_dir"] = None
    _cache["key"] = _cache["data"] = None
    try:
        scene = bpy.context.scene
        jd = scene.get("ttr_job_dir")
    except AttributeError:                      # restricted context while the add-on registers
        return None
    mine = file_asset()
    if jd and (mine is None or job_asset(jd) == mine):
        moved = _relocated(jd)                  # the job was moved next to the scenes since
        if moved and os.path.normpath(moved) != os.path.normpath(jd):
            scene["ttr_job_dir"] = moved
            if hasattr(scene, "ttr_job_path"):
                scene.ttr_job_path = moved
            print("TT_retopo: job %s is now at %s" % (os.path.basename(moved), moved))
        return None
    if not jd:
        return None
    scene.pop("ttr_job_dir", None)
    if hasattr(scene, "ttr_items"):
        scene.ttr_items.clear()
        scene.ttr_job_path = ""
    msg = "TT_retopo: unloaded job %s, it is for %s but this file is %s" % (
        os.path.basename(os.path.normpath(jd)), job_asset(jd), mine)
    print(msg)
    return msg


def latest_job():
    """The newest export of this file's asset: job folders start with their export time
    (YYYYMMDD_HHMMSS), so the folder's own modification time (which every Claude log changes) doesn't
    decide."""
    mine = file_asset()
    jobs = {}
    for root in _job_roots():                   # the scene folder's copy wins over an old one
        for d in os.listdir(root):
            if d not in jobs and os.path.isfile(os.path.join(root, d, "manifest.json")) \
                    and (mine is None or job_asset(d) == mine):
                jobs[d] = os.path.join(root, d)
    if not jobs:
        if mine is None:
            raise RuntimeError("Save this .blend in the Maya scene's folder first: the jobs are in its "
                               "%s folder" % JOBS_FOLDER)
        raise RuntimeError("No TT_retopo job for %s in %s: export it from its Maya scene (saved in this "
                           "folder) first" % (mine, jobs_root()))
    return jobs[max(jobs)]


def job_dir():
    jd = _state["job_dir"] or bpy.context.scene.get("ttr_job_dir")
    if not jd:
        raise RuntimeError("No job loaded: call load_job() first")
    if not os.path.isdir(jd):                   # moved next to the scenes: follow it (the scene's own
        moved = _relocated(jd)                  # copy of the path is fixed when the file is opened)
        if moved:
            _state["job_dir"] = jd = moved
    return jd


def read_manifest():
    """Fresh copy, safe to modify and pass to write_manifest(). Inside deferred(): the shared
    in-memory manifest, written once when the block ends."""
    if _defer["depth"]:
        return _defer["manifest"]
    return _read_manifest_file()


def _read_manifest_file():
    with open(os.path.join(job_dir(), "manifest.json"), "r", encoding="utf-8") as f:
        return json.load(f)


_cache = {"key": None, "data": None}
_defer = {"depth": 0, "manifest": None, "dirty": False}


@contextlib.contextmanager
def deferred():
    """Batch several process()/measure() calls (Ask Claude works in chunks of parts): the manifest
    is read and written once, and the panel list and viewport refresh once, at the end of the block
    instead of after every part."""
    _defer["depth"] += 1
    if _defer["depth"] == 1:
        _defer["manifest"], _defer["dirty"] = _read_manifest_file(), False
    try:
        yield
    finally:
        _defer["depth"] -= 1
        if not _defer["depth"]:
            m, dirty = _defer["manifest"], _defer["dirty"]
            _defer["manifest"] = None
            if dirty:
                write_manifest(m)
            sync_ui()
            if hasattr(bpy.context.scene, "ttr_view"):
                view(bpy.context.scene.ttr_view)


def cached_manifest():
    """Read-only view for lookups and drawing; re-read only when the file changes."""
    if _defer["depth"]:
        return _defer["manifest"]
    path = os.path.join(job_dir(), "manifest.json")
    key = (path, os.path.getmtime(path))
    if _cache["key"] != key:
        _cache["data"], _cache["key"] = read_manifest(), key
    return _cache["data"]


def write_manifest(manifest):
    if _defer["depth"]:
        _defer["manifest"], _defer["dirty"] = manifest, True
        return
    path = os.path.join(job_dir(), "manifest.json")
    text = json.dumps(manifest, indent=1, default=sorted)  # sets (e.g. delimit={"UV"}) become lists
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def _get(manifest, item_id):
    for it in manifest["items"]:
        if it["id"] == item_id:
            return it
    raise KeyError(item_id)


def update_item(item_id, **fields):
    m = read_manifest()
    _get(m, item_id).update(fields)
    write_manifest(m)
    sync_ui()


def items(status=None, flagged=False):
    """Short listing. flagged=True: only parts that need a look (flagged or sent back for redo)."""
    out = []
    for it in cached_manifest()["items"]:
        if status and it["status"] != status:
            continue
        if flagged and it["status"] not in ("flagged", "redo"):
            continue
        st = it.get("stats") or {}
        out.append({"id": it["id"], "name": it["name"], "status": it["status"], "flags": it.get("flags", []),
                    "note": it.get("note", ""), "user_note": it.get("user_note", ""),
                    "tris_before": it["before"]["tris"], "tris_rt": (st.get("rt") or {}).get("tris"),
                    "dev_max": (it.get("deviation") or {}).get("max_src"), "marks": len(it.get("marks", []))})
    return out


def summary():
    m = cached_manifest()
    counts = {}
    tris_b = tris_r = 0
    for it in m["items"]:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
        tris_b += it["before"]["tris"]
        rt = (it.get("stats") or {}).get("rt")
        tris_r += rt["tris"] if rt else it["before"]["tris"]
    return {"parts": len(m["items"]), "status": counts, "tris_before": tris_b, "tris_rt": tris_r,
            "report": m.get("report", "")}


def set_note(item_id, text):
    """Claude's note on a flagged part, shown in the panel."""
    update_item(item_id, note=text)


def set_report(text):
    """Claude's short report for the whole asset."""
    m = read_manifest()
    m["report"] = text
    write_manifest(m)


def set_status(item_id, status, note=None):
    """item_id may also be a list of ids (one manifest write for all of them). Approving clears marks."""
    ids = {item_id} if isinstance(item_id, str) else set(item_id)
    m = read_manifest()
    for it in m["items"]:
        if it["id"] in ids:
            it["status"] = status
            if note is not None:
                it["user_note"] = note
            if status == "approved" and it.pop("marks", None):
                _drop_mark_attr(it["id"])
    write_manifest(m)
    sync_ui()


# ---------------------------------------------------------------- marks: regions the user wants Claude to fix

MARK_ATTR = "ttr_mark"   # int vertex attribute (1 = marked) on SUBDIV/RT; BEFORE is never written to


def mark(obj, note=""):
    """Store the Edit Mode vertex selection of obj (any version of a part) as a region to fix. The
    world-space box goes in the manifest, so it outlives rebuilds; SUBDIV/RT also get MARK_ATTR."""
    item_id, role = obj["ttr_id"], obj["ttr_role"]
    bm = bmesh.from_edit_mesh(obj.data)
    if not any(v.select for v in bm.verts):
        raise RuntimeError("Nothing selected on %s" % obj.name)
    layer = None
    if role != "before":   # before collecting verts: a new layer reallocates them (stale BMVert refs)
        layer = bm.verts.layers.int.get(MARK_ATTR) or bm.verts.layers.int.new(MARK_ATTR)
    sel = [v for v in bm.verts if v.select]
    mw = obj.matrix_world
    pts = np.array([tuple(mw @ v.co) for v in sel])
    if layer is not None:
        for v in sel:
            v[layer] = 1
        bmesh.update_edit_mesh(obj.data)
    # edge/face selections also select their verts; keep what was picked so the note can say "8 faces"
    vm, em, fm = bpy.context.tool_settings.mesh_select_mode
    border = _open_borders(obj, [e for e in bm.edges if e.select and e.is_boundary])
    m = read_manifest()
    marks = _get(m, item_id).setdefault("marks", [])
    step = max(1, -(-len(pts) // MARK_POINTS_MAX))       # thin out very big picks, evenly
    mk = {"note": note.strip(), "role": role, "picked": "faces" if fm else "edges" if em else "verts",
          "verts": len(sel), "edges": sum(e.select for e in bm.edges),
          "faces": sum(f.select for f in bm.faces),
          "min": pts.min(0).round(6).tolist(), "max": pts.max(0).round(6).tolist(),
          "points": pts[::step].round(6).tolist()}
    if border:
        mk["open_border"] = border
    marks.append(mk)
    write_manifest(m)
    sync_ui()
    return len(marks)


def _open_borders(obj, edges):
    """Group picked boundary edges (open mesh borders, i.e. holes) into connected runs:
    [{"edges", "closed" (a full loop), "center", "size"}] in world space, biggest first."""
    left, runs = set(edges), []
    mw = obj.matrix_world
    while left:
        stack = [left.pop()]
        run = list(stack)
        while stack:
            e = stack.pop()
            for v in e.verts:
                for n in v.link_edges:
                    if n in left:
                        left.discard(n)
                        stack.append(n)
                        run.append(n)
        verts = {v for e in run for v in e.verts}
        pts = np.array([tuple(mw @ v.co) for v in verts])
        closed = all(sum(1 for e in v.link_edges if e in run) == 2 for v in verts)
        runs.append({"edges": len(run), "closed": closed, "center": pts.mean(0).round(6).tolist(),
                     "size": (pts.max(0) - pts.min(0)).round(6).tolist()})
    return sorted(runs, key=lambda r: -r["edges"])


MARK_POINTS_MAX = 4000   # picked vertex positions stored per mark (more get thinned out evenly)


def marks(item_id):
    """The part's marks: note, role it was drawn on, what was picked, world-space min/max corners
    (the extent only; the spot itself is the picked vertices, see mark_verts) and open_border. The
    stored vertex positions are left out to keep this small."""
    return [{k: v for k, v in mk.items() if k != "points"} | {"points": len(mk.get("points") or [])}
            for mk in _get(cached_manifest(), item_id).get("marks", [])]


def mark_verts(item_id, role="rt", pad=0.02):
    """Vertex indices of the part's `role` object at its marked spots (see marked_mask)."""
    obj = _mesh_object(item_id, role)
    if obj is None:
        return []
    return np.flatnonzero(marked_mask(obj, pad)[1]).tolist()


def _mark_radius(obj, points, item):
    """How near a vertex must be to a picked one to count as marked on any version of the part: covers
    the gaps between picked vertices (their typical spacing, so a mark drawn on a coarse Realtime still
    covers the dense Before) and how far rebuilds move the surface (2 x Max dev), but stays small
    against the part, so scattered picks don't swallow what lies between them."""
    tree = KDTree(len(points))
    for i, p in enumerate(points):
        tree.insert(p, i)
    tree.balance()
    gaps = [tree.find_n(p, 2)[1][2] for p in points] if len(points) > 1 else [0.0]
    max_dev = ((item.get("params") or {}).get("max_dev") or 0.0) * cached_manifest()["source"]["to_meters"]
    r = max(0.75 * float(np.median(gaps)), 2.0 * max_dev, 1e-4)
    return tree, min(r, 0.02 * max(_diag(obj.data), 1e-6))


def marked_mask(obj, pad=0.02):
    """(world coords, bool per vertex) for mark_verts and the viewport overlay: vertices flagged with
    MARK_ATTR on this mesh, and vertices near the picked ones of each mark (marks from before picked
    positions were stored: inside the mark's box grown by pad x its diagonal). Reads obj.data as is,
    so in Edit Mode it shows the mesh as it was when Edit Mode started."""
    me = obj.data
    co = _coords(me) @ np.array(obj.matrix_world.to_3x3()).T + np.array(obj.matrix_world.translation)
    hit = np.zeros(len(co), bool)
    item = _get(cached_manifest(), obj["ttr_id"])
    full = item.get("marks", [])
    attr = me.attributes.get(MARK_ATTR)
    if full and attr and attr.domain == "POINT" and len(attr.data) == len(co):
        vals = np.empty(len(co), np.int32)
        attr.data.foreach_get("value", vals)
        hit |= vals > 0
    for mk in full:
        lo, hi = np.array(mk["min"]), np.array(mk["max"])
        if not mk.get("points"):
            g = max(np.linalg.norm(hi - lo) * pad, 1e-6)
            hit |= np.all((co >= lo - g) & (co <= hi + g), axis=1)
            continue
        tree, r = _mark_radius(obj, mk["points"], item)
        near = np.all((co >= lo - r) & (co <= hi + r), axis=1)   # only test vertices near the extent
        for i in np.flatnonzero(near & ~hit):
            if tree.find(co[i])[2] <= r:
                hit[i] = True
    return co, hit


def clear_stale_mark_layers():
    """Drop MARK_ATTR from meshes of parts that have no marks any more (left by marks cleared while a
    copy was away, e.g. with Claude), so old spots don't come back with the next mark. Returns names."""
    m = cached_manifest()
    marked = {it["id"] for it in m["items"] if it.get("marks")}
    done = []
    for o in bpy.data.objects:
        if o.type == "MESH" and o.get("ttr_id") and o.get("ttr_id") not in marked and o.mode != "EDIT" \
                and o.data.attributes.get(MARK_ATTR) is not None:
            o.data.attributes.remove(o.data.attributes[MARK_ATTR])
            done.append(o.name)
    return done


def _drop_mark_attr(item_id):
    for role in ("subdiv", "rt"):
        obj = find_object(item_id, role)
        if obj is None:
            continue
        if obj.mode == "EDIT":
            bm = bmesh.from_edit_mesh(obj.data)
            layer = bm.verts.layers.int.get(MARK_ATTR)
            if layer:
                bm.verts.layers.int.remove(layer)
                bmesh.update_edit_mesh(obj.data)
        elif obj.data.attributes.get(MARK_ATTR):
            obj.data.attributes.remove(obj.data.attributes[MARK_ATTR])


def clear_marks(item_id):
    m = read_manifest()
    _get(m, item_id).pop("marks", None)
    write_manifest(m)
    _drop_mark_attr(item_id)
    sync_ui()


def delete_mark(item_id, index):
    """Remove one mark. The shared MARK_ATTR vertex flag can't tell marks apart, so it's dropped; the
    marks left still show and reach Claude through their stored picked points."""
    m = read_manifest()
    it = _get(m, item_id)
    marks = it.get("marks") or []
    if not 0 <= index < len(marks):
        raise RuntimeError("That mark is gone already")
    del marks[index]
    if not marks:
        it.pop("marks", None)
    write_manifest(m)
    _drop_mark_attr(item_id)
    sync_ui()
    redraw()
    return len(marks)


def rename_mark(item_id, index, note):
    """Change one mark's note (what Claude reads as the problem at that spot)."""
    m = read_manifest()
    marks = _get(m, item_id).get("marks") or []
    if not 0 <= index < len(marks):
        raise RuntimeError("That mark is gone already")
    marks[index]["note"] = note.strip()
    write_manifest(m)
    sync_ui()


def approve_unflagged():
    m = read_manifest()
    n = 0
    for it in m["items"]:
        if it["status"] == "done":
            it["status"] = "approved"
            n += 1
    write_manifest(m)
    sync_ui()
    return n


# ---------------------------------------------------------------- scene objects

def _collection(role):
    job_id = cached_manifest()["job_id"]
    root = bpy.data.collections.get("TT_retopo")
    if root is None:
        root = bpy.data.collections.new("TT_retopo")
        bpy.context.scene.collection.children.link(root)
    name = "TTR_%s_%s" % (job_id, role.upper())
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        root.children.link(col)
    return col


def _group_collection(role, dag_path):
    """Collection mirroring the Maya groups above a part, nested inside the role's collection.
    Groups are matched by their Maya path (stored on the collection), so renames by Blender don't matter."""
    parent = _collection(role)
    groups = dag_path.strip("|").split("|")[:-1]
    for i, name in enumerate(groups):
        path = "|".join(groups[:i + 1])
        col = next((c for c in parent.children if c.get("ttr_path") == path), None)
        if col is None:
            col = bpy.data.collections.new(name + SUFFIX.get(role, ""))
            col["ttr_path"] = path
            parent.children.link(col)
            lc = _layer_collection(col)
            if lc:
                lc.hide_viewport = False    # Blender hides a child created under a hidden version
        parent = col
    return parent


def _place(obj, role, dag_path):
    """Move obj into its group collection (and out of any other)."""
    col = _group_collection(role, dag_path)
    if obj.name not in col.objects:
        col.objects.link(obj)
    for c in list(obj.users_collection):
        if c != col:
            c.objects.unlink(obj)


def organize():
    """Put every part of the job (all versions) into collections that mirror its Maya hierarchy."""
    paths = {it["id"]: it["dag_path"] for it in cached_manifest()["items"]}
    for (item_id, role), obj in _objects_by_key().items():
        if item_id in paths:
            _place(obj, role, paths[item_id])


def clear_scene():
    """Start fresh: delete every TT_retopo part (all jobs, all versions), its meshes and the TT_retopo
    collections, and unload the job. Job folders and manifests on disk are not touched."""
    objs = [o for o in bpy.data.objects if "ttr_job" in o]
    meshes = {o.data for o in objs if o.type == "MESH"}
    for o in objs:
        bpy.data.objects.remove(o)
    for me in meshes:
        if me.users == 0:
            bpy.data.meshes.remove(me)
    root = bpy.data.collections.get("TT_retopo")
    cols = list(root.children_recursive) + [root] if root else []
    for c in cols:
        bpy.data.collections.remove(c)
    _state["job_dir"] = None
    _cache["key"] = _cache["data"] = None
    scene = bpy.context.scene
    scene.pop("ttr_job_dir", None)
    if hasattr(scene, "ttr_items"):
        scene.ttr_items.clear()
        scene.ttr_job_path = ""
    return len(objs), len(cols)


def _layer_collection(col, lc=None):
    lc = lc or bpy.context.view_layer.layer_collection
    if lc.collection == col:
        return lc
    for child in lc.children:
        found = _layer_collection(col, child)
        if found:
            return found
    return None


def _objects_by_key():
    job_id = cached_manifest()["job_id"]
    return {(o["ttr_id"], o["ttr_role"]): o for o in bpy.data.objects if o.get("ttr_job") == job_id}


def find_object(item_id, role):
    return _objects_by_key().get((item_id, role))


def _mesh_object(item_id, role):
    """Object whose mesh arrays can be read. In Edit Mode they are empty or stale (UVs read as 0 entries)."""
    obj = find_object(item_id, role)
    if obj is not None and obj.mode == "EDIT":
        raise RuntimeError("%s is in Edit Mode: switch to Object Mode first" % obj.name)
    return obj


_ROLE_NAME = re.compile(r"^(?P<base>.+?)(?P<suffix>_SUBD|_RT)(?:_CLAUDE)?(?:\.\d{3})?$")


def _name_target(o):
    """(Before object, role) that o's name points at ("<before name>_RT" / "_SUBD"), or (None, None)."""
    mt = _ROLE_NAME.match(o.name)
    before = bpy.data.objects.get(mt.group("base")) if mt else None
    if before is None or before.get("ttr_role") != "before":
        return None, None
    return before, {"_RT": "rt", "_SUBD": "subdiv"}[mt.group("suffix")]


def needs_retag(o):
    """o is a mesh without TT_retopo tags, or its tags name another part or version than its name does
    (e.g. a tagged part duplicated and renamed to another part)."""
    if o.type != "MESH" or o.get("ttr_role") == "before":
        return False
    if not o.get("ttr_id"):
        return True
    before, role = _name_target(o)
    return before is not None and (o.get("ttr_id"), o.get("ttr_role")) != (before["ttr_id"], role)


def retag(objs):
    """Tag meshes from their names: "<before name>_RT" (or _SUBD, also with _CLAUDE or a .001 ending)
    becomes that Before's Realtime (Subdiv). Covers meshes that lost their tags and ones whose tags
    point at another part (a duplicate renamed to a different part). Skipped when the part named
    already has another tagged object in that role. Realtime parts are re-measured.
    Returns ([(object, id, role)], [(object, reason)])."""
    done, skipped = [], []
    for o in objs:
        if not needs_retag(o):
            continue
        before, role = _name_target(o)
        if before is None:
            skipped.append((o.name, "no Before named like it"))
            continue
        item_id = before["ttr_id"]
        others = [x for x in bpy.data.objects
                  if x is not o and x.get("ttr_id") == item_id and x.get("ttr_role") == role]
        if others:
            skipped.append((o.name, "%s already has a %s (%s)" % (
                before.name, "Realtime" if role == "rt" else "Subdiv", others[0].name)))
            continue
        if o.get("ttr_id") not in (None, item_id) and o.mode != "EDIT":
            # a copy of another part: give it its own mesh, without that part's per-mesh data
            if o.data.users > 1:
                o.data = o.data.copy()
            me = o.data
            for key in (SKIP_PROP, "ttr_heat_limit"):
                if key in me:
                    del me[key]
            for name in (HEAT_ATTR, MARK_ATTR):
                if me.attributes.get(name) is not None:
                    me.attributes.remove(me.attributes[name])
        o["ttr_job"], o["ttr_id"], o["ttr_role"] = before["ttr_job"], item_id, role
        _dup_cache["key"] = None
        done.append((o.name, item_id, role))
        if role == "rt" and o.mode != "EDIT":
            try:
                measure(item_id)
            except RuntimeError:
                pass
    sync_ui()
    return done, skipped


_dup_cache = {"key": None, "groups": []}


def duplicate_roles():
    """Parts with more than one object in the same role, e.g. after P > Separate on a Realtime: only one of
    them would go to Maya, the rest silently dropped. [(item_id, role, keeper, [extras])], keeper being the
    object named exactly "<Before name>_RT"/"_SUBD" if there is one. Cached on object count + manifest."""
    try:
        m = cached_manifest()
    except (RuntimeError, OSError, KeyError):
        return []
    key = (len(bpy.data.objects), m["job_id"])
    if _dup_cache["key"] == key and all(bpy.data.objects.get(n) for g in _dup_cache["groups"]
                                        for n in [g[2]] + g[3]):   # renamed since: look again
        return _dup_cache["groups"]
    seen = {}
    job = m["job_id"]
    for o in bpy.data.objects:
        if o.get("ttr_job") == job:
            role = o.get("ttr_role")
            if role == "subdiv" or role == "rt":
                seen.setdefault((o["ttr_id"], role), []).append(o)
    groups = []
    for (item_id, role), objs in sorted(seen.items()):
        if len(objs) < 2:
            continue
        objs = [o for o in objs if not needs_retag(o)]   # a copy renamed to another part is Retag's business
        if len(objs) < 2:
            continue
        before = find_object(item_id, "before")
        want = before.name + ("_RT" if role == "rt" else "_SUBD") if before else None
        objs.sort(key=lambda o: (o.name != want, len(o.name), o.name))
        groups.append((item_id, role, objs[0].name, [o.name for o in objs[1:]]))
    _dup_cache.update(key=key, groups=groups)
    return groups


def join_duplicates(groups=None):
    """Join every extra object of a part's role back into the keeper (P > Separate undone), so the part goes
    to Maya whole. Realtime parts are re-measured. Returns ([joined keeper names], [(name, reason)])."""
    done, skipped = [], []
    for item_id, role, keep, extras in (groups if groups is not None else duplicate_roles()):
        objs = [bpy.data.objects.get(n) for n in [keep] + extras]
        if any(o is None for o in objs):
            continue
        busy = [o.name for o in objs if o.mode != "OBJECT"]
        if busy:
            skipped.append((keep, "%s is in Edit Mode: switch to Object Mode first" % busy[0]))
            continue
        k = objs[0]
        if k.data.users > 1:
            k.data = k.data.copy()
        with bpy.context.temp_override(active_object=k, object=k, selected_objects=objs,
                                       selected_editable_objects=objs):
            bpy.ops.object.join()
        done.append(k.name)
        if role == "rt":
            try:
                measure(item_id)
            except RuntimeError:
                pass
    _dup_cache["key"] = None
    sync_ui()
    return done, skipped


def _maya_matrix(wm, to_meters):
    """Maya world matrix (row-major, translation in last row) -> Blender matrix_world."""
    w = Matrix([wm[0:4], wm[4:8], wm[8:12], wm[12:16]]).transposed()
    cs = AXIS @ Matrix.Scale(to_meters, 4)
    return cs @ w @ cs.inverted()


def load_job(path=None):
    """Load a job (default: newest) and import the BEFORE parts not yet in this file, in one go."""
    jd = os.path.normpath(path or latest_job())
    check_job_matches(jd)
    _state["job_dir"] = jd
    bpy.context.scene["ttr_job_dir"] = jd
    m = read_manifest()
    if m.get("version", 1) < 2:
        raise RuntimeError("This job comes from an older TT_retopo: export it again from Maya")
    drop_removed()                  # parts taken out of the job since (e.g. in Maya)
    present = _objects_by_key()
    todo = {it["id"]: it for it in m["items"]
            if it["status"] != "discarded" and (it["id"], "before") not in present}
    s = m["source"]["to_meters"]
    # the first export's OBJ, plus one per "Add Selected to Current Job" from Maya
    for rel in sorted({it["before"]["file"] for it in todo.values()}):
        existing = set(bpy.data.objects)
        bpy.ops.wm.obj_import(filepath=os.path.join(jd, rel), global_scale=s,
                              forward_axis="NEGATIVE_Z", up_axis="Y", use_split_objects=True,
                              use_split_groups=False, validate_meshes=True)
        for o in [o for o in bpy.data.objects if o not in existing]:
            it = todo.get(o.name.split(".")[0])
            if it is None or o.type != "MESH":
                me = o.data
                bpy.data.objects.remove(o)
                if me is not None and me.users == 0:
                    bpy.data.meshes.remove(me)
                continue
            o.data.transform(o.matrix_basis)            # bake importer axis/scale into the vertices
            o.matrix_basis = Matrix.Identity(4)
            o.name = o.data.name = it["name"]
            o["ttr_job"], o["ttr_id"], o["ttr_role"] = m["job_id"], it["id"], "before"
            o.matrix_world = _maya_matrix(it["world_matrix"], s)
    organize()                      # also sorts parts loaded before the hierarchy was mirrored
    reset_missing()
    clear_stale_mark_layers()
    sync_ui()
    if hasattr(bpy.context.scene, "ttr_view"):
        view(bpy.context.scene.ttr_view)
    return {"job_dir": jd, "job_id": m["job_id"], "imported": len(todo), "parts": len(m["items"])}


def reset_missing():
    """Parts the manifest calls processed but whose Subdiv or Realtime isn't in this .blend (built in a
    session that wasn't saved) go back to pending, keeping their settings, so Process rebuilds them."""
    m = read_manifest()
    present = _objects_by_key()
    n = 0
    for it in m["items"]:
        if it["status"] in ("done", "flagged", "approved") and not all(
                (it["id"], role) in present for role in ("before", "subdiv", "rt")):
            it.update(status="pending", flags=[], stats={}, deviation=None)
            n += 1
    if n:
        write_manifest(m)
    return n


# ---------------------------------------------------------------- measurements

def _coords(me):
    co = np.empty(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    return co.reshape(-1, 3)


def _diag(me):
    co = _coords(me)
    return float(np.linalg.norm(co.max(0) - co.min(0))) if len(co) else 0.0


def _tris(me):
    totals = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_total", totals)
    return int((totals - 2).sum())


def gpu_vertex_count(me):
    """Vertices after splitting at UV seams and hard normals: what three.js actually uploads."""
    n = len(me.loops)
    if not n:
        return 0
    lv = np.empty(n, np.int32)
    me.loops.foreach_get("vertex_index", lv)
    nrm = np.empty(n * 3, np.float32)
    me.corner_normals.foreach_get("vector", nrm)
    cols = [lv[:, None].astype(np.float64), np.round(nrm.reshape(-1, 3), 4)]
    if me.uv_layers.active:
        uv = np.empty(n * 2, np.float32)
        me.uv_layers.active.data.foreach_get("uv", uv)
        cols.append(np.round(uv.reshape(-1, 2), 5))
    return int(len(np.unique(np.hstack(cols), axis=0)))


_live = {}


def live_stats(item_id):
    """{role: stats} from each version's mesh as it is now (hand edits included), for the panel. Cached
    per mesh until its counts or modifiers change; a mesh in Edit Mode keeps its last numbers. The
    Realtime counts its modifiers (Smooth by Angle splits GPU verts), like measure() and Send to Maya."""
    out = {}
    for role in ROLES:
        obj = find_object(item_id, role)
        if obj is None or obj.type != "MESH":
            continue
        me = obj.data
        key = (me.as_pointer(), len(me.vertices), len(me.polygons), len(me.loops),
               tuple(m.type for m in obj.modifiers if m.show_viewport) if role == "rt" else ())
        hit = _live.get((item_id, role))
        if obj.mode == "EDIT":
            if hit:
                out[role] = hit[1]
            continue
        if hit is None or hit[0] != key:
            src = obj
            if role == "rt" and key[4]:
                src = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
            hit = (key, mesh_stats(src))
            _live[(item_id, role)] = hit
        out[role] = hit[1]
    return out


def store_stats(item_id, role):
    """Write a version's current mesh stats into the manifest (after it was edited)."""
    obj = find_object(item_id, role)
    if obj is None or obj.mode == "EDIT":
        return
    m = read_manifest()
    it = _get(m, item_id)
    it.setdefault("stats", {})[role] = mesh_stats(obj)
    write_manifest(m)


def mesh_stats(obj):
    me = obj.data
    totals = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_total", totals)
    return {"verts": len(me.vertices), "faces": len(me.polygons), "tris": int((totals - 2).sum()),
            "quads_pct": round(float((totals == 4).mean()) * 100, 1) if len(totals) else 0.0,
            "gpu_verts": gpu_vertex_count(me)}


def _bvh(me):
    me.calc_loop_triangles()
    tri = np.empty(len(me.loop_triangles) * 3, np.int32)
    me.loop_triangles.foreach_get("vertices", tri)
    return BVHTree.FromPolygons(_coords(me).tolist(), tri.reshape(-1, 3).tolist(), all_triangles=True)


def _sample(points):
    if len(points) > SAMPLE_LIMIT:
        points = points[np.random.default_rng(0).choice(len(points), SAMPLE_LIMIT, replace=False)]
    return points.tolist()


def _sphere(n):
    """n directions spread evenly over the unit sphere (Fibonacci lattice)."""
    i = np.arange(n)
    z = 1 - 2 * (i + 0.5) / n
    r = np.sqrt(1 - z * z)
    a = math.pi * (3 - math.sqrt(5)) * i
    return [Vector(v) for v in np.stack([r * np.cos(a), r * np.sin(a), z], 1).tolist()]


def hidden_faces(me, rays=RT_DEFAULTS["hidden_rays"]):
    """Bool per face: True when no ray from either side of it gets out of the mesh, so it can't be
    seen from outside the part (pipe bores, faces buried between touching pieces). Both sides are
    tried, so flipped CAD normals don't matter. Near an open pipe end the bore stays visible."""
    bvh = _bvh(me)
    eps = max(_diag(me) * 1e-6, 1e-7)
    dirs = _sphere(rays)
    hidden = np.ones(len(me.polygons), bool)
    for p in me.polygons:
        c, n = p.center, p.normal
        for d in [n, -n] + dirs:
            cos = d.dot(n)
            if abs(cos) < 0.05:            # grazing: would hit the face's own neighbors
                continue
            if bvh.ray_cast(c + n * (eps if cos > 0 else -eps), d)[0] is None:
                hidden[p.index] = False
                break
    return hidden


_hidden_cache = {}   # BEFORE hidden faces, for analyze(); BEFORE never changes
SKIP_PROP = "ttr_skip"   # on the RT mesh: BEFORE vertex indices that deviation ignores


def _before_hidden(item_id, rays):
    me = _mesh_object(item_id, "before").data
    key = (me.name, len(me.polygons), rays)
    if key not in _hidden_cache:
        _hidden_cache[key] = hidden_faces(me, rays)
    return _hidden_cache[key]


def _cut_hidden(item_id, obj, rays):
    """Delete the hidden faces of a finished RT mesh. BEFORE vertices whose nearest RT point was on a
    deleted face are recorded on the mesh: deviation doesn't ask RT to come near them any more.
    Matching BEFORE to RT keeps both in agreement near open pipe ends, where they can be judged
    differently."""
    me = obj.data
    cut = hidden_faces(me, rays)
    bvh = _bvh(me)                         # indexed by loop triangle
    tri_poly = np.empty(len(me.loop_triangles), np.int32)
    me.loop_triangles.foreach_get("polygon_index", tri_poly)
    co = _coords(_mesh_object(item_id, "before").data).tolist()
    skip = np.array([cut[tri_poly[bvh.find_nearest(p)[2]]] for p in co], bool)
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.faces.ensure_lookup_table()
    bmesh.ops.delete(bm, geom=[bm.faces[i] for i in np.flatnonzero(cut)], context="FACES")
    bm.to_mesh(me)
    bm.free()
    me[SKIP_PROP] = np.flatnonzero(skip).tolist()
    return skip


def _skip_hidden(item_id):
    """BEFORE vertices that deviation ignores: those under the hidden faces RT removed, if any."""
    rt, before = _mesh_object(item_id, "rt"), _mesh_object(item_id, "before")
    if rt is None or before is None or SKIP_PROP not in rt.data:
        return None
    skip = np.zeros(len(before.data.vertices), bool)
    skip[np.array(rt.data[SKIP_PROP], np.int64)] = True
    return skip


class Reference:
    """BVH and sample points of the BEFORE mesh, built once per part and reused for every pass.
    Vertices in `skip` (under removed hidden faces) aren't sampled."""

    def __init__(self, before, skip=None):
        self.bvh = _bvh(before.data)
        points = _coords(before.data)
        self.points = _sample(points if skip is None else points[~skip])
        self.diag = _diag(before.data) or 1.0

    def deviation(self, obj, to_meters):
        """Symmetric surface deviation in source units and % of the part's size."""
        to_ref = [self.bvh.find_nearest(p)[3] for p in _sample(_coords(obj.data))]
        bvh = _bvh(obj.data)
        from_ref = [bvh.find_nearest(p)[3] for p in self.points]
        d = np.array([x for x in to_ref + from_ref if x is not None], np.float64)
        unit = 1.0 / to_meters
        return {"max_src": round(float(d.max()) * unit, 5), "mean_src": round(float(d.mean()) * unit, 6),
                "max_pct_diag": round(float(d.max()) / self.diag * 100, 4)}


def analyze(item_id):
    """Topology report on the BEFORE mesh, to choose parameters for a flagged part."""
    obj = _mesh_object(item_id, "before")
    me = obj.data
    diag = _diag(me)
    bm = bmesh.new()
    bm.from_mesh(me)
    edges = bm.edges
    manifold = [e for e in edges if e.is_manifold]
    angles = np.fromiter((e.calc_face_angle(0.0) for e in manifold), np.float64, len(manifold))
    doubles = bmesh.ops.find_doubles(bm, verts=bm.verts, dist=diag * SUBDIV_DEFAULTS["merge_dist_rel"])["targetmap"]
    report = {
        "name": obj.name,
        "stats": mesh_stats(obj),
        "size_src": round(diag / cached_manifest()["source"]["to_meters"], 3),
        "unit": cached_manifest()["source"]["linear_unit"],
        "boundary_edges": sum(1 for e in edges if e.is_boundary),
        "non_manifold_edges": sum(1 for e in edges if not e.is_manifold and not e.is_boundary),
        "loose_verts": sum(1 for v in bm.verts if not v.link_edges),
        "duplicate_verts": len(doubles),
        "degenerate_faces": sum(1 for f in bm.faces if f.calc_area() <= (diag * 1e-9) ** 2),
        "coplanar_edge_pct": {"<1deg": _pct(angles < math.radians(1)), "<5deg": _pct(angles < math.radians(5))},
        "sharp_edge_pct_30deg": _pct(angles > math.radians(30)),
        "hidden_face_pct": _pct(_before_hidden(item_id, RT_DEFAULTS["hidden_rays"])),
    }
    bm.free()
    return report


def _pct(mask):
    return round(float(mask.mean()) * 100, 2) if len(mask) else 0.0


# ---------------------------------------------------------------- stages

def _apply_modifier(obj, mod_type, **props):
    mod = obj.modifiers.new("ttr_tmp", mod_type)
    for k, v in props.items():
        setattr(mod, k, v)
    dg = bpy.context.evaluated_depsgraph_get()
    new = bpy.data.meshes.new_from_object(obj.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    obj.modifiers.remove(mod)
    old = obj.data
    obj.data = new
    new.name = old.name
    bpy.data.meshes.remove(old)


def _clear_custom_normals(me):
    if me.has_custom_normals:
        attr = me.attributes.get("custom_normal")
        if attr is not None:
            me.attributes.remove(attr)


def _replace(item_id, role, src):
    """New object for `role` with a copy of src's mesh, replacing any previous one."""
    old = _mesh_object(item_id, role)
    if old:
        me = old.data
        bpy.data.objects.remove(old)
        bpy.data.meshes.remove(me)
    before = find_object(item_id, "before")
    me = src.data.copy()
    # the new object gets BEFORE's transform: keep the copy where src is in the world, even when
    # src was moved, rotated or mirrored as an object (e.g. a hand-placed Subdiv)
    rel = before.matrix_world.inverted() @ src.matrix_world
    if rel != Matrix.Identity(4):
        me.transform(rel)
        if rel.determinant() < 0:
            me.flip_normals()
    obj = bpy.data.objects.new(before.name + SUFFIX[role], me)
    me.name = obj.name
    _place(obj, role, _get(cached_manifest(), item_id)["dag_path"])
    obj.matrix_world = before.matrix_world.copy()
    obj["ttr_job"], obj["ttr_id"], obj["ttr_role"] = before["ttr_job"], item_id, role
    lc = _layer_collection(_collection(role))
    if lc and lc.hide_viewport:
        lc.hide_viewport = False       # the depsgraph must evaluate it for modifier passes
    return obj


def _shade(me, sharp_angle):
    me.shade_smooth()
    me.set_sharp_from_angle(angle=math.radians(sharp_angle))


def build_subdiv(item_id, **params):
    """Clean-quad version of BEFORE: weld, remove degenerate/loose geometry, join triangle pairs."""
    p = dict(SUBDIV_DEFAULTS, **params)
    obj = _replace(item_id, "subdiv", _mesh_object(item_id, "before"))
    me = obj.data
    _clear_custom_normals(me)
    dist = max(p["merge_dist_rel"] * _diag(me), p["merge_mm"] / 1000.0)   # mesh units are meters
    bm = bmesh.new()
    bm.from_mesh(me)
    if dist > 0:
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
        bmesh.ops.dissolve_degenerate(bm, dist=dist, edges=bm.edges)
        loose_e = [e for e in bm.edges if not e.link_faces]
        if loose_e:
            bmesh.ops.delete(bm, geom=loose_e, context="EDGES")
        loose_v = [v for v in bm.verts if not v.link_edges]
        if loose_v:
            bmesh.ops.delete(bm, geom=loose_v, context="VERTS")
    a = math.radians(p["quad_angle"])
    bmesh.ops.join_triangles(bm, faces=bm.faces[:], cmp_seam=True, cmp_uvs=True, cmp_materials=True,
                             angle_face_threshold=a, angle_shape_threshold=a,
                             topology_influence=p["topology_influence"])
    bm.to_mesh(me)
    bm.free()
    _shade(me, p["sharp_angle"])
    return obj, p


def _rt_pass(item_id, ratio, p):
    obj = _replace(item_id, "rt", _mesh_object(item_id, "subdiv"))
    me = obj.data
    bm = bmesh.new()
    bm.from_mesh(me)
    if p["planar_angle"] > 0:
        bmesh.ops.dissolve_limit(bm, angle_limit=math.radians(p["planar_angle"]), use_dissolve_boundaries=False,
                                 verts=bm.verts[:], edges=bm.edges[:], delimit=set(p["delimit"]))
    bmesh.ops.triangulate(bm, faces=bm.faces[:], quad_method="BEAUTY", ngon_method="BEAUTY")
    bm.to_mesh(me)
    bm.free()
    if ratio < 1.0:
        _apply_modifier(obj, "DECIMATE", decimate_type="COLLAPSE", ratio=ratio, use_collapse_triangulate=True)
    _apply_normals(item_id, obj, p)
    return obj


def _apply_normals(item_id, obj, p):
    me = obj.data
    if p["normals"] == "angle":
        _clear_custom_normals(me)
        _shade(me, p["sharp_angle"])
    elif p["normals"] == "transfer":
        _clear_custom_normals(me)
        me.shade_smooth()
        _apply_modifier(obj, "DATA_TRANSFER", object=find_object(item_id, "before"), use_object_transform=False,
                        use_loop_data=True, data_types_loops={"CUSTOM_NORMAL"}, loop_mapping=p["normals_mapping"])
    elif p["normals"] != "keep":
        raise ValueError('rt normals must be "angle", "transfer" or "keep", not %r' % p["normals"])


def set_normals(item_id, normals, **params):
    """Redo only the normals of the part's current RT (geometry, deviation and status stay), e.g.
    set_normals(id, "transfer") or set_normals(id, "angle", sharp_angle=40). Recorded in the part's
    settings, so a later Redo Realtime gives the same normals."""
    obj = _mesh_object(item_id, "rt")
    if obj is None:
        raise RuntimeError("no Realtime yet: process the part first")
    m = read_manifest()
    it = _get(m, item_id)
    rt = it.setdefault("params", {}).setdefault("rt", {})
    rt.update(params, normals=normals)
    _apply_normals(item_id, obj, dict(RT_DEFAULTS, **rt))
    stats = it.setdefault("stats", {})
    stats["rt"] = dict(stats.get("rt") or {}, **mesh_stats(obj))   # GPU verts change with the normals
    write_manifest(m)
    sync_ui()
    return stats["rt"]


SMOOTH_ANGLE = 25.0   # degrees, Smooth by Angle modifier that Ask Claude leaves on its parts


def smooth_by_angle(item_id, angle=SMOOTH_ANGLE):
    """Clear the RT's custom normals and give it a Smooth by Angle modifier (Shade Auto Smooth) at
    `angle`. The modifier is applied when the part is sent to Maya. Recorded as normals="angle"."""
    obj = _mesh_object(item_id, "rt")
    if obj is None:
        return False
    _clear_custom_normals(obj.data)
    with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj],
                                   selected_editable_objects=[obj]):
        bpy.ops.object.shade_auto_smooth(use_auto_smooth=True, angle=math.radians(angle))  # reuses its modifier
    m = read_manifest()
    it = _get(m, item_id)
    it.setdefault("params", {}).setdefault("rt", {}).update(normals="angle", sharp_angle=angle)
    stats = it.setdefault("stats", {})
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    stats["rt"] = dict(stats.get("rt") or {}, gpu_verts=gpu_vertex_count(ev.data))   # with the modifier
    write_manifest(m)
    sync_ui()
    return True


def measure(item_id):
    """Re-measure the part's current RT after hand edits, without rebuilding it: stats, deviation
    from BEFORE and flags. The part goes back to done/flagged, since what Maya has is now older."""
    obj = _mesh_object(item_id, "rt")
    if obj is None:
        raise RuntimeError("no Realtime yet: process the part first")
    m = read_manifest()
    it = _get(m, item_id)
    dev = Reference(find_object(item_id, "before"), _skip_hidden(item_id)).deviation(obj, m["source"]["to_meters"])
    stats = it.setdefault("stats", {})
    stats["rt"] = mesh_stats(obj)
    stats["rt"]["reduction_pct"] = round(100 - stats["rt"]["tris"] / max(1, it["before"]["tris"]) * 100, 1)
    max_dev = (it.get("params") or {}).get("max_dev") or bpy.context.scene.ttr_tolerance
    it["flags"] = _flags(stats, dev, max_dev)
    it.update(deviation=dev, status="flagged" if it["flags"] else "done")
    write_manifest(m)
    sync_ui()
    return {"id": item_id, "status": it["status"], "flags": it["flags"], "rt": stats["rt"], "deviation": dev}


def build_rt(item_id, max_dev, **params):
    """Realtime version from SUBDIV: the lowest collapse ratio whose deviation from BEFORE stays
    within max_dev (source units). Returns (obj, params, deviation, ratio, within_tolerance)."""
    p = dict(RT_DEFAULTS, **params)
    s = cached_manifest()["source"]["to_meters"]
    if p["hidden"] not in ("keep", "remove"):
        raise ValueError('rt hidden must be "keep" or "remove", not %r' % p["hidden"])
    before = find_object(item_id, "before")
    ref = Reference(before)
    obj = _rt_pass(item_id, 1.0, p)
    best, best_dev = 1.0, ref.deviation(obj, s)
    ok = best_dev["max_src"] <= max_dev
    # Subdiv already further than max_dev from BEFORE: it was rebuilt on purpose (by hand or by
    # Claude), so it is the shape to keep. Reduce as far as staying within max_dev of the Subdiv.
    guide = ref if ok else _subdiv_reference(item_id)
    lo, hi = p["min_ratio"], 1.0
    for _ in range(p["steps"]):
        mid = (lo + hi) / 2
        o = _rt_pass(item_id, mid, p)
        if guide.deviation(o, s)["max_src"] <= max_dev:
            best, hi = mid, mid
        else:
            lo = mid
    obj = _rt_pass(item_id, best, p)       # the last pass is what stays in the scene
    hidden = _cut_hidden(item_id, obj, p["hidden_rays"]) if p["hidden"] == "remove" else None
    # after decimating: the closed mesh decimates further than one with the bore cut open
    best_dev = Reference(before, hidden).deviation(obj, s)    # always reported against BEFORE
    if not ok:
        best_dev["subdiv_ref"] = True
    return obj, p, best_dev, round(best, 4), ok


def _subdiv_reference(item_id):
    """Reference on the part's Subdiv, in BEFORE's object space like every RT pass."""
    sub, before = _mesh_object(item_id, "subdiv"), find_object(item_id, "before")
    me = sub.data.copy()
    try:
        me.transform(before.matrix_world.inverted() @ sub.matrix_world)
        return Reference(types.SimpleNamespace(data=me))
    finally:
        bpy.data.meshes.remove(me)


def _flags(stats, dev, max_dev):
    if not stats.get("rt"):
        return []
    flags = []
    if dev and dev.get("subdiv_ref"):
        flags.append("Subdiv rebuilt: %.3g off Before, reduced within Max dev of the Subdiv" % dev["max_src"])
    elif dev and dev["max_src"] > max_dev:
        flags.append("over tolerance (cleanup alone: %.3g)" % dev["max_src"])
    gain = stats["rt"].get("reduction_pct", 0.0)
    if gain < LOW_GAIN_PCT and stats["before"]["tris"] >= LOW_GAIN_MIN_TRIS:
        flags.append("low gain (-%.0f%%)" % gain)
    return flags


def refresh_flags():
    """Re-evaluate flags of processed parts after a rule change, without reprocessing."""
    m = read_manifest()
    for it in m["items"]:
        if it["status"] in ("done", "flagged") and not any(f.startswith("failed") for f in it.get("flags") or []):
            it["flags"] = _flags(it.get("stats") or {}, it.get("deviation"), it["params"]["max_dev"])
            it["status"] = "flagged" if it["flags"] else "done"
    write_manifest(m)
    sync_ui()


def process(item_id, max_dev, subdiv=None, rt=None, stages=("subdiv", "rt")):
    """Build the given stages for one part, measure, flag, and record it in the manifest.

    stages=("subdiv",) rebuilds only SUBDIV and leaves RT, its stats and its status alone.
    stages=("rt",) keeps the current SUBDIV (including hand edits) and rebuilds RT from it.
    """
    prev = _get(cached_manifest(), item_id)
    stats = dict(prev.get("stats") or {})
    params = dict(prev.get("params") or {})
    dev = prev.get("deviation")
    failed = None
    try:
        # without explicit settings, reuse the part's previous ones (e.g. what Claude tuned)
        if "subdiv" in stages:
            sub, params["subdiv"] = build_subdiv(item_id, **(subdiv if subdiv is not None else params.get("subdiv") or {}))
            stats["subdiv"] = mesh_stats(sub)
        if "rt" in stages:
            if _mesh_object(item_id, "subdiv") is None:
                raise RuntimeError("no Subdiv yet: redo Subdiv first")
            if rt is None:   # reused settings never remove hidden faces: only a call that asks for it (Ask Claude)
                rt = dict(params.get("rt") or {}, hidden="keep")
            obj, params["rt"], dev, params["ratio"], _ok = build_rt(item_id, max_dev, **rt)
            params["max_dev"] = max_dev
            stats["rt"] = mesh_stats(obj)
        stats["before"] = mesh_stats(find_object(item_id, "before"))
        if stats.get("rt"):
            stats["rt"]["reduction_pct"] = round(100 - stats["rt"]["tris"] / max(1, stats["before"]["tris"]) * 100, 1)
    except Exception as ex:  # one bad part must not stop the batch
        failed = "failed: %s" % ex
    if failed:
        flags, status = [failed], "flagged"
    elif "rt" in stages:
        flags = _flags(stats, dev, max_dev)
        status = "flagged" if flags else "done"
    else:                                  # RT untouched: keep its flags and review status
        flags = [f for f in prev.get("flags") or [] if not f.startswith("failed")]
        status = prev["status"]
        if status == "flagged" and not flags:
            status = "done" if stats.get("rt") else "pending"
    m = read_manifest()
    it = _get(m, item_id)
    it.update(status=status, flags=flags, stats=stats, deviation=dev, params=params)
    write_manifest(m)
    sync_ui()
    if hasattr(bpy.context.scene, "ttr_view"):
        view(bpy.context.scene.ttr_view)
    return {"id": item_id, "name": it["name"], "status": it["status"], "flags": flags, "stats": stats,
            "deviation": dev, "ratio": params.get("ratio")}


# ---------------------------------------------------------------- batch (timer driven, one part per tick)

_batch = {"queue": [], "done": 0, "total": 0, "max_dev": 0.0, "stages": ("subdiv", "rt"), "active": False}


def batch_running():
    return _batch["active"]


def batch_progress():
    return _batch["done"], _batch["total"]


def start_batch(ids, max_dev, stages=("subdiv", "rt")):
    if _batch["active"]:
        raise RuntimeError("A batch is already running")
    _batch.update(queue=list(ids), done=0, total=len(ids), max_dev=max_dev, stages=tuple(stages), active=bool(ids))
    if ids:
        bpy.app.timers.register(_batch_tick, first_interval=0.1, persistent=True)


def cancel_batch():
    _batch["queue"].clear()


def _batch_tick():
    if not _batch["queue"]:
        _batch["active"] = False
        redraw()
        return None
    process(_batch["queue"].pop(0), _batch["max_dev"], stages=_batch["stages"])
    _batch["done"] += 1
    redraw()
    return 0.01


def redraw():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


# ---------------------------------------------------------------- hand-off to Maya

def send_to_maya():
    """Write approved RT parts into one OBJ in the job's after/ folder and mark them for Maya."""
    m = read_manifest()
    entries = []
    for it in m["items"]:
        if it["status"] == "approved":
            obj = _mesh_object(it["id"], "rt")
            if obj is not None:
                entries.append((it, obj))
    if not entries:
        return []
    rel = "after/realtime_%s.obj" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    lc = _layer_collection(_collection("rt"))
    hidden = bool(lc and lc.hide_viewport)
    if hidden:
        lc.hide_viewport = False           # modifiers (e.g. Smooth by Angle) only evaluate when shown
    try:
        objio.write_obj(os.path.join(job_dir(), rel), [(it["id"], obj) for it, obj in entries],
                        m["source"]["to_meters"])
    finally:
        if hidden:
            lc.hide_viewport = True
    for it, _obj in entries:
        it["rt_file"] = rel
        it["status"] = "exported"
    write_manifest(m)
    sync_ui()
    return [it["id"] for it, _obj in entries]


# ---------------------------------------------------------------- viewing

VIEW_ROLES = {"BEFORE": ("before",), "SUBDIV": ("subdiv",), "RT": ("rt",), "OVERLAY": ("rt",)}

# UV Checker toggle (scene.ttr_uv_checker, over whichever version shows): every part shows a UV grid instead of its materials, to check the UVs. Done with
# object-level material slots on top of the mesh's own (slot.link = "OBJECT"), so the meshes and their
# materials never change; leaving the view puts the slots back. objio exports the mesh's materials.
CHECKER_MAT = "TTR_UV_Checker"
CHECKER_IMG = "TTR_UV_Grid"
UV_PREV = "ttr_uv_prev"          # on an object: its slots' [link, object material] before the checker


def checker_material():
    mat = bpy.data.materials.get(CHECKER_MAT)
    if mat is not None:
        return mat
    img = bpy.data.images.get(CHECKER_IMG) or bpy.data.images.new(CHECKER_IMG, 1024, 1024)
    img.generated_type = "COLOR_GRID"
    mat = bpy.data.materials.new(CHECKER_MAT)
    mat.use_nodes = True
    nt = mat.node_tree
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.location = (-400, 300)
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    nt.nodes.active = tex                    # Solid view's Texture color shows the active image node
    return mat


def _uv_checker(on):
    """Put the checker on every TT_retopo part (on=True), or give each its own materials back."""
    mat = checker_material() if on else None
    for o in bpy.data.objects:
        if o.type != "MESH" or "ttr_id" not in o:
            continue
        if on:
            if UV_PREV not in o:
                o[UV_PREV] = [[s.link, s.material.name if s.link == "OBJECT" and s.material else ""]
                              for s in o.material_slots]
            for s in o.material_slots:
                if s.link != "OBJECT" or s.material is not mat:
                    s.link = "OBJECT"
                    s.material = mat
        elif UV_PREV in o:
            prev = list(o[UV_PREV])
            for i, s in enumerate(o.material_slots):
                if i < len(prev):
                    link, name = prev[i]
                elif s.material is not None and s.material.name == CHECKER_MAT:
                    link, name = "DATA", ""          # a slot added while the checker was on
                else:
                    continue
                s.material = bpy.data.materials.get(name) if name else None
                s.link = link
            del o[UV_PREV]


def _highlighted():
    scene = bpy.context.scene
    items = getattr(scene, "ttr_items", None)
    if items and 0 <= scene.ttr_index < len(items):
        return items[scene.ttr_index].item_id
    return None


APPROVED = ("approved", "exported", "imported", "kept")   # the panel's Approved tab ("kept": Maya keeps its original)


def _isolate(item_id, hide_ids=()):
    """Hide every part except item_id, and the parts in hide_ids (neither: show all again). Only parts
    hidden here get unhidden, so objects you hid yourself (H) stay hidden."""
    for (oid, _role), o in _objects_by_key().items():
        hide = oid != item_id if item_id is not None else oid in hide_ids
        try:
            if hide and not o.hide_get():
                o.hide_set(True)
                o["ttr_isolated"] = True
            elif not hide and o.get("ttr_isolated"):
                o.hide_set(False)
                del o["ttr_isolated"]
        except RuntimeError:
            pass                        # not in this view layer


HEAT_ATTR = "ttr_deviation"
# blue = on the original, green, yellow = at max dev, red = twice max dev or more
HEAT_RAMP = ((0.0, (0.05, 0.25, 1.0)), (0.5, (0.1, 0.85, 0.3)), (1.0, (1.0, 0.85, 0.0)), (2.0, (1.0, 0.05, 0.05)))
EDGE_COLOR = (0.05, 0.05, 0.05, 1.0)


def heat_limit(item_id):
    """Distance shown as yellow, in source units: the max dev the part was built with."""
    it = _get(cached_manifest(), item_id)
    return (it.get("params") or {}).get("max_dev") or bpy.context.scene.ttr_tolerance or \
        (it.get("deviation") or {}).get("max_src") or 1.0


def heatmap(item_id):
    """Color the RT mesh by distance from BEFORE, both ways: how far each RT vertex sits off the
    original, and how far original detail sits off RT (credited to the nearest RT vertex).
    Stored as a point color attribute; recomputed only when RT or the limit changed."""
    rt, before = _mesh_object(item_id, "rt"), _mesh_object(item_id, "before")
    if rt is None or before is None:
        return
    me = rt.data
    limit = heat_limit(item_id)
    if HEAT_ATTR in me.color_attributes and me.get("ttr_heat_limit") == limit:
        me.color_attributes.active_color = me.color_attributes[HEAT_ATTR]
        return
    co = _coords(me)
    to_before, before_pts = _bvh(before.data), _coords(before.data)
    skip = _skip_hidden(item_id)           # original detail under removed hidden faces doesn't count
    if skip is not None:
        before_pts = before_pts[~skip]
    d = np.array([to_before.find_nearest(p)[3] or 0.0 for p in co.tolist()])
    to_rt, kd = _bvh(me), KDTree(len(co))
    for i, p in enumerate(co.tolist()):
        kd.insert(p, i)
    kd.balance()
    for p in before_pts.tolist():
        loc, _n, _f, dist = to_rt.find_nearest(p)
        if dist:
            j = kd.find(loc)[1]
            d[j] = max(d[j], dist)
    t = d / cached_manifest()["source"]["to_meters"] / limit
    xs = [x for x, _c in HEAT_RAMP]
    rgb = np.stack([np.interp(t, xs, [c[k] for _x, c in HEAT_RAMP]) for k in range(3)], 1)
    rgba = np.hstack([rgb, np.ones((len(rgb), 1))]).astype(np.float32)
    if HEAT_ATTR in me.color_attributes:
        me.color_attributes.remove(me.color_attributes[HEAT_ATTR])
    attr = me.color_attributes.new(HEAT_ATTR, "FLOAT_COLOR", "POINT")
    attr.data.foreach_set("color", rgba.ravel())
    me.color_attributes.active_color = attr
    me["ttr_heat_limit"] = limit


def _viewports():
    return [sp for w in bpy.context.window_manager.windows for a in w.screen.areas if a.type == "VIEW_3D"
            for sp in a.spaces if sp.type == "VIEW_3D"]


def _heat_shading(on):
    """Solid shading colored by attribute and dark object-colored edges while the heatmap shows; the
    previous viewport settings come back afterwards."""
    for o in _collection("rt").all_objects:
        o.show_wire = on
        if on:
            o.color = EDGE_COLOR           # status colors come back with view()
    scene = bpy.context.scene
    settings = (("color_type", "VERTEX"), ("wireframe_color_type", "OBJECT"))   # VERTEX = active color attribute
    if on:
        for sp in _viewports():
            for name, value in settings:
                key = "ttr_prev_" + name
                if getattr(sp.shading, name) != value:
                    if key not in scene:
                        scene[key] = getattr(sp.shading, name)
                    setattr(sp.shading, name, value)
    else:
        for name, _value in settings:
            key = "ttr_prev_" + name
            if key in scene:
                for sp in _viewports():
                    setattr(sp.shading, name, scene[key])
                del scene[key]


def view(mode):
    """All versions overlap in place. BEFORE, SUBDIV, RT, or OVERLAY: only the highlighted part, its
    Realtime colored by deviation from the original (the original itself if it has no Realtime yet)."""
    if _defer["depth"]:
        return                      # deferred() refreshes once at the end
    focus = _highlighted() if mode == "OVERLAY" else None
    roles = VIEW_ROLES[mode]
    if mode == "OVERLAY":
        try:
            heatmap(focus)
        except RuntimeError:
            pass                        # Edit Mode: keep the previous colors
        if focus is None or find_object(focus, "rt") is None:
            roles = ("before",)
    for role in ROLES:
        lc = _layer_collection(_collection(role))
        if lc:
            lc.hide_viewport = role not in roles
    _heat_shading(mode == "OVERLAY")
    checker = getattr(bpy.context.scene, "ttr_uv_checker", False)   # on top of whichever version shows
    _uv_checker(checker)
    if mode != "OVERLAY":
        _status_colors(cached_manifest())
        for sp in _viewports():
            sp.shading.color_type = "TEXTURE" if checker else "OBJECT"
    _isolate(focus, _approved_hidden())


def _approved_hidden():
    """Ids of the parts the Hide Approved toggle hides (none while it's off)."""
    if not getattr(bpy.context.scene, "ttr_hide_approved", False):
        return set()
    return {it["id"] for it in cached_manifest()["items"] if it["status"] in APPROVED}


STATUS_COLOR = {"approved": (1.0, 0.78, 0.1, 1.0),       # yellow: approved, not sent yet
                "exported": (0.25, 0.8, 0.3, 1.0),       # green: sent to Maya
                "imported": (0.25, 0.8, 0.3, 1.0),
                "kept": (0.25, 0.8, 0.3, 1.0)}           # green: Maya kept its original as is
PART_COLOR = (0.8, 0.8, 0.8, 1.0)
MARK_COLOR = (0.95, 0.2, 0.75, 1.0)   # magenta: marked spots, drawn by overlay.py


def _status_colors(m):
    """Object color of every version of a part by its status (STATUS_COLOR, else grey). The
    viewports show it because view() sets their solid color to Object."""
    heat = getattr(bpy.context.scene, "ttr_view", "") == "OVERLAY"
    status = {it["id"]: it["status"] for it in m["items"]}
    for o in bpy.data.objects:
        if "ttr_id" in o and not (heat and o.get("ttr_role") == "rt"):   # Deviation uses RT's color for edges
            c = STATUS_COLOR.get(status.get(o["ttr_id"]), PART_COLOR)
            if any(abs(a - b) > 1e-3 for a, b in zip(o.color, c)):        # setting it always would redraw
                o.color = c


def toggle_view():
    """Cycle before -> subdiv -> realtime."""
    scene = bpy.context.scene
    scene.ttr_view = {"BEFORE": "SUBDIV", "SUBDIV": "RT"}.get(scene.ttr_view, "BEFORE")
    return scene.ttr_view


def save_review():
    path = os.path.join(job_dir(), "review.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path, copy=False)
    return path


# ---------------------------------------------------------------- panel list

def _delete_parts(job, ids):
    """Delete every object (all versions) of these parts of the job, and meshes left unused."""
    objs = [o for o in bpy.data.objects if o.get("ttr_job") == job and o.get("ttr_id") in ids]
    meshes = {o.data for o in objs if o.type == "MESH"}
    for o in objs:
        bpy.data.objects.remove(o)
    for me in meshes:
        if me.users == 0:
            bpy.data.meshes.remove(me)
    return len(objs)


def drop_removed():
    """Parts removed from the job (here or with Maya's Remove Selected from Current Job): delete their
    objects still in this file. Returns how many parts had objects."""
    m = read_manifest()
    ids = {r["id"] for r in m.get("removed", [])} - {it["id"] for it in m["items"]}
    if not ids:
        return 0
    have = {o.get("ttr_id") for o in bpy.data.objects if o.get("ttr_job") == m["job_id"] and o.get("ttr_id") in ids}
    _delete_parts(m["job_id"], have)
    return len(have)


def remove_parts(item_ids):
    """Take parts out of the job: delete their Before / Subdiv / Realtime objects here and their entries
    in the manifest (a short record goes to manifest["removed"], so Maya never reuses their ids). Their
    files on disk and anything already imported in Maya stay. Returns the names removed."""
    ids = set(item_ids)
    m = read_manifest()
    gone = [it for it in m["items"] if it["id"] in ids]
    _delete_parts(m["job_id"], ids)
    m["items"] = [it for it in m["items"] if it["id"] not in ids]
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    m.setdefault("removed", []).extend({"id": it["id"], "name": it["name"], "dag_path": it.get("dag_path"),
                                        "maya_uuid": it.get("maya_uuid"), "status": it.get("status"),
                                        "removed": stamp} for it in gone)
    write_manifest(m)
    sync_ui()
    if hasattr(bpy.context.scene, "ttr_view"):
        view(bpy.context.scene.ttr_view)
    return [it["name"] for it in gone]


def sync_ui():
    scene = bpy.context.scene
    if not hasattr(scene, "ttr_items") or _defer["depth"]:
        return
    try:
        m = cached_manifest()
    except (RuntimeError, OSError):
        return
    checked = {r.item_id for r in scene.ttr_items if r.checked}   # survives the rebuild
    scene.ttr_items.clear()
    for it in m["items"]:
        row = scene.ttr_items.add()
        row.item_id = it["id"]
        row.checked = it["id"] in checked
        row.name = it["name"]
        row.status = it["status"]
        row.flags = "; ".join(it.get("flags") or [])
        row.marks = len(it.get("marks") or [])
        row.tris_before = it["before"]["tris"]
        row.tris_after = ((it.get("stats") or {}).get("rt") or {}).get("tris") or 0
        row.dev_max = (it.get("deviation") or {}).get("max_src", 0.0)
    _status_colors(m)
    if scene.ttr_hide_approved and scene.ttr_view != "OVERLAY":   # newly approved parts disappear too
        _isolate(None, _approved_hidden())
    for win in bpy.context.window_manager.windows:   # marks may have changed: redraw the overlay
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()
