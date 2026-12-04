"""TT_retopo - Maya side of the Maya <-> Blender mesh optimization round trip.

export()          write meshes (object space, Y-up, scene units) + manifest to a job folder
import_approved() bring meshes approved in Blender back into a mirror of their hierarchy:
                  <asset>|TTR:move_GRP|TTR:pipe_main_GRP|TTR:pipe_main_segment_03_GEO, in the
                  same group as the original move_GRP
toggle() / show() switch between before / after / both
discard()         delete imported optimized meshes (and empty mirror groups)

The original nodes are never edited: no reparenting, renaming or new attributes; the only addition
is the After root as a new sibling of move_GRP. The only thing touched on originals is their
visibility while toggling, and "both" restores it.
Originals are found by Maya node UUID. Tested with Maya 2023.3 (Python 3.9).
"""
import datetime
import glob
import json
import os
import re

import maya.api.OpenMaya as om
import maya.cmds as cmds

AFTER_ROOT = "TTR:move_GRP"   # the usual After root (see _after_roots)
NAMESPACE = "TTR"             # mirrored nodes keep the original names inside this namespace
MIRROR_FROM = "move_GRP"      # mirror the hierarchy from this group down (whole path if absent)
NO_MATERIAL = "TTR_NONE"
TO_METERS = {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0,
             "in": 0.0254, "ft": 0.3048, "yd": 0.9144, "mi": 1609.344}


# ---------------------------------------------------------------- jobs / manifest

# Jobs (manifest, OBJs, Claude's work folders and logs) live next to the scene, in the pipeline's
# scene folder: <scene folder>/TT_retopo/<time>_<scene>. The Blender file is saved in the same scene
# folder, so Maya and Blender find the same jobs without any setting. TT_RETOPO_JOBS overrides this.
JOBS_FOLDER = "TT_retopo"
LEGACY_ROOT = os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")), "TT_retopo", "jobs")


def jobs_root(create=True):
    """<open scene's folder>/TT_retopo, where this scene's jobs go."""
    root = os.environ.get("TT_RETOPO_JOBS")
    if not root:
        scene = cmds.file(query=True, sceneName=True)
        if not scene:
            raise RuntimeError("Save the Maya scene first: TT_retopo keeps its jobs in the scene's folder, "
                               "in %s/" % JOBS_FOLDER)
        root = os.path.join(os.path.dirname(scene), JOBS_FOLDER)
    root = os.path.normpath(root)
    if create and not os.path.isdir(root):
        os.makedirs(root)
    return root


def _job_roots():
    """Where to look for jobs: the scene folder's, then the old shared folder (jobs made before jobs
    moved next to the scenes; move_jobs_to_scene_folders() moves them)."""
    roots = []
    try:
        roots.append(jobs_root(create=False))
    except RuntimeError:
        pass                                          # unsaved scene: only the old folder
    if os.path.isdir(LEGACY_ROOT) and os.path.normpath(LEGACY_ROOT) not in roots:
        roots.append(os.path.normpath(LEGACY_ROOT))
    return [r for r in roots if os.path.isdir(r)]


def _relocated(job_dir):
    """A job folder path that may be stale (the job was moved to its scene folder): the same job
    where it is now, or None."""
    if job_dir and os.path.isfile(os.path.join(job_dir, "manifest.json")):
        return job_dir
    name = os.path.basename(os.path.normpath(job_dir or ""))
    for root in _job_roots():
        if name and os.path.isfile(os.path.join(root, name, "manifest.json")):
            return os.path.join(root, name)
    return None


PIN_VAR = "ttrJob"   # optionVar: job folder picked with Switch Job (empty / missing = follow Blender)

# The Maya scene, the Blender file and the job must be the same asset: their names without folder,
# extension, autosave number and version (aerzen_gr_01_v019.ma, aerzen_gr_01_v002.blend and job
# 20261110_162802_aerzen_gr_01_v019 are all "aerzen_gr_01"). Maya only uses jobs of its own scene's asset.
_VERSION_RE = re.compile(r"_v\d+(\..*)?$|\.\d+$", re.IGNORECASE)   # _v002, _v002.test, _v019.0001, .0001
_STAMP_RE = re.compile(r"^\d{8}_\d{6}_")


def asset_name(path_or_name):
    """'X:/.../aerzen_gr_01_v019.0001.ma' -> 'aerzen_gr_01' (lower case)."""
    base = os.path.splitext(os.path.basename(path_or_name or ""))[0]
    return _VERSION_RE.sub("", base).lower()


def job_asset(job_dir):
    """The asset a job folder belongs to: its name without the export time stamp and version."""
    return asset_name(_STAMP_RE.sub("", os.path.basename(os.path.normpath(job_dir))))


def scene_asset():
    """The open scene's asset, or None for an unsaved scene (then every job is allowed)."""
    scene = cmds.file(query=True, sceneName=True)
    return asset_name(scene) if scene else None


def all_jobs(any_asset=False):
    """Job folders with a manifest for the open scene's asset (any_asset: all of them), most recently
    worked on first."""
    mine = None if any_asset else scene_asset()
    jobs, seen = [], set()
    for root in _job_roots():                       # the scene folder's copy wins over an old one
        for d in os.listdir(root):
            if d not in seen and os.path.isfile(os.path.join(root, d, "manifest.json")) \
                    and (mine is None or job_asset(d) == mine):
                seen.add(d)
                jobs.append(os.path.join(root, d))
    return sorted(jobs, key=lambda j: os.path.getmtime(os.path.join(j, "manifest.json")), reverse=True)


def pinned_job():
    """The job picked with Switch Job, or None when following Blender (or the folder is gone, or it
    belongs to another asset than the open scene)."""
    if not cmds.optionVar(exists=PIN_VAR):
        return None
    path = _relocated(cmds.optionVar(query=PIN_VAR))
    if not path:
        return None
    mine = scene_asset()
    return path if mine is None or job_asset(path) == mine else None


def pin_job(job_dir=None):
    """Pin a job folder for every Maya command; None goes back to following Blender."""
    if job_dir:
        cmds.optionVar(stringValue=(PIN_VAR, os.path.normpath(job_dir)))
    elif cmds.optionVar(exists=PIN_VAR):
        cmds.optionVar(remove=PIN_VAR)


def latest_job():
    """The current job, always one of the open scene's asset: the one pinned with Switch Job, else the
    job worked on most recently (the one whose manifest was written last; Blender writes it on every
    change), not the newest folder, so a small export doesn't take over from the job in use."""
    pinned = pinned_job()
    if pinned:
        return pinned
    jobs = all_jobs()
    if not jobs:
        mine = scene_asset()
        raise RuntimeError("No TT_retopo job for %s in %s: export from this scene first"
                           % (mine, jobs_root(create=False)) if mine else
                           "Save the Maya scene first: TT_retopo keeps its jobs in the scene's folder")
    return jobs[0]


def move_jobs_ui():
    """Menu: move the old shared folder's jobs next to their scenes, after a confirmation."""
    todo = [(d, dst) for d, dst in move_jobs_to_scene_folders(dry_run=True) if not dst.startswith("skipped")]
    if not todo:
        cmds.confirmDialog(title="TT_retopo: Move Old Jobs", message="No old jobs to move.", button=["OK"])
        return []
    if cmds.confirmDialog(
            title="TT_retopo: Move Old Jobs",
            message="Move %d job(s) from %s into the TT_retopo folder next to the scene each came from?\n\n"
                    "Close Blender's Claude chats and Claude Edits first: their work folders move along.\n"
                    "Blender files that have a moved job loaded find it again when you open them." % (len(todo), LEGACY_ROOT),
            button=["Move", "Cancel"], defaultButton="Cancel", cancelButton="Cancel", dismissString="Cancel") != "Move":
        return []
    done = move_jobs_to_scene_folders()
    for d, dst in done:
        print("TT_retopo: %s -> %s" % (d, dst))
    return done


def move_jobs_to_scene_folders(dry_run=False):
    """Move the jobs in the old shared folder (~/TT_retopo/jobs) next to the scene each was exported
    from (<scene folder>/TT_retopo/). Jobs whose scene folder is gone stay. Close Blender's Claude
    chats on a job first: their work folders move with it. Returns [(job, new place or reason)]."""
    import shutil
    out = []
    if not os.path.isdir(LEGACY_ROOT):
        return out
    for d in sorted(os.listdir(LEGACY_ROOT)):
        src = os.path.join(LEGACY_ROOT, d)
        try:
            scene = read_manifest(src)["source"]["scene"]
        except (OSError, ValueError, KeyError):
            out.append((d, "skipped: no readable manifest"))
            continue
        folder = os.path.dirname(scene) if scene and scene != "untitled" else ""
        if not folder or not os.path.isdir(folder):
            out.append((d, "skipped: scene folder not found (%s)" % (folder or "unsaved scene")))
            continue
        dst = os.path.normpath(os.path.join(folder, JOBS_FOLDER, d))
        if os.path.exists(dst):
            out.append((d, "skipped: already at %s" % dst))
            continue
        if not dry_run:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            if cmds.optionVar(exists=PIN_VAR) and os.path.normpath(cmds.optionVar(query=PIN_VAR)) == os.path.normpath(src):
                pin_job(dst)
        out.append((d, dst))
    return out


def _job_label(job_dir):
    import time
    try:
        items = read_manifest(job_dir)["items"]
        n = len(items)
        new = sum(1 for it in items if it.get("status") == "exported")
        got = sum(1 for it in items if it.get("status") == "imported")
        stat = "%d parts, %d to import, %d imported" % (n, new, got)
    except (OSError, ValueError, KeyError):
        stat = "manifest unreadable"
    when = time.strftime("%d.%m. %H:%M", time.localtime(os.path.getmtime(os.path.join(job_dir, "manifest.json"))))
    return "%s   (%s, last change %s)" % (os.path.basename(job_dir), stat, when)


def switch_job_ui():
    """Menu command: pick the job Maya works on, or go back to following Blender."""
    jobs = all_jobs()
    if not jobs:
        cmds.warning("TT_retopo: no jobs for %s in %s" % (scene_asset() or "this scene", " or ".join(_job_roots()) or "the scene folder"))
        return
    pinned = pinned_job()
    follow = "Follow Blender (%s job worked on last: %s)" % (scene_asset() or "any", os.path.basename(jobs[0]))
    labels = [follow] + [_job_label(j) for j in jobs]
    norm = [os.path.normpath(j) for j in jobs]
    sel = 2 + norm.index(os.path.normpath(pinned)) if pinned and os.path.normpath(pinned) in norm else 1
    picked = {}

    def form():
        f = cmds.setParent(query=True)
        cmds.formLayout(f, edit=True, width=620)
        txt = cmds.text(label="Job used by Import, Add, Discard and Open Folder:", align="left")
        lst = cmds.textScrollList(numberOfRows=min(len(labels), 14), allowMultiSelection=False,
                                  append=labels, selectIndexedItem=sel, height=260,
                                  doubleClickCommand=lambda *a: ok())
        b1 = cmds.button(label="Use", command=lambda *a: ok())
        b2 = cmds.button(label="Cancel", command=lambda *a: cmds.layoutDialog(dismiss="cancel"))

        def ok():
            idx = cmds.textScrollList(lst, query=True, selectIndexedItem=True)
            picked["i"] = idx[0] if idx else None
            cmds.layoutDialog(dismiss="ok")

        cmds.formLayout(f, edit=True,
                        attachForm=[(txt, "top", 8), (txt, "left", 8), (lst, "left", 8), (lst, "right", 8),
                                    (b1, "left", 8), (b1, "bottom", 8), (b2, "right", 8), (b2, "bottom", 8)],
                        attachControl=[(lst, "top", 6, txt), (lst, "bottom", 8, b1)],
                        attachPosition=[(b1, "right", 4, 50), (b2, "left", 4, 50)])

    if cmds.layoutDialog(ui=form, title="TT_retopo: Switch Job") != "ok" or not picked.get("i"):
        return
    i = picked["i"]
    if i == 1:
        pin_job(None)
        print("TT_retopo: following Blender again (current job: %s)" % os.path.basename(latest_job()))
    else:
        pin_job(jobs[i - 2])
        print("TT_retopo: switched to job %s" % os.path.basename(jobs[i - 2]))


def read_manifest(job_dir):
    with open(os.path.join(job_dir, "manifest.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def write_manifest(job_dir, manifest):
    path = os.path.join(job_dir, "manifest.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, path)


def _items(manifest, ids=None, statuses=None):
    for it in manifest["items"]:
        if ids is not None and it["id"] not in ids:
            continue
        if statuses is not None and it["status"] not in statuses:
            continue
        yield it


def _by_uuid(uid):
    nodes = cmds.ls(uid, long=True) if uid else []
    return nodes[0] if nodes else None


# ---------------------------------------------------------------- OBJ i/o

def _dag(node):
    sel = om.MSelectionList()
    sel.add(node)
    return sel.getDagPath(0)


def _mesh_shape(node):
    """Return the non-intermediate mesh shape under a transform (or the shape itself)."""
    if cmds.nodeType(node) == "mesh":
        return cmds.ls(node, long=True)[0]
    for s in cmds.listRelatives(node, shapes=True, fullPath=True, type="mesh") or []:
        if not cmds.getAttr(s + ".intermediateObject"):
            return s
    return None


def _obj_block(shape, obj_name, off):
    """OBJ lines for one mesh in object space. `off` holds the running [v, vt, vn] index offsets
    of the file and is advanced. Returns (lines, stats)."""
    dag = _dag(shape)
    fn = om.MFnMesh(dag)
    uv_set = fn.currentUVSetName()
    pts = fn.getPoints(om.MSpace.kObject)
    us, vs = fn.getUVs(uv_set)
    nrm = fn.getNormals(om.MSpace.kObject)
    counts, vids = fn.getVertices()
    uv_counts, uv_ids = fn.getAssignedUVs(uv_set)
    _n_counts, n_ids = fn.getNormalIds()
    shaders, face_sg = fn.getConnectedShaders(dag.instanceNumber())
    sgs = [om.MFnDependencyNode(s).name() for s in shaders]
    ov, ot, on = off[0] + 1, off[1] + 1, off[2] + 1   # OBJ indices are 1-based and file-global

    out = ["o %s\n" % obj_name]
    out += ["v %.9g %.9g %.9g\n" % (p.x, p.y, p.z) for p in pts]
    out += ["vt %.9g %.9g\n" % uv for uv in zip(us, vs)]
    out += ["vn %.7g %.7g %.7g\n" % (n.x, n.y, n.z) for n in nrm]
    cur = None
    fv = 0
    uv_pos = 0
    for f, c in enumerate(counts):
        m = face_sg[f]
        if m != cur:
            out.append("usemtl %s\n" % (sgs[m] if m >= 0 else NO_MATERIAL))
            cur = m
        if uv_counts[f] == c:
            toks = ["%d/%d/%d" % (vids[fv + k] + ov, uv_ids[uv_pos + k] + ot, n_ids[fv + k] + on) for k in range(c)]
        else:
            toks = ["%d//%d" % (vids[fv + k] + ov, n_ids[fv + k] + on) for k in range(c)]
        uv_pos += uv_counts[f]
        fv += c
        out.append("f " + " ".join(toks) + "\n")

    off[0] += len(pts)
    off[1] += len(us)
    off[2] += len(nrm)
    stats = {"tris": sum(c - 2 for c in counts), "verts": len(pts), "faces": len(counts), "uv_set": uv_set,
             "materials": sorted(set(sgs[m] if m >= 0 else NO_MATERIAL for m in face_sg))}
    return out, stats


def write_obj(path, entries, progress=None):
    """Write [(obj_name, shape), ...] to one OBJ (+ .mtl). Returns {obj_name: stats}."""
    mtl_name = os.path.splitext(os.path.basename(path))[0] + ".mtl"
    off = [0, 0, 0]
    stats, used = {}, set()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# TT_retopo OBJ: object space, Maya units, Y-up\nmtllib %s\n" % mtl_name)
        for i, (obj_name, shape) in enumerate(entries):
            lines, st = _obj_block(shape, obj_name, off)
            f.writelines(lines)
            stats[obj_name] = st
            used.update(st["materials"])
            if progress:
                progress(i + 1)
    with open(os.path.join(os.path.dirname(path), mtl_name), "w", encoding="utf-8", newline="\n") as f:
        for sg in sorted(used):
            f.write("newmtl %s\nKd 0.7 0.7 0.7\n\n" % sg)
    return stats


def read_obj(path):
    """Read a (multi-object) OBJ. Returns {obj_name: mesh data with object-local indices}."""
    v, vt, vn = [], [], []
    objs = {}
    cur = None
    mtl = -1
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("v "):
                v.append(tuple(map(float, line.split()[1:4])))
            elif line.startswith("vt "):
                vt.append(tuple(map(float, line.split()[1:3])))
            elif line.startswith("vn "):
                vn.append(tuple(map(float, line.split()[1:4])))
            elif line.startswith("o "):
                cur = objs.setdefault(line[2:].strip(), {"faces": [], "mtls": []})
                mtl = -1
            elif line.startswith("usemtl "):
                if cur is None:
                    cur = objs.setdefault(os.path.splitext(os.path.basename(path))[0], {"faces": [], "mtls": []})
                name = line.split(None, 1)[1].strip()
                if name not in cur["mtls"]:
                    cur["mtls"].append(name)
                mtl = cur["mtls"].index(name)
            elif line.startswith("f "):
                if cur is None:
                    cur = objs.setdefault(os.path.splitext(os.path.basename(path))[0], {"faces": [], "mtls": []})
                cur["faces"].append(([t.split("/") for t in line.split()[1:]], mtl))
    return {name: _localize(o, v, vt, vn) for name, o in objs.items()}


def _localize(obj, v, vt, vn):
    vmap, tmap = {}, {}
    pts, uvs = [], []
    counts, conn, uv_counts, uv_ids, fvn, face_mtl = [], [], [], [], [], []
    for toks, mtl in obj["faces"]:
        counts.append(len(toks))
        face_mtl.append(mtl)
        for t in toks:
            gi = int(t[0]) - 1
            if gi not in vmap:
                vmap[gi] = len(pts)
                pts.append(v[gi])
            conn.append(vmap[gi])
            fvn.append(vn[int(t[2]) - 1] if len(t) > 2 and t[2] else None)
        if all(len(t) > 1 and t[1] for t in toks):
            uv_counts.append(len(toks))
            for t in toks:
                gi = int(t[1]) - 1
                if gi not in tmap:
                    tmap[gi] = len(uvs)
                    uvs.append(vt[gi])
                uv_ids.append(tmap[gi])
        else:
            uv_counts.append(0)
    return dict(v=pts, vt=uvs, counts=counts, conn=conn, uv_counts=uv_counts, uv_ids=uv_ids,
                fvn=fvn, face_mtl=face_mtl, mtls=obj["mtls"])


# ---------------------------------------------------------------- edited or not

SIG_ATTR = "ttrImportSig"   # on our realtime node: _mesh_sig right after import, to tell later whether you edited it


def _mesh_sig(shape):
    """Vertex/face/UV counts and the sums of positions (object space) and UVs: changes with any edit to
    shape or UVs, not with shading or materials."""
    fn = om.MFnMesh(_dag(shape))
    pts = fn.getPoints(om.MSpace.kObject)
    us, vs = fn.getUVs()
    return [len(pts), fn.numPolygons, sum(p.x for p in pts), sum(p.y for p in pts), sum(p.z for p in pts),
            len(us), sum(us), sum(vs)]


def _sig_close(a, b):
    """Same counts, and sums equal up to the precision the OBJ text and float meshes allow."""
    if a is None or b is None or [a[0], a[1], a[5]] != [b[0], b[1], b[5]]:
        return False
    n = max(a[0], a[5], 1)
    return all(abs(x - y) <= 1e-5 * n + 1e-6 * abs(x) for x, y in zip(a[2:5] + a[6:], b[2:5] + b[6:]))


def _obj_sigs(path, ids):
    """_mesh_sig of the given parts as written in an OBJ from Blender (each part is one 'o' block with
    its own v / vt / f lines), without building meshes."""
    sigs, cur = {}, None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("o "):
                name = line[2:].strip()
                cur = sigs.setdefault(name, [0, 0, 0.0, 0.0, 0.0, 0, 0.0, 0.0]) if name in ids else None
            elif cur is None:
                continue
            elif line.startswith("v "):
                x, y, z = map(float, line.split()[1:4])
                cur[0] += 1
                cur[2] += x
                cur[3] += y
                cur[4] += z
            elif line.startswith("vt "):
                u, v = map(float, line.split()[1:3])
                cur[5] += 1
                cur[6] += u
                cur[7] += v
            elif line.startswith("f "):
                cur[1] += 1
    return sigs


def _untouched(node, item, job_dir, older):
    """True when the realtime mesh on node is still exactly what Blender sent: compared with the
    fingerprint stored at import, or (nodes imported before fingerprints existed) with any earlier
    version of the part in the job's after/*.obj files. `older` caches those files' fingerprints."""
    shape = _mesh_shape(node)
    if shape is None:
        return False
    cur = _mesh_sig(shape)
    if cmds.attributeQuery(SIG_ATTR, node=node, exists=True):
        return _sig_close(cur, json.loads(cmds.getAttr(node + "." + SIG_ATTR) or "null"))
    for path in sorted(glob.glob(os.path.join(job_dir, "after", "*.obj")), reverse=True):
        if os.path.normpath(path) == os.path.normpath(os.path.join(job_dir, item["rt_file"])):
            continue                                       # that's the new version
        if path not in older:
            older[path] = _obj_sigs(path, older["_ids"])
        if _sig_close(cur, older[path].get(item["id"])):
            return True
    return False


def _resolve_sg(mtl_name):
    """Map a material name that went through Blender back to the Maya shading group."""
    for cand in (mtl_name, re.sub(r"\.\d{3}$", "", mtl_name)):
        if cand != NO_MATERIAL and cmds.objExists(cand) and cmds.nodeType(cand) == "shadingEngine":
            return cand
    return "initialShadingGroup"


def _face_ranges(shape, faces):
    out, start, prev = [], None, None
    for f in faces:
        if start is None:
            start = prev = f
        elif f == prev + 1:
            prev = f
        else:
            out.append("%s.f[%d:%d]" % (shape, start, prev))
            start = prev = f
    if start is not None:
        out.append("%s.f[%d:%d]" % (shape, start, prev))
    return out


HARD_TOL_DEG = 1.0   # face-vertex normals further apart than this across an edge make it a hard edge


def unlock_normals(shape, tol_deg=HARD_TOL_DEG, unlock=True):
    """Mark edges hard where the normals on its two faces differ at either end (a split normal from
    Blender), soft elsewhere. unlock=True then unlocks all normals, so Maya computes them from that
    edge smoothing; unlock=False keeps the imported normals exactly (locked) and only sets the edge
    flags to match. No history node is added. Returns (hard edges, soft edges)."""
    import math
    fn = om.MFnMesh(_dag(shape))
    normals = fn.getNormals()
    counts, nids = fn.getNormalIds()
    _vc, vids = fn.getVertices()
    corner, i = {}, 0
    for f, c in enumerate(counts):
        for k in range(c):
            corner[(f, vids[i + k])] = nids[i + k]
        i += c
    cos_tol = math.cos(math.radians(tol_deg))
    edge_ids, smooth, hard = om.MIntArray(), [], 0
    it = om.MItMeshEdge(_dag(shape))
    while not it.isDone():
        faces = it.getConnectedFaces()
        soft = True
        if len(faces) == 2:
            for v in (it.vertexId(0), it.vertexId(1)):
                a, b = corner.get((faces[0], v)), corner.get((faces[1], v))
                if a is not None and b is not None and a != b and normals[a] * normals[b] < cos_tol:
                    soft = False
                    break
        edge_ids.append(it.index())
        smooth.append(soft)
        hard += not soft
        it.next()
    if unlock:
        fn.unlockFaceVertexNormals(om.MIntArray([f for f, c in enumerate(counts) for _ in range(c)]), vids)
    fn.setEdgeSmoothings(edge_ids, smooth)
    if unlock:
        fn.cleanupEdgeSmoothing()
    fn.updateSurface()
    return hard, len(smooth) - hard


KEEP_NORMALS = True   # import keeps Blender's normals exactly (locked); False: Maya recomputes them


def build_mesh(data, transform):
    """Create the mesh from read_obj() data as a shape under `transform`. Returns the shape."""
    fn = om.MFnMesh()
    pts = om.MPointArray([om.MPoint(*p) for p in data["v"]])
    us = om.MFloatArray([t[0] for t in data["vt"]])
    vs = om.MFloatArray([t[1] for t in data["vt"]])
    parent = _dag(transform).node()
    mobj = fn.create(pts, om.MIntArray(data["counts"]), om.MIntArray(data["conn"]), us, vs, parent)
    if data["vt"]:
        fn.assignUVs(om.MIntArray(data["uv_counts"]), om.MIntArray(data["uv_ids"]))
    if data["fvn"] and all(n is not None for n in data["fvn"]):
        normals = om.MVectorArray([om.MVector(*n) for n in data["fvn"]])
        face_ids = []
        for f, c in enumerate(data["counts"]):
            face_ids.extend([f] * c)
        fn.setFaceVertexNormals(normals, om.MIntArray(face_ids), om.MIntArray(data["conn"]))
    shape = om.MFnDagNode(mobj).fullPathName()
    if data["fvn"]:
        unlock_normals(shape, unlock=not KEEP_NORMALS)   # Blender's normals stay as they are

    by_mtl = {}
    for f, m in enumerate(data["face_mtl"]):
        by_mtl.setdefault(m, []).append(f)
    for m, faces in by_mtl.items():
        sg = _resolve_sg(data["mtls"][m]) if m >= 0 else "initialShadingGroup"
        cmds.sets(_face_ranges(shape, faces), edit=True, forceElement=sg)
    return shape


# ---------------------------------------------------------------- export

def _collect(nodes):
    """Transforms that carry a mesh, from the given nodes and everything below them."""
    found, seen = [], set()
    for n in cmds.ls(nodes, long=True):
        cands = [n] + (cmds.listRelatives(n, allDescendents=True, fullPath=True, type="transform") or [])
        for c in cands:
            if cmds.nodeType(c) == "mesh":
                c = cmds.listRelatives(c, parent=True, fullPath=True)[0]
            if c not in seen and _mesh_shape(c):
                seen.add(c)
                found.append(c)
    return found


def export(nodes=None, job_name=None):
    """Export meshes (default: selection, groups expand) to a new job. Returns the job folder."""
    nodes = nodes or cmds.ls(selection=True, long=True)
    transforms = _collect(nodes)
    if not transforms:
        raise RuntimeError("Nothing to export: select meshes or groups.")

    unit = cmds.currentUnit(query=True, linear=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    scene = cmds.file(query=True, sceneName=True) or "untitled"
    job_id = "%s_%s" % (stamp, job_name or os.path.splitext(os.path.basename(scene))[0])
    job_dir = os.path.join(jobs_root(), job_id)
    for sub in ("before", "after"):
        os.makedirs(os.path.join(job_dir, sub))

    ids = ["p%04d" % i for i in range(len(transforms))]
    rel = "before/asset.obj"
    ui = not cmds.about(batch=True)
    if ui:
        cmds.progressWindow(title="TT_retopo", status="Exporting %d parts" % len(ids), maxValue=len(ids))
    try:
        stats = write_obj(os.path.join(job_dir, rel), [(i, _mesh_shape(t)) for i, t in zip(ids, transforms)],
                          progress=(lambda n: cmds.progressWindow(edit=True, progress=n)) if ui else None)
    finally:
        if ui:
            cmds.progressWindow(endProgress=True)

    items = []
    for item_id, t in zip(ids, transforms):
        st = stats[item_id]
        items.append({
            "id": item_id,
            "name": t.split("|")[-1],
            "dag_path": t,
            "maya_uuid": cmds.ls(t, uuid=True)[0],
            "world_matrix": cmds.xform(t, query=True, worldSpace=True, matrix=True),
            "materials": st["materials"],
            "uv_set": st["uv_set"],
            "before": {"file": rel, "tris": st["tris"], "verts": st["verts"]},
            "status": "pending",
        })

    manifest = {
        "version": 2,
        "job_id": job_id,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "source": {"app": "maya", "version": cmds.about(version=True), "scene": scene,
                   "linear_unit": unit, "to_meters": TO_METERS[unit], "up_axis": "y"},
        "items": items,
    }
    write_manifest(job_dir, manifest)
    return job_dir


def add_to_job(nodes=None, job_dir=None):
    """Add meshes (default: selection, groups expand) to an existing job (default: the current one)
    as new pending parts, numbered after the last one, in their own OBJ. Parts already in the job
    (same Maya node) are skipped. Blender's Load / refresh imports the new Before parts.
    Returns (job folder, new ids, names skipped)."""
    job_dir = job_dir or latest_job()
    manifest = read_manifest(job_dir)
    unit = cmds.currentUnit(query=True, linear=True)
    if unit != manifest["source"]["linear_unit"]:
        raise RuntimeError("The job is in %s but this scene is in %s: switch Maya's unit first"
                           % (manifest["source"]["linear_unit"], unit))
    transforms = _collect(nodes or cmds.ls(selection=True, long=True))
    if not transforms:
        raise RuntimeError("Nothing to add: select meshes or groups.")
    known = {it["maya_uuid"] for it in manifest["items"]}
    new = [t for t in transforms if cmds.ls(t, uuid=True)[0] not in known]
    skipped = [t.split("|")[-1] for t in transforms if t not in new]
    if not new:
        return job_dir, [], skipped
    used = [int(it["id"][1:]) for it in manifest["items"] + manifest.get("removed", [])]   # removed ids stay used
    start = max(used) + 1 if used else 0
    ids = ["p%04d" % (start + i) for i in range(len(new))]
    rel = "before/add_%s.obj" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    stats = write_obj(os.path.join(job_dir, rel), [(i, _mesh_shape(t)) for i, t in zip(ids, new)])
    manifest = read_manifest(job_dir)       # re-read: Blender may have written it meanwhile
    for item_id, t in zip(ids, new):
        st = stats[item_id]
        manifest["items"].append({
            "id": item_id,
            "name": t.split("|")[-1],
            "dag_path": t,
            "maya_uuid": cmds.ls(t, uuid=True)[0],
            "world_matrix": cmds.xform(t, query=True, worldSpace=True, matrix=True),
            "materials": st["materials"],
            "uv_set": st["uv_set"],
            "before": {"file": rel, "tris": st["tris"], "verts": st["verts"]},
            "status": "pending",
        })
    write_manifest(job_dir, manifest)
    return job_dir, ids, skipped


def add_selected_ui():
    """Menu command: confirm the target job, then add the selection to it."""
    job_dir = latest_job()
    n = len(read_manifest(job_dir)["items"])
    sel = _collect(cmds.ls(selection=True, long=True))
    if not sel:
        cmds.warning("TT_retopo: select meshes or groups to add")
        return
    choice = cmds.confirmDialog(
        title="TT_retopo: Add to Current Job",
        message="Add %d selected mesh(es) to job\n%s (%d parts)?\n\nThen click the refresh icon in Blender's "
                "TT_retopo panel." % (len(sel), os.path.basename(job_dir), n),
        button=["Add", "Other Job...", "Cancel"], defaultButton="Add", cancelButton="Cancel", dismissString="Cancel")
    if choice == "Other Job...":
        picked = cmds.fileDialog2(fileMode=3, startingDirectory=os.path.dirname(job_dir), caption="Pick a TT_retopo job folder")
        if not picked:
            return
        job_dir = picked[0]
        if not os.path.isfile(os.path.join(job_dir, "manifest.json")):
            cmds.warning("TT_retopo: that folder isn't a TT_retopo job")
            return
        if scene_asset() and job_asset(job_dir) != scene_asset():
            cmds.warning("TT_retopo: that job is for %s, this scene is %s" % (job_asset(job_dir), scene_asset()))
            return
    elif choice != "Add":
        return
    job_dir, ids, skipped = add_to_job(sel, job_dir)
    msg = "Added %d part(s) to %s" % (len(ids), os.path.basename(job_dir))
    if skipped:
        msg += "; already in the job, skipped: %s" % ", ".join(skipped[:8]) + (" ..." if len(skipped) > 8 else "")
    print("TT_retopo: " + msg)
    cmds.inViewMessage(amg=msg, pos="topCenter", fade=True)


# ---------------------------------------------------------------- import into a mirrored hierarchy

TRANSFORM_ATTRS = ("translate", "rotate", "scale", "shear", "rotateOrder", "rotateAxis", "rotatePivot",
                   "rotatePivotTranslate", "scalePivot", "scalePivotTranslate", "inheritsTransform")




def _short(path):
    return path.split("|")[-1].split(":")[-1]


def _copy_transform(src, dst, top=False):
    """Give dst the same local transform values as src. The top mirrored group has a different
    parent than the original, so if the world matrices still differ, match the world matrix."""
    for a in TRANSFORM_ATTRS:
        v = cmds.getAttr("%s.%s" % (src, a))
        if isinstance(v, list):
            cmds.setAttr("%s.%s" % (dst, a), *v[0])
        else:
            cmds.setAttr("%s.%s" % (dst, a), v)
    if top:
        want = cmds.xform(src, query=True, worldSpace=True, matrix=True)
        have = cmds.xform(dst, query=True, worldSpace=True, matrix=True)
        if max(abs(a - b) for a, b in zip(want, have)) > 1e-6:
            cmds.xform(dst, worldSpace=True, matrix=want)


def _create_child(name, parent=None):
    """createNode can rename on clashes, so find the new node by diffing (parent None = top level)."""
    def kids():
        return set(cmds.listRelatives(parent, children=True, fullPath=True) or [] if parent
                   else cmds.ls(assemblies=True, long=True))
    before = kids()
    if parent:
        cmds.createNode("transform", name=name, parent=parent, skipSelect=True)
    else:
        cmds.createNode("transform", name=name, skipSelect=True)
    return (kids() - before).pop()


# The After side lives in TTR: root groups, normally just TTR:move_GRP (a mirror of the original
# move_GRP), created in the same group as that original. You may move / rotate / scale those roots: SRC_ATTR records which original group each
# one mirrors, and _at_rest() puts them back onto it while parts are added.
SRC_ATTR = "ttrSrcUuid"
LEGACY_GRP = "TTR_AFTER_GRP"   # the old wrapper group, migrated away by _migrate()


def _migrate():
    """Scenes from before: lift the groups out of |TTR_AFTER_GRP, and move After roots that sit at the
    top level into the same group as the original they mirror (beside the Before). Both keep where they
    are in the world, including any offset you gave them. Roots you put inside some other group stay."""
    old = "|" + LEGACY_GRP
    if cmds.objExists(old):
        for c in cmds.listRelatives(old, children=True, fullPath=True, type="transform") or []:
            top = cmds.ls(cmds.parent(c, world=True), long=True)[0]
            if not cmds.attributeQuery(SRC_ATTR, node=top, exists=True):
                src = _source_of(top)
                if src:
                    _set_tag(top, SRC_ATTR, _uuid(src))
        if not cmds.listRelatives(old, children=True):
            cmds.delete(old)
    for top in cmds.ls(NAMESPACE + ":*", assemblies=True, long=True) or []:
        if not cmds.attributeQuery(SRC_ATTR, node=top, exists=True):
            continue
        src = _by_uuid(cmds.getAttr(top + "." + SRC_ATTR))
        group = cmds.listRelatives(src, parent=True, fullPath=True) if src else None
        if group and not _in_after(group[0]):
            cmds.parent(top, group[0])


def _source_of(root):
    """The original group a mirrored top group stands for, found through any part below it."""
    depth = root.count("|")
    for t in cmds.listRelatives(root, allDescendents=True, fullPath=True, type="transform") or []:
        if not cmds.attributeQuery("ttrOrigUuid", node=t, exists=True):
            continue
        orig = _by_uuid(cmds.getAttr(t + ".ttrOrigUuid"))
        if not orig:
            continue
        mine = [_short(p) for p in t.split("|")[1:]]
        theirs = orig.split("|")
        # align the two paths on their ends: root sits (len(mine) - 1) levels above the part
        up = len(mine) - 1
        if len(theirs) - 1 > up and _short(theirs[-1 - up]) == _short(root):
            return "|".join(theirs[:len(theirs) - up])
    return None


def _after_roots():
    """The top-most TTR: groups, wherever you put them (top level, or e.g. next to the original
    move_GRP inside the asset). Only groups that mirror an original group or hold tagged parts."""
    _migrate()
    roots = []
    for n in cmds.ls(NAMESPACE + ":*", type="transform", long=True) or []:
        above = n.split("|")[1:-1]
        if any(p.startswith(NAMESPACE + ":") or p == LEGACY_GRP for p in above):
            continue
        if cmds.attributeQuery(SRC_ATTR, node=n, exists=True) or cmds.attributeQuery("ttrOrigUuid", node=n, exists=True) \
                or (cmds.ls(n + "|*", type="transform") and _has_tagged(n)):
            roots.append(n)
    return roots


def _has_tagged(node):
    return any(cmds.attributeQuery("ttrOrigUuid", node=t, exists=True)
               for t in cmds.listRelatives(node, allDescendents=True, fullPath=True, type="transform") or [])


def _in_after(node):
    return any(p.startswith(NAMESPACE + ":") or p == LEGACY_GRP for p in node.split("|"))


class _at_rest(object):
    """While adding parts: every After root sits exactly on the original group it mirrors; afterwards
    it goes back to wherever you had put it (move, rotate, scale; Side by Side's shift too)."""

    def __enter__(self):
        self.saved = []
        for r in _after_roots():
            src = _by_uuid(cmds.getAttr(r + "." + SRC_ATTR)) if cmds.attributeQuery(SRC_ATTR, node=r, exists=True) else None
            if src:
                self.saved.append((r, cmds.xform(r, query=True, worldSpace=True, matrix=True)))
                cmds.xform(r, worldSpace=True, matrix=cmds.xform(src, query=True, worldSpace=True, matrix=True))
        return self

    def __exit__(self, *exc):
        for r, m in self.saved:
            if cmds.objExists(r):
                cmds.xform(r, worldSpace=True, matrix=m)
        return False


def _chain_start(parts, shorts):
    """Index of the original group a new After root mirrors, so the root is created next to it (same
    parent as the Before): move_GRP when it's on the path; else the group on the path that sits next
    to a move_GRP (e.g. gr_stage_blower_GRP beside move_GRP in aerzen_gr_01_GEO); else the part's own
    group. len(parts) means the part sits right in move_GRP's parent: no group to mirror."""
    if MIRROR_FROM in shorts:
        return shorts.index(MIRROR_FROM)
    for i in range(len(parts)):
        grp = "|" + "|".join(parts[:i + 1])
        if any(_short(c) == MIRROR_FROM for c in cmds.listRelatives(grp, children=True, fullPath=True) or []):
            return i + 1
    return max(len(parts) - 1, 0)


def _mirror_chain(orig_path):
    """Create (or reuse) TTR:<group>|TTR:<group>|... matching the original's parent groups. The top
    one (the After root) always shares its parent with the original group it mirrors (_chain_start),
    e.g. TTR:move_GRP next to move_GRP. Returns the group the part goes in. Call inside _at_rest()."""
    if not cmds.namespace(exists=":" + NAMESPACE):
        cmds.namespace(add=NAMESPACE)
    _migrate()
    parts = orig_path.split("|")[1:-1]
    shorts = [_short(p) for p in parts]
    start = _chain_start(parts, shorts)
    if start >= len(parts):          # the part sits next to move_GRP itself: its After part does too
        return "|" + "|".join(parts) if parts else None
    # an After root that mirrors a group further down this path (e.g. TTR:gr_stage_blower_GRP you
    # placed yourself) wins: the chain continues below it instead of mirroring from the top
    by_src = {cmds.getAttr(r + "." + SRC_ATTR): r for r in _after_roots()
              if cmds.attributeQuery(SRC_ATTR, node=r, exists=True)}
    for i in range(len(parts) - 1, start, -1):
        grp = "|" + "|".join(parts[:i + 1])
        if cmds.objExists(grp) and _uuid(grp) in by_src:
            start = i
            break
    parent = None
    for i in range(start, len(parts)):
        src = "|" + "|".join(parts[:i + 1])
        if i == start:
            # reuse the After root that mirrors this group, wherever you moved it in the outliner
            uid = _uuid(src) if cmds.objExists(src) else None
            roots = _after_roots()
            same = [r for r in roots if uid and cmds.attributeQuery(SRC_ATTR, node=r, exists=True)
                    and cmds.getAttr(r + "." + SRC_ATTR) == uid] or \
                   [r for r in roots if _short(r) == shorts[i]]
            if same:
                parent = same[0]
                continue
        if i == start:
            # a new After root goes in the same group as the original it mirrors (beside the Before)
            parent = "|" + "|".join(parts[:i]) if i > 0 and cmds.objExists("|" + "|".join(parts[:i])) else None
        path = "%s|%s:%s" % (parent or "", NAMESPACE, shorts[i])
        if not cmds.objExists(path):
            path = _create_child("%s:%s" % (NAMESPACE, shorts[i]), parent)
            if cmds.objExists(src):
                _copy_transform(src, path, top=(i == start))
                if i == start:
                    _set_tag(path, SRC_ATTR, _uuid(src))
        parent = path
    return parent


def reimport_ui():
    """Re-import Current Job, after a confirmation: it replaces every part with Blender's version."""
    job_dir = latest_job()
    n = sum(1 for _ in _items(read_manifest(job_dir), statuses=("exported", "imported")))
    answer = cmds.confirmDialog(
        title="Re-import Current Job?",
        message="This replaces all %d part(s) of %s with Blender's version.\n\n"
                "Every change you made to them in Maya (shape, UVs, materials) is lost.\n"
                "To bring in only some parts, select them and use Replace Selected with Blender's Version."
                % (n, os.path.basename(job_dir)),
        button=["Re-import All", "Cancel"], defaultButton="Cancel", cancelButton="Cancel", dismissString="Cancel",
        icon="warning")
    if answer != "Re-import All":
        print("TT_retopo: Re-import cancelled")
        return []
    return import_approved(job_dir, reimport=True)


def replace_selected(nodes=None):
    """Replace the selected After parts (or the After parts of selected originals) with the version
    Blender sent last, even if they look edited in Maya. Each keeps its name and place."""
    sel = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    uids = set()
    for n in sel:
        if cmds.attributeQuery("ttrOrigUuid", node=n, exists=True):
            uids.update(_orig_uuids(n))
        else:
            uids.add(_uuid(n))
    job_dir = latest_job()
    ids = {it["id"] for it in read_manifest(job_dir)["items"]
           if it["maya_uuid"] in uids and it.get("rt_file") and it["status"] in ("exported", "imported")}
    if not ids:
        cmds.warning("TT_retopo: none of the selected parts has a Blender version in the current job")
        return []
    return import_approved(job_dir, reimport=True, ids=ids)


def remove_from_job(nodes=None, job_dir=None, ask=True):
    """Take the selected parts (originals, or After parts for the originals they replace) out of the
    current job: their entries leave the manifest (a short record stays in manifest["removed"], so
    their ids aren't reused). Blender deletes their objects at its next Refresh. Nothing in this scene
    changes. Returns the names removed."""
    sel = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    uids = set()
    for n in sel:
        if cmds.attributeQuery("ttrOrigUuid", node=n, exists=True):
            uids.update(_orig_uuids(n))
        else:
            uids.add(_uuid(n))
    job_dir = job_dir or latest_job()
    m = read_manifest(job_dir)
    gone = [it for it in m["items"] if it.get("maya_uuid") in uids]
    if not gone:
        cmds.warning("TT_retopo: none of the selected parts is in job %s" % os.path.basename(job_dir))
        return []
    names = [it["name"] for it in gone]
    if ask and not cmds.about(batch=True) and cmds.confirmDialog(
            title="TT_retopo: Remove from Job",
            message="Remove %d part(s) from job %s?\n\n%s%s\n\nBlender deletes them at its next Refresh; this "
                    "scene doesn't change.\nIt can't be undone, but Add Selected to Current Job brings a part "
                    "back." % (len(gone), os.path.basename(job_dir), ", ".join(names[:6]),
                               " ..." if len(names) > 6 else ""),
            button=["Remove", "Cancel"], defaultButton="Cancel", cancelButton="Cancel",
            dismissString="Cancel", icon="warning") != "Remove":
        return []
    ids = {it["id"] for it in gone}
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    m["items"] = [it for it in m["items"] if it["id"] not in ids]
    m.setdefault("removed", []).extend({"id": it["id"], "name": it["name"], "dag_path": it.get("dag_path"),
                                        "maya_uuid": it.get("maya_uuid"), "status": it.get("status"),
                                        "removed": stamp} for it in gone)
    write_manifest(job_dir, m)
    print("TT_retopo: removed from %s: %s (click Refresh in Blender's TT_retopo panel)"
          % (os.path.basename(job_dir), ", ".join(names)))
    return names


def import_approved(job_dir=None, reimport=False, ids=None):
    """Import meshes sent from Blender into |TTR:move_GRP, mirroring each original's hierarchy.

    Without reimport: parts with no realtime mesh in this scene are imported (also ones imported into a
    scene that wasn't saved), and a part sent again from Blender replaces its realtime mesh here only if
    you haven't edited that mesh in Maya (shape or UVs, see _untouched); edited ones are kept and listed.
    reimport=True replaces every part's realtime mesh with Blender's, discarding Maya edits.
    Returns the created transforms.
    """
    job_dir = job_dir or latest_job()
    manifest = read_manifest(job_dir)
    rest = _at_rest().__enter__()
    created, kept = [], []
    files = {}
    earlier = {}                                   # original uuid -> parts imported before, from any job
    for t in _imported():
        earlier.setdefault(cmds.getAttr(t + ".ttrOrigUuid"), []).append(t)
    # Duplicating or extracting from one of our nodes in Maya copies its tags. Only the node we imported
    # (recorded by its Maya UUID) is ours to replace; your copies are left alone.
    recorded = {(it.get("maya") or {}).get("opt_uuid") for it in manifest["items"]} - {None}
    for uid, nodes in earlier.items():
        ours = [n for n in nodes if cmds.ls(n, uuid=True)[0] in recorded]
        if ours or len(nodes) > 1:
            earlier[uid] = ours or [n for n in nodes if n.split("|")[-1].startswith(NAMESPACE + ":")][:1]
    todo = list(_items(manifest, ids=ids, statuses=("exported", "imported")))
    older = {"_ids": {it["id"] for it in todo if it["status"] == "exported"}}   # fingerprint cache
    try:
        for it in todo:
            if not reimport and it["maya_uuid"] in earlier:
                if it["status"] != "exported":
                    continue                        # already here, nothing newer
                if not all(_untouched(n, it, job_dir, older) for n in earlier[it["maya_uuid"]] if cmds.objExists(n)):
                    kept.append(_short(it["name"]))  # you edited it in Maya: yours stays
                    continue
            path = os.path.join(job_dir, it["rt_file"])
            if path not in files:
                files[path] = read_obj(path)       # one realtime file holds many parts
            orig = _by_uuid(it["maya_uuid"])
            # the original's own visibility: an earlier import knows it, the live value may be a toggle's
            orig_vis = bool(cmds.getAttr(orig + ".visibility")) if orig else True
            name, place = "%s:%s" % (NAMESPACE, _short(it["name"])), None
            for old in earlier.pop(it["maya_uuid"], []):
                if cmds.objExists(old):
                    orig_vis = bool(cmds.getAttr(old + ".ttrOrigVis"))
                    # the new mesh takes the old one's name and place, so your renames survive
                    name, place = old.split("|")[-1], old.rsplit("|", 1)[0] or None
                    cmds.delete(old)
            parent = place if place and cmds.objExists(place) else _mirror_chain(orig or it["dag_path"])
            t = _create_child(name, parent)
            shape = build_mesh(files[path][it["id"]], t)
            renamed = name != "%s:%s" % (NAMESPACE, _short(it["name"]))
            orig_shape = _mesh_shape(orig) if orig else None
            cmds.rename(shape, "%sShape" % name if renamed or not orig_shape
                        else "%s:%s" % (NAMESPACE, _short(orig_shape)))
            if orig:
                _copy_transform(orig, t)
                if place:          # a group of your own: match the original's world spot (roots are at rest)
                    cmds.xform(t, worldSpace=True, matrix=cmds.xform(orig, query=True, worldSpace=True, matrix=True))
            else:
                cmds.xform(t, worldSpace=True, matrix=it["world_matrix"])
            # tags live on our node only, so toggling works without the job folder
            cmds.addAttr(t, longName="ttrOrigUuid", dataType="string")
            cmds.setAttr(t + ".ttrOrigUuid", it["maya_uuid"], type="string")
            cmds.addAttr(t, longName="ttrOrigVis", attributeType="bool")
            cmds.setAttr(t + ".ttrOrigVis", orig_vis)
            cmds.addAttr(t, longName="ttrJob", dataType="string")
            cmds.setAttr(t + ".ttrJob", manifest["job_id"], type="string")
            cmds.addAttr(t, longName=SIG_ATTR, dataType="string")
            cmds.setAttr(t + "." + SIG_ATTR, json.dumps(_mesh_sig(_mesh_shape(t))), type="string")
            it["status"] = "imported"
            it["maya"] = {"opt_uuid": cmds.ls(t, uuid=True)[0], "path": t,
                          "imported": datetime.datetime.now().isoformat(timespec="seconds")}
            created.append(t)
    finally:
        rest.__exit__()
        write_manifest(job_dir, manifest)
    if created:
        show(cmds.optionVar(query="ttrView") if cmds.optionVar(exists="ttrView") else "after")
    if kept:
        cmds.warning("TT_retopo: %d part(s) sent again from Blender were kept as they are, because you edited "
                     "them in Maya (Re-import Current Job replaces them anyway): %s"
                     % (len(kept), ", ".join(kept[:10]) + (" ..." if len(kept) > 10 else "")))
    return created


# ---------------------------------------------------------------- toggling

def _set_vis(node, value):
    try:
        cmds.setAttr(node + ".visibility", value)
    except RuntimeError:
        pass  # locked or connected visibility: leave as is


def _imported():
    found = []
    for root in _after_roots():
        found += [t for t in [root] + (cmds.listRelatives(root, allDescendents=True, fullPath=True,
                                                            type="transform") or [])
                  if cmds.attributeQuery("ttrOrigUuid", node=t, exists=True)]
    return found


EXTRA_ATTR = "ttrOrigExtra"   # on our node: JSON list of further originals it replaces (set by Retag)


def _orig_uuids(t):
    """The originals our node replaces: ttrOrigUuid, plus any Retag added."""
    uids = [cmds.getAttr(t + ".ttrOrigUuid")]
    if cmds.attributeQuery(EXTRA_ATTR, node=t, exists=True):
        uids += json.loads(cmds.getAttr(t + "." + EXTRA_ATTR) or "[]")
    return [u for u in uids if u]


def _orig_nodes(t):
    return [n for n in (_by_uuid(u) for u in _orig_uuids(t)) if n]


def _set_tag(node, attr, value, kind="string"):
    if not cmds.attributeQuery(attr, node=node, exists=True):
        if kind == "string":
            cmds.addAttr(node, longName=attr, dataType="string")
        else:
            cmds.addAttr(node, longName=attr, attributeType=kind)
    if kind == "string":
        cmds.setAttr(node + "." + attr, value, type="string")
    else:
        cmds.setAttr(node + "." + attr, value)


def _center(node):
    bb = cmds.exactWorldBoundingBox(node)
    return [(bb[i] + bb[i + 3]) / 2 for i in range(3)]


def retag(nodes=None):
    """Fix the link between After parts and the originals they replace. Select the After
    part(s) and their original(s), then run:
    - one After part: it replaces all selected originals (e.g. several parts you merged);
    - several After parts: each original goes to the After part with the same name (ignoring TTR:),
      otherwise to the nearest one.
    Only our nodes get tags; in the jobs, an imported/kept item of an original points at its new part.
    Returns {after part: [originals]}."""
    sel = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    _migrate()
    sel = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    afters = [n for n in sel if _in_after(n)]
    origs = [n for n in sel if not _in_after(n)]
    if not afters or not origs:
        cmds.warning("TT_retopo Retag: select the After part(s) (under TTR:move_GRP) together with their original(s)")
        return {}
    pairs = {a: [] for a in afters}
    if len(afters) == 1:
        pairs[afters[0]] = origs
    else:
        by_name = {}
        for a in afters:
            by_name.setdefault(_short(a), []).append(a)
        for o in origs:
            same = by_name.get(_short(o))
            if same and len(same) == 1:
                pairs[same[0]].append(o)
            else:
                c = _center(o)
                pairs[min(afters, key=lambda a: sum((x - y) ** 2 for x, y in zip(_center(a), c)))].append(o)
    # an original can only belong to one After part: drop it from parts not selected here
    moved = {_uuid(o) for os_ in pairs.values() for o in os_}
    jobs = _job_items(moved)
    mode = cmds.optionVar(query="ttrView") if cmds.optionVar(exists="ttrView") else "both"
    show("both")          # originals that lose their link must not stay hidden by a toggle
    cmds.undoInfo(openChunk=True, chunkName="TT_retopo retag")
    touched = {}
    try:
        for t in _imported():
            if t in pairs:
                continue
            uids = _orig_uuids(t)
            if set(uids) & moved:
                left = [u for u in uids if u not in moved]
                cmds.setAttr(t + ".ttrOrigUuid", left[0] if left else "", type="string")
                _set_tag(t, EXTRA_ATTR, json.dumps(left[1:]))
        for a, os_ in pairs.items():
            if not os_:
                continue
            uids = [_uuid(o) for o in os_]
            _set_tag(a, "ttrOrigUuid", uids[0])
            _set_tag(a, EXTRA_ATTR, json.dumps(uids[1:]))
            _set_tag(a, "ttrOrigVis", True, "bool")
            job = ""
            for u in uids:
                for jd, m, it in jobs.get(u, []):
                    if it["status"] in ("imported", "kept"):
                        it.setdefault("maya", {}).update(opt_uuid=_uuid(a), path=a)
                        touched[jd] = m
                        job = job or m["job_id"]
            _set_tag(a, "ttrJob", job or (cmds.getAttr(a + ".ttrJob") if cmds.attributeQuery("ttrJob", node=a, exists=True) else ""))
    finally:
        for jd, m in touched.items():
            write_manifest(jd, m)
        cmds.undoInfo(closeChunk=True)
    show(mode)
    for a, os_ in pairs.items():
        print("TT_retopo Retag: %s <- %s" % (_short(a), ", ".join(_short(o) for o in os_) or "nothing"))
    return pairs


ROOT_VIS = "ttrRootVis"   # optionVar: {uuid: visibility} of original top groups hidden by 'after_only'


def _hide_original_roots(hide):
    """Hide the original asset around the After parts, or put back the saved visibility. That's the
    top-level groups the originals live in; when an After root sits inside one of them (e.g. next to
    the original move_GRP), only the branches beside it are hidden. Saved in an optionVar, so nothing
    is stored on your nodes."""
    saved = json.loads(cmds.optionVar(query=ROOT_VIS)) if cmds.optionVar(exists=ROOT_VIS) else {}
    if hide:
        tops = set()
        for t in _imported():
            for orig in _orig_nodes(t):
                tops.add("|" + orig.split("|")[1])
        after = _after_roots()
        roots = []

        def walk(n):
            if any(a == n or a.startswith(n + "|") for a in after):
                if n not in after:
                    for c in cmds.listRelatives(n, children=True, fullPath=True, type="transform") or []:
                        walk(c)
            else:
                roots.append(n)
        for top in tops:
            walk(top)
        for r in roots:
            saved.setdefault(cmds.ls(r, uuid=True)[0], bool(cmds.getAttr(r + ".visibility")))
            _set_vis(r, False)
        cmds.optionVar(stringValue=(ROOT_VIS, json.dumps(saved)))
    elif saved:
        for uid, vis in saved.items():
            node = _by_uuid(uid)
            if node:
                _set_vis(node, vis)
        cmds.optionVar(remove=ROOT_VIS)


def _source_groups():
    """[(After root, the original group it mirrors)], e.g. (TTR:move_GRP, move_GRP)."""
    out = []
    for r in _after_roots():
        src = _by_uuid(cmds.getAttr(r + "." + SRC_ATTR)) if cmds.attributeQuery(SRC_ATTR, node=r, exists=True) else None
        src = src or _source_of(r)
        if src:
            out.append((r, src))
    return out


def _restore_parts():
    """Undo per-part hiding from the 'after' mode (and older toggles): each original gets back the
    visibility it had when its After part came in."""
    for t in _imported():
        for orig in _orig_nodes(t):
            _set_vis(orig, cmds.getAttr(t + ".ttrOrigVis"))


def show(mode="both"):
    """'before': the original group(s) shown, the After root(s) hidden; 'after_only': the other way
    round. Both only switch those top groups (e.g. move_GRP and TTR:move_GRP), never single parts.
    'after': optimized parts in place of their originals, the rest of the asset stays (per part, for
    Select Parts Not in After). 'both': everything shown."""
    prev = cmds.optionVar(query="ttrView") if cmds.optionVar(exists="ttrView") else "both"
    _hide_original_roots(False)                 # scenes toggled by the older After Only
    if mode == "after":
        for root, src in _source_groups():          # the asset back on, then parts swapped one by one
            _set_vis(src, True)
            if root.startswith(src + "|"):
                for c in cmds.listRelatives(src, children=True, fullPath=True, type="transform") or []:
                    _set_vis(c, True)
        for t in _imported():
            for orig in _orig_nodes(t):
                _set_vis(orig, False)
        for root in _after_roots():
            _set_vis(root, True)
    else:
        if mode == "both" or prev == "after" or not cmds.optionVar(exists="ttrTopToggle"):
            _restore_parts()                    # once after per-part toggling, then never again
            cmds.optionVar(intValue=("ttrTopToggle", 1))
        for root, src in _source_groups():
            inside = root.startswith(src + "|")     # an After root you put inside the original group
            if inside:                              # then hide the original's other branches instead
                for c in cmds.listRelatives(src, children=True, fullPath=True, type="transform") or []:
                    if not (root == c or root.startswith(c + "|")):
                        _set_vis(c, mode != "after_only")
                _set_vis(src, True)
            else:
                _set_vis(src, mode != "after_only")
            _set_vis(root, mode != "before")
        for root in _after_roots():                 # a single After part next to its original
            if cmds.attributeQuery("ttrOrigUuid", node=root, exists=True):
                for orig in _orig_nodes(root):
                    _set_vis(orig, mode != "after_only")
                _set_vis(root, mode != "before")
    cmds.optionVar(stringValue=("ttrView", mode))
    return mode


SIDE_ATTR = "ttrSideOffset"   # on an After root: the world X shift Side by Side gave it


def _mesh_bbox(node):
    """World bounding box of the mesh shapes you see under node. Maya's own box of a group also counts
    hidden intermediate shapes (construction history), which can hold stray points far away."""
    boxes = [cmds.exactWorldBoundingBox(m) for m in cmds.listRelatives(node, allDescendents=True, fullPath=True,
                                                                         type="mesh") or []
             if not cmds.getAttr(m + ".intermediateObject")]
    if not boxes:
        return cmds.exactWorldBoundingBox(node)
    return [min(b[i] for b in boxes) for i in range(3)] + [max(b[i] for b in boxes) for i in range(3, 6)]


def side_by_side():
    """Toggle: move each After root (TTR:move_GRP) sideways next to its original, both shown, or move it
    back by the same amount. Only our root moves; your originals stay put. Returns True when apart."""
    pairs = _source_groups()
    apart = any(cmds.attributeQuery(SIDE_ATTR, node=r, exists=True) for r, _s in pairs)
    for root, src in pairs:
        pos = cmds.xform(root, query=True, worldSpace=True, translation=True)
        if apart:
            if cmds.attributeQuery(SIDE_ATTR, node=root, exists=True):
                dx = cmds.getAttr(root + "." + SIDE_ATTR)
                cmds.xform(root, worldSpace=True, translation=(pos[0] - dx, pos[1], pos[2]))
                cmds.deleteAttr(root + "." + SIDE_ATTR)
        else:
            bb = _mesh_bbox(src)
            dx = (bb[3] - bb[0]) * 1.15 or 1.0
            cmds.xform(root, worldSpace=True, translation=(pos[0] + dx, pos[1], pos[2]))
            _set_tag(root, SIDE_ATTR, dx, kind="double")
    if not apart:
        show("both")
    return not apart


def toggle():
    """Flip between before and after."""
    cur = cmds.optionVar(query="ttrView") if cmds.optionVar(exists="ttrView") else "both"
    return show("before" if cur in ("after", "after_only") else "after_only")


def _before_save(*_args):
    # never save the scene with originals hidden by a toggle
    if cmds.optionVar(exists="ttrView") and cmds.optionVar(query="ttrView") != "both":
        show("both")


def install_save_guard():
    import __main__
    old = getattr(__main__, "_ttr_save_cb", None)
    if old is not None:
        om.MMessage.removeCallback(old)
    __main__._ttr_save_cb = om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeSave, _before_save)


def discard(job_dir=None, ids=None):
    """Delete imported optimized meshes of a job and any mirror groups left empty."""
    job_dir = job_dir or latest_job()
    manifest = read_manifest(job_dir)
    for it in _items(manifest, ids=ids, statuses=("imported",)):
        opt = _by_uuid(it["maya"].get("opt_uuid"))
        if opt:
            for orig in _orig_nodes(opt):
                _set_vis(orig, cmds.getAttr(opt + ".ttrOrigVis"))
            cmds.delete(opt)
        it["status"] = "discarded"
    write_manifest(job_dir, manifest)
    _prune_empty_groups()


def _prune_empty_groups():
    for root in _after_roots():
        groups = cmds.listRelatives(root, allDescendents=True, fullPath=True, type="transform") or []
        for g in sorted(groups, key=lambda p: -p.count("|")) + [root]:
            if cmds.objExists(g) and not cmds.listRelatives(g, children=True):
                cmds.delete(g)


# ---------------------------------------------------------------- parts kept as they are

KEPT_ATTR = "ttrKept"          # on our copy of an original that needed no retopo
KEEPABLE = ("pending", "redo", "done", "flagged", "approved", "rejected")   # job statuses Keep may override


def _uuid(node):
    return cmds.ls(node, uuid=True)[0]


def _covered():
    """Original uuids that already have an After part (a realtime mesh or a kept copy)."""
    return {u for t in _imported() for u in _orig_uuids(t)}


def _asset_roots():
    """Top groups the originals of the After parts live in."""
    roots = set()
    for t in _imported():
        orig = _by_uuid(cmds.getAttr(t + ".ttrOrigUuid"))
        if orig:
            roots.add("|" + orig.split("|")[1])
    return sorted(roots)


def _toggled_vis():
    """{uuid: visibility to assume} for groups the toggles switch: saved ones, and the original groups
    Before / After Only switch (they count as on)."""
    toggled = json.loads(cmds.optionVar(query=ROOT_VIS)) if cmds.optionVar(exists=ROOT_VIS) else {}
    for _r, src in _source_groups():
        toggled.setdefault(_uuid(src), True)
    return toggled


def _shown_by_you(node, root, toggled=None):
    """Visible apart from the toggles: every node below the top group is on. The top group, groups
    After Only hid (their own visibility is saved in ROOT_VIS) and originals with an After part are
    switched by Before/After, so their current visibility doesn't count."""
    toggled = toggled if toggled is not None else _toggled_vis()
    parts = node.split("|")
    for i in range(len(parts), 2, -1):
        n = "|".join(parts[:i])
        uid = _uuid(n)
        vis = toggled[uid] if uid in toggled else cmds.getAttr(n + ".visibility")
        if not vis:
            return False
    return True


def not_in_after(roots=None):
    """Original mesh transforms with no After part yet: no realtime mesh and not kept as is.
    Searched under the top groups of the parts already there (or `roots`); parts you hid are skipped."""
    covered = _covered()
    toggled = _toggled_vis()
    found = []
    for root in roots or _asset_roots():
        for sh in cmds.listRelatives(root, allDescendents=True, fullPath=True, type="mesh") or []:
            if cmds.getAttr(sh + ".intermediateObject"):
                continue
            t = cmds.listRelatives(sh, parent=True, fullPath=True)[0]
            if _in_after(t):
                continue                     # an After root you placed inside the asset
            if t not in found and _uuid(t) not in covered and _shown_by_you(t, root, toggled):
                found.append(t)
    return found


def _job_items(uids):
    """{original uuid: [(job_dir, manifest, item)]} for every job that holds the part."""
    out = {}
    for jd in all_jobs():
        try:
            m = read_manifest(jd)
        except (OSError, ValueError):
            continue
        for it in m["items"]:
            if it.get("maya_uuid") in uids:
                out.setdefault(it["maya_uuid"], []).append((jd, m, it))
    return out


def select_not_in_after():
    """Show the remaining originals next to the realtime parts and select them, to review before
    Keep Selected As Is. Prints them grouped by their status in the jobs."""
    parts = not_in_after()
    show("after")                    # realtime parts in place of their originals, the rest visible
    cmds.select(parts, replace=True) if parts else cmds.select(clear=True)
    jobs = _job_items({_uuid(p) for p in parts})
    by = {}
    for p in parts:
        st = sorted({it["status"] for _jd, _m, it in jobs.get(_uuid(p), [])}) or ["not in any job"]
        by.setdefault(", ".join(st), []).append(_short(p))
    print("\nTT_retopo: %d original part(s) with nothing in After yet:" % len(parts))
    for st, names in sorted(by.items(), key=lambda kv: -len(kv[1])):
        print("  %-22s %4d  %s" % (st, len(names), ", ".join(names[:8]) + (" ..." if len(names) > 8 else "")))
    cmds.inViewMessage(amg="<b>%d part(s) not in After yet</b> selected<br>deselect the ones that still need "
                           "retopo, then TT_retopo > Keep Selected As Is" % len(parts),
                       pos="topCenter", fade=True, fadeStayTime=5000)
    return parts


def keep_as_is(nodes=None):
    """Copy originals that need no retopo into the After hierarchy (mirrored like imported parts, with their
    own materials), so After shows the complete asset. The originals stay untouched; in every job
    that holds the part it becomes 'kept', so Blender lists it as done and won't send a replacement.
    Returns the copies."""
    nodes = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    covered = _covered()
    todo = [n for n in nodes if not _in_after(n) and _uuid(n) not in covered]
    jobs = _job_items({_uuid(n) for n in todo})
    rest = _at_rest().__enter__()
    created, touched = [], {}
    now = datetime.datetime.now().isoformat(timespec="seconds")
    cmds.undoInfo(openChunk=True, chunkName="TT_retopo keep as is")
    try:
        for orig in todo:
            uid = _uuid(orig)
            parent = _mirror_chain(orig)
            dup = cmds.duplicate(orig, returnRootsOnly=True, renameChildren=True)[0]
            dup = cmds.ls(dup, long=True)[0]
            for c in cmds.listRelatives(dup, children=True, fullPath=True) or []:
                # only the part itself: no child parts, no leftover intermediate shapes
                if cmds.nodeType(c) != "mesh" or cmds.getAttr(c + ".intermediateObject"):
                    cmds.delete(c)
            dup = cmds.ls(cmds.parent(dup, parent), long=True)[0]
            dup = cmds.ls(cmds.rename(dup, "%s:%s" % (NAMESPACE, _short(orig))), long=True)[0]
            shape = _mesh_shape(dup)
            orig_shape = _mesh_shape(orig)
            cmds.rename(shape, "%s:%s" % (NAMESPACE, _short(orig_shape) if orig_shape else _short(dup) + "Shape"))
            _copy_transform(orig, dup)
            _set_vis(dup, True)
            entries = [e for e in jobs.get(uid, []) if e[2]["status"] in KEEPABLE]
            cmds.addAttr(dup, longName="ttrOrigUuid", dataType="string")
            cmds.setAttr(dup + ".ttrOrigUuid", uid, type="string")
            cmds.addAttr(dup, longName="ttrOrigVis", attributeType="bool")
            cmds.setAttr(dup + ".ttrOrigVis", True)
            cmds.addAttr(dup, longName="ttrJob", dataType="string")
            cmds.setAttr(dup + ".ttrJob", entries[0][1]["job_id"] if entries else "", type="string")
            cmds.addAttr(dup, longName=KEPT_ATTR, attributeType="bool")
            cmds.setAttr(dup + "." + KEPT_ATTR, True)
            cmds.addAttr(dup, longName=SIG_ATTR, dataType="string")
            cmds.setAttr(dup + "." + SIG_ATTR, json.dumps(_mesh_sig(_mesh_shape(dup))), type="string")
            for jd, m, it in entries:
                it["kept_from"] = it["status"]
                it["status"] = "kept"
                it["maya"] = {"opt_uuid": _uuid(dup), "path": dup, "kept": now}
                touched[jd] = m
            created.append(dup)
    finally:
        rest.__exit__()
        for jd, m in touched.items():
            write_manifest(jd, m)
        cmds.undoInfo(closeChunk=True)
    if created:
        show(cmds.optionVar(query="ttrView") if cmds.optionVar(exists="ttrView") else "after")
    skipped = len(nodes) - len(todo)
    print("TT_retopo: kept %d part(s) as they are%s%s" % (
        len(created), "; %d already had an After part" % skipped if skipped else "",
        "; marked 'kept' in %d job(s), press Refresh in Blender" % len(touched) if touched else ""))
    return created


def unkeep(nodes=None):
    """Undo Keep As Is for the selected parts (a kept copy or its original): delete the copy and give
    the part back the status it had in its jobs."""
    sel = _collect(nodes or cmds.ls(selection=True, long=True) or [])
    uids = set()
    for n in sel:
        if cmds.attributeQuery(KEPT_ATTR, node=n, exists=True):
            uids.add(cmds.getAttr(n + ".ttrOrigUuid"))
        else:
            uids.add(_uuid(n))
    copies = [t for t in _imported() if cmds.attributeQuery(KEPT_ATTR, node=t, exists=True)
              and cmds.getAttr(t + ".ttrOrigUuid") in uids]
    for t in copies:
        for orig in _orig_nodes(t):
            _set_vis(orig, True)
        cmds.delete(t)
    touched = {}
    for entries in _job_items(uids).values():
        for jd, m, it in entries:
            if it["status"] == "kept":
                it["status"] = it.pop("kept_from", "pending")
                it.pop("maya", None)
                touched[jd] = m
    for jd, m in touched.items():
        write_manifest(jd, m)
    _prune_empty_groups()
    print("TT_retopo: removed %d kept copy(ies)" % len(copies))
    return len(copies)


# ---------------------------------------------------------------- menu and shelf

def _cmd(body):
    here = os.path.dirname(os.path.abspath(__file__))
    return ("import sys\np = r'%s'\nif p not in sys.path: sys.path.insert(0, p)\n"
            "import maya.cmds as cmds\nimport tt_retopo_maya as ttr\n%s" % (here, body))


# ---------------------------------------------------------------- Blender file for this scene

BLENDER_VAR = "ttrBlenderExe"   # optionVar: blender.exe to use (missing = newest one with TT_retopo)

_BLEND_SCRIPT = r'''
import bpy, json, sys
path, job = sys.argv[sys.argv.index("--") + 1:][:2]
for o in list(bpy.data.objects):        # the startup file's cube, camera and light
    bpy.data.objects.remove(o)
bpy.ops.wm.save_as_mainfile(filepath=path)
info = {"saved": path}
if job:
    try:
        import tt_retopo.core as core
        r = core.load_job(job)
        bpy.context.scene.ttr_job_path = r["job_dir"]
        info.update(r)
        bpy.ops.wm.save_mainfile()
    except Exception as ex:
        info["load_error"] = str(ex)
print("TTR_BLEND " + json.dumps(info), flush=True)
'''


def find_blender():
    """blender.exe: the one set in optionVar ttrBlenderExe, else the newest installed Blender that has
    the TT_retopo add-on in its user folder (else the newest Blender)."""
    if cmds.optionVar(exists=BLENDER_VAR) and os.path.isfile(cmds.optionVar(query=BLENDER_VAR)):
        return cmds.optionVar(query=BLENDER_VAR)

    def version(path):
        m = re.search(r"Blender (\d+)\.(\d+)", path)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    exes = sorted(glob.glob(os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                                         "Blender Foundation", "Blender *", "blender.exe")), key=version, reverse=True)
    if not exes:
        raise RuntimeError("Blender not found: set its path with "
                           "cmds.optionVar(stringValue=('%s', r'C:\\...\\blender.exe'))" % BLENDER_VAR)
    appdata = os.path.join(os.environ.get("APPDATA", ""), "Blender Foundation", "Blender")
    with_addon = [e for e in exes if os.path.isdir(os.path.join(appdata, "%d.%d" % version(e), "scripts", "addons", "tt_retopo"))]
    return (with_addon or exes)[0]


def next_blend_path():
    """<scene folder>/<asset>_v###.blend, one version after the highest .blend of this asset there
    (v001 when there's none). The asset keeps the Maya scene's spelling."""
    scene = cmds.file(query=True, sceneName=True)
    if not scene:
        raise RuntimeError("Save the Maya scene first: the Blender file is named after it")
    folder = os.path.dirname(scene)
    base = os.path.splitext(os.path.basename(scene))[0]
    asset = _VERSION_RE.sub("", base)
    pat = re.compile(r"^%s_v(\d+)\.blend$" % re.escape(asset), re.IGNORECASE)
    have = [int(m.group(1)) for f in os.listdir(folder) if (m := pat.match(f))]
    return os.path.join(folder, "%s_v%03d.blend" % (asset, max(have) + 1 if have else 1)).replace("\\", "/")


def create_blender_file(load=True, ask=True):
    """Menu: make the Blender file for this scene next to it (same asset name, next free version) with
    the current job loaded, then offer to open it. Returns the file's path."""
    import subprocess
    path = next_blend_path()
    try:
        job = latest_job() if load else ""
    except RuntimeError:
        job = ""                                     # no job yet for this asset: an empty file
    exe = find_blender()
    cmds.waitCursor(state=True)
    try:
        p = subprocess.run([exe, "-b", "--python-expr", _BLEND_SCRIPT, "--", path, job],
                           capture_output=True, text=True, timeout=900,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        cmds.waitCursor(state=False)
    line = next((l for l in p.stdout.splitlines() if l.startswith("TTR_BLEND ")), None)
    if line is None or not os.path.isfile(path):
        raise RuntimeError("Blender couldn't make %s:\n%s" % (path, (p.stdout + p.stderr)[-1500:]))
    info = json.loads(line[len("TTR_BLEND "):])
    if info.get("job_id"):
        what = "with job %s loaded (%d parts)" % (info["job_id"], info["parts"])
    elif job:
        what = "but loading job %s failed: %s" % (os.path.basename(job), info.get("load_error"))
    else:
        what = "empty: there's no job for %s yet (export first, then load it in Blender)" % scene_asset()
    msg = "Created %s\n%s" % (path, what)
    print("TT_retopo: " + msg.replace("\n", " "))
    if ask and not cmds.about(batch=True):
        if cmds.confirmDialog(title="TT_retopo: Blender File", message=msg + "\n\nOpen it in Blender?",
                              button=["Open", "Close"], defaultButton="Open", cancelButton="Close",
                              dismissString="Close") == "Open":
            subprocess.Popen([exe, path])
    return path


def _refresh_job_label():
    """Show the current job at the top of the TT_retopo menu each time it opens."""
    try:
        job = latest_job()
        label = "Job: %s%s" % (os.path.basename(job), "  (picked)" if pinned_job() else "  (follows Blender)")
    except (RuntimeError, OSError):
        label = "Job: none yet"
    if cmds.menuItem("ttrJobLabel", exists=True):
        cmds.menuItem("ttrJobLabel", edit=True, label=label)


def install_menu():
    """Add a TT_retopo menu to Maya's main window (for this Maya session)."""
    import maya.mel as mel
    main = mel.eval("$tmp = $gMainWindow")
    if cmds.menu("ttRetopoMenu", exists=True):
        cmds.deleteUI("ttRetopoMenu")
    cmds.menu("ttRetopoMenu", label="TT_retopo", parent=main, tearOff=True,
              postMenuCommand=lambda *a: _refresh_job_label(), postMenuCommandOnce=False)
    cmds.menuItem("ttrJobLabel", label="Job: ...", enable=False)
    menu, _shelf = read_menu_file()
    depth = 0
    for kind, a, b in menu:
        if kind == "item":
            cmds.menuItem(label=a, command=_cmd(b), sourceType="python")
        elif kind == "divider":
            cmds.menuItem(divider=True)
        elif kind == "sub":
            cmds.menuItem(label=a, subMenu=True, tearOff=True)
            depth += 1
        elif kind == "end" and depth:
            cmds.setParent("..", menu=True)
            depth -= 1
    install_save_guard()
    install_shelf()   # rebuilt every start: with several shelf folders Maya doesn't keep our buttons


# The menu and shelf layout lives in tt_retopo_menu.txt next to this file, so it can be renamed and
# reordered without touching code (TT_retopo > Edit This Menu..., then Reload Menu).
MENU_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tt_retopo_menu.txt")
FALLBACK_MENU = [("item", "Switch Job...", "ttr.switch_job_ui()"),
                 ("item", "Edit This Menu...", "ttr.edit_menu_file()"),
                 ("item", "Reload Menu", "ttr.install_menu()")]


def read_menu_file(path=None):
    """([(kind, label, command)], [(label, hover text, command)]) from the layout file. kind: "item",
    "divider", "sub" (submenu start) or "end". Lines it can't read are skipped with a warning."""
    path = path or MENU_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        cmds.warning("TT_retopo: menu file not found (%s), using a minimal menu" % path)
        return list(FALLBACK_MENU), []
    menu, shelf, section, open_subs = [], [], "menu", 0
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if low in ("[menu]", "[shelf]"):
            section = low[1:-1]
            continue

        def bad(why):
            cmds.warning("TT_retopo menu file, line %d skipped (%s): %s" % (n, why, raw))
        if section == "menu":
            if set(line) == {"-"}:
                menu.append(("divider", None, None))
            elif line.startswith(">"):
                if not line[1:].strip():
                    bad("submenu needs a name")
                    continue
                menu.append(("sub", line[1:].strip(), None))
                open_subs += 1
            elif line == "<":
                if not open_subs:
                    bad("no submenu to close")
                    continue
                menu.append(("end", None, None))
                open_subs -= 1
            elif " = " in line:
                label, cmd = line.split(" = ", 1)
                if not label.strip() or not cmd.strip():
                    bad("needs 'Label = command'")
                    continue
                menu.append(("item", label.strip(), cmd.strip()))
            else:
                bad("needs 'Label = command'")
        else:
            if " = " not in line or " | " not in line.split(" = ", 1)[0]:
                bad("shelf lines need 'Label | hover text = command'")
                continue
            head, cmd = line.split(" = ", 1)
            label, hover = head.split(" | ", 1)
            shelf.append((label.strip(), hover.strip(), cmd.strip()))
    menu += [("end", None, None)] * open_subs
    return menu, shelf


def edit_menu_file():
    """Open the layout file in the default text editor."""
    os.startfile(MENU_FILE)
    print("TT_retopo: after saving %s, use TT_retopo > Reload Menu" % MENU_FILE)


def install_shelf():
    """Create (or rebuild) the TT_retopo shelf tab. install_menu calls this at every start."""
    import maya.mel as mel
    top = mel.eval("$tmp = $gShelfTopLevel")
    if cmds.shelfLayout("TT_retopo", exists=True):
        cmds.deleteUI("TT_retopo")
    cmds.shelfLayout("TT_retopo", parent=top)
    for label, annotation, body in read_menu_file()[1]:
        cmds.shelfButton(parent="TT_retopo", label=label, imageOverlayLabel=label, annotation=annotation,
                         image="pythonFamily.png", sourceType="python", command=_cmd(body))

