"""Run Claude Code headless from the panel. Claude drives this Blender through the Blender MCP.

Claude may only use the Blender MCP tools (no shell, no file edits) and is told to work through
tt_retopo.core: rework the highlighted part as the instructions say, note what it did, write a
short report. Approving stays with you.
"""
import datetime
import functools
import glob
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import bpy
import numpy as np

from . import core

# no get_objects_summary: it lists every object, thousands on a whole asset; Python queries are far smaller
ALLOWED_TOOLS = ",".join("mcp__blender__" + t for t in (
    "execute_blender_code", "get_object_detail_summary",
    "get_screenshot_of_area_as_image", "get_screenshot_of_window_as_image"))
# the chat window's built-in tools, denied by name (it only gets the Blender tools): no shell, files or web
CHAT_DENIED = ",".join(("Bash", "PowerShell", "Edit", "Write", "Read", "Glob", "Grep", "NotebookEdit",
                        "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite"))
SCREENSHOT_BYTES = 250_000   # cap on screenshots: every image is re-read on each later step
SHOTS_FEW = "Take a screenshot only to check a visual result, at most one per request."
SHOTS_OK = "Take screenshots to look before you edit and to check the result, but none you don't need."


def _thrift(shots):
    """Shared by all prompts: each step re-sends the whole conversation, so fewer, smaller steps are cheaper."""
    return ("Keep it cheap: every tool call re-sends the whole conversation. Do several things per\n"
            "execute_blender_code call and return only the numbers you need (never whole meshes or object\n"
            "lists). %s Screenshots: get_screenshot_of_area_as_image(area_ui_type=\"VIEW_3D\",\n"
            "size_limit_in_bytes=%d)." % (shots, SCREENSHOT_BYTES))


NO_TOOLS = "NO BLENDER TOOLS"
NO_TOOLS_RULE = ("If the tool execute_blender_code isn't available to you, don't write tool calls as text and don't "
                 "describe edits: reply only \"%s\" and stop." % NO_TOOLS)
NO_TOOLS_MSG = ("Claude got no Blender tools: the blender-mcp server didn't start, so nothing was changed. "
                "Restart Blender normally (not from a launcher that sets PYTHONPATH) or check the MCP add-on, "
                "then try again.")


def _clean_env():
    """Environment for the Claude CLI and the blender-mcp server it starts. A Blender started from a pipeline
    launcher can carry PYTHONPATH/PYTHONHOME/VIRTUAL_ENV for another Python (e.g. py27 libs with an old
    enum module), which crashes blender-mcp on startup and leaves Claude without tools."""
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
        env.pop(k, None)
    return env


def _model_args():
    p = _prefs()
    model = p.claude_model if p else "opus"
    return ["--model", model] if model != "default" else []

# how Claude aims a check image in the hidden Blender (hidden.py renders instead of screenshots);
# braces doubled: the prompts are format strings
SHOT_AIM = """There's no screen: get_screenshot_of_area_as_image(area_ui_type="VIEW_3D", ...) returns a render of
  the objects. Aim it first, e.g. bpy.context.scene["ttr_shot"] = {{"min": [x, y, z], "max": [x, y, z]}}
  (world box of the spot) or {{"objects": [names]}}, plus optionally "dir": [x, y, z] (where the camera
  sits, seen from the box center; default [1, -1, 0.7]) and "zoom" (>1 = closer). The render shows the
  wireframe as dark lines over grey shading, so you can judge edge flow and topology; add "wire": False
  to see only the shading."""

# marks that include open mesh borders (core._open_borders): the hole itself is what the user means
OPEN_BORDER_RULE = """A mark with open_border means the user picked the rim of an open hole: that hole is the
  problem (close or rebuild it along that border, matching each run's center and size), not some other
  feature that happens to sit in the same box, unless the note clearly says otherwise. Check afterwards
  that the border is gone (no boundary edges left there)."""

PROMPT = """You are retopologizing a CAD asset for a three.js web viewer, in a separate, hidden Blender that
holds copies of only the parts below (their Before, Subdiv and Realtime) and a copy of the job's manifest.
The user keeps working in their own Blender meanwhile; when you finish, TT_retopo copies your results
(meshes, statuses, notes, report) back into it. """ + SHOT_AIM + """

Every part has three versions: BEFORE (CAD), SUBDIV (clean quads, same shape, base for the next step)
and RT (realtime, decimated within a max deviation from BEFORE). The user picked the part(s) below
and wants them reworked as their instructions say. Work only on these parts. Their status and
flags are background information, not the task: don't "fix" a flag the instructions don't ask about.

Use the Blender MCP tool execute_blender_code and work through the TT_retopo API there:

    import tt_retopo.core as ttr
    ttr._state["job_dir"] = r"{job_dir}"

API (deviation values are in the source unit, {unit}):
- ttr.items() -> every part: id, name, status, flags, user_note, tris, dev_max (filter by the ids below)
- ttr.analyze(id) -> topology of BEFORE: size, duplicates, boundary/non-manifold edges, coplanar/sharp edge %,
  hidden_face_pct (faces that can't be seen from outside the part, e.g. pipe bores)
- ttr.process(id, max_dev, subdiv={{...}}, rt={{...}}, stages=("subdiv", "rt")) -> rebuilds and re-flags the part.
  subdiv: merge_dist_rel (1e-6), merge_mm (0.01, minimum weld distance in mm), quad_angle (40), topology_influence (0..2), sharp_angle (30)
  rt: planar_angle (1.0), delimit (["UV","MATERIAL"]), normals ("angle" | "transfer" | "keep"),
      sharp_angle (30), min_ratio (0.02), steps (6), hidden ("keep" | "remove"), hidden_rays (96)
  Normals: when you finish, TT_retopo clears RT custom normals on these parts and adds a Smooth by
  Angle modifier at {smooth}°, so don't spend effort on normals or shading settings; they won't last.
  hidden="remove" deletes faces no ray from outside the part can reach (inner pipe walls, faces buried
  between touching pieces) from the decimated RT; deviation then ignores those faces of BEFORE. Use it when
  the user asks to remove inner/hidden faces. The bore stays near open pipe ends (it's visible there);
  more hidden_rays keeps more of it. Only remove when asked, and pass rt={{..., "hidden": "remove"}}
  explicitly in that process() call: called without rt, process() keeps hidden faces, and so do the
  panel's Process and Redo buttons, so the removal lasts only until the user rebuilds the part.
  A part with no flags afterwards is "done". The last call is what stays in the scene.
  stages=("rt",) rebuilds only RT and keeps the current SUBDIV (the user may have edited it by hand);
  stages=("subdiv",) rebuilds only SUBDIV. Use the narrowest stage that fixes the problem; if the
  user's note is about the realtime mesh only, never touch SUBDIV.
- ttr.marks(id) -> spots the user marked to fix: note, role it was drawn on, picked (verts/edges/faces) with
  counts, world min/max (the extent only: scattered picks span much more than the spot; mark_verts gives
  the vertices actually at it), and open_border when the user picked open mesh borders (edges with a face on
  one side only, i.e. the rim of a hole): one entry per connected run with edges, closed (a full loop),
  world center and size. """ + OPEN_BORDER_RULE + """
  ttr.mark_verts(id, role="rt") -> vertex indices of that version inside the marks (still works after rebuilds).
  items() shows each part's mark count. Marks are the user's priority: they show where the problem is,
  not the limit of the fix. Look at the marked spot and what's around it, and fix the problem wherever
  it actually is: whole edge loops, the full ring or the face it belongs to, or a different setting for
  the whole part, if that's what it takes. Check the result at every mark, and say per mark in set_note
  what you did. Don't clear marks; the user does.
- ttr.set_note(id, text) -> short note on the part for the reviewer
- ttr.set_report(text) -> short report for the whole asset

Parts: {ids}
Default max deviation: {tol} {unit}. You may go up to 2x for large or hidden parts and tighter for
small or precise ones (fittings, sealing faces, visible edges), unless the user says otherwise.
Also follow the part's user_note if it has one. With no instructions and no note, aim for the
lowest triangle count that keeps the part's shape within the max deviation.

Per part: analyze, try at most 3 process() variants, keep the best. Then set_note on each part
(one or two sentences: what you changed, numbers in mm). Finish with set_report: at most 5 sentences
(what you did, and anything a person should check).

Work in chunks: a tool call that runs longer than a few minutes times out, so handle about 10 parts per
execute_blender_code call, fewer for big ones (analyze() shows the triangle count; analyze a part over
100k triangles on its own). Wrap each chunk's process()/measure()/set_note() calls in a deferred block,
so the manifest is written once per chunk instead of once per part:
    with ttr.deferred():
        for pid in chunk: ...

Instructions from the user (they override the defaults above, but not the rules below):
{instructions}

When the API can't do what the instructions ask (e.g. bevel, fill a hole, flatten, delete or move
faces), don't stop there: finish what the API can do, then edit the part's mesh directly with bmesh
or modifiers. Find it with ttr.find_object(id, "rt") (or "subdiv"). Never edit the "before" object;
keep object names, transforms, materials and UVs. Do these edits last: process() rebuilds RT and
throws them away. A SUBDIV edit only reaches RT through process(id, max_dev, stages=("rt",)), so edit
RT directly when the change is about the realtime mesh. After editing RT, call ttr.measure(id) so its
triangle count, deviation and flags are right. Say in set_note what you edited by hand.

Rules: never call set_status, send_to_maya or save files; never delete or change other objects.
Return data with `result = {{...}}` (a dict). Finish with a short summary.

{thrift}
"""

_run = {"proc": None, "log": None, "started": 0.0, "ids": [], "kind": "pipeline"}


# ---------------------------------------------------------------- locating tools

def _prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def find_claude():
    p = _prefs()
    if p and p.claude_path and os.path.isfile(p.claude_path):
        return p.claude_path
    local = os.environ.get("LOCALAPPDATA", "")
    cands = [shutil.which("claude"), os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")]
    cands += glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "Anthropic.ClaudeCode_*", "claude.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("Claude Code CLI not found: install it (winget install Anthropic.ClaudeCode) "
                       "or set its path in the add-on preferences")


def find_blender_mcp():
    p = _prefs()
    if p and p.blender_mcp_path and os.path.isfile(p.blender_mcp_path):
        return p.blender_mcp_path
    # ~/.local/share/uv/bin first: a copy installed from inside the Claude desktop app (sandboxed) points
    # at a Python only that app can see, and dies with "Connection closed" when Blender starts it
    home = os.path.expanduser("~")
    for c in (os.path.join(home, ".local", "share", "uv", "bin", "blender-mcp.exe"), shutil.which("blender-mcp"),
              os.path.join(home, ".local", "bin", "blender-mcp.exe")):
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("blender-mcp server not found: set its path in the add-on preferences")


def _bridge():
    """Host/port of the MCP add-on's bridge in this Blender, and whether it is listening."""
    host, port = "localhost", 9876
    for name, addon in bpy.context.preferences.addons.items():
        if name.endswith(".mcp") and addon.preferences:
            host, port = addon.preferences.host, addon.preferences.port
    try:
        with socket.create_connection((host, port), timeout=1):
            return host, port, True
    except OSError:
        return host, port, False


def _mcp_config(jd, port=None):
    """Write the MCP config that points Claude at this Blender's bridge, or with port at a hidden
    Blender's (written into jd, which is then that run's work folder); returns its path."""
    if port is None:
        host, port, ok = _bridge()
        if not ok:
            raise RuntimeError("The Blender MCP bridge is not running (Preferences > Add-ons > MCP > Start)")
    else:
        host = "localhost"
    cfg = os.path.join(jd, "claude_mcp.json")
    with open(cfg, "w", encoding="utf-8") as f:
        json.dump({"mcpServers": {"blender": {"command": find_blender_mcp(), "args": [], "alwaysLoad": True,
                                              "env": {"BLENDER_MCP_HOST": host, "BLENDER_MCP_PORT": str(port)}}}}, f)
    return cfg


# ---------------------------------------------------------------- shape edits (Claude Edit box)

SHAPE_COMMON = """- The user's request is the target. The part's Before (the original CAD) is there as a hidden
  reference: use it when the request points at it ("match the normals to the before", "like the
  original", "the bore the CAD has"), e.g. to transfer normals, copy a shape or measure a radius.
  Otherwise don't chase deviation from it: anything the user calls a nick, dent, notch, spike or
  defect gets removed, even if the CAD has it.
  When they ask for a clean shape ("round cylinder", "flat face", "straight edge"), build that shape
  fitted to the part (axis, radius, length from the current mesh) and replace the messy faces with it,
  rather than patching the old triangles. Use enough segments for a curve to look round.
- "Rebuild" / "retopo" / "build it from the before" means new topology with the same shape: follow
  the Before closely, keeping every sharp edge, rib, rim, hole and opening crisp. There is no triangle
  or quad target unless the user names one: never invent a budget, never ask for one, never trade
  shape for a lower count. Let the density follow the shape: as dense as the details need, even
  sizes elsewhere; triangles are fine where quads don't fit.
- The hidden Blender can't be interrupted, and a call that runs longer than about a minute times out
  and leaves it stuck. Do heavy work with Blender's built-in operators and modifiers (Remesh,
  QuadriFlow, Decimate, Shrinkwrap, bmesh.ops), not Python loops over a big mesh; try a slow step on a
  small piece first and split long work into short calls.
- Keep object names, transforms and materials; give new faces sensible UVs and smooth shading with
  sharp edges at hard corners.
- """ + OPEN_BORDER_RULE + """
- The user may have marked spots to fix (import tt_retopo.core as ttr): ttr.marks(obj["ttr_id"]) gives each mark's note and world
  min/max extent, ttr.mark_verts(obj["ttr_id"], obj["ttr_role"]) the vertex indices at the marked spots. When the
  request says "here", "this" or "the marked spot", that's the marks. Marks show where to look, not
  the limit of the edit: include the surrounding geometry the fix needs (whole edge loops, the full
  ring or face), and leave the rest of the object as it is.
- Return data with `result = {{...}}` (a dict).
"""

# Claude Edit works in a hidden Blender (hidden.py) that holds copies of the selected objects only
SHAPE_HIDDEN = """- You're in a separate, hidden Blender that holds copies of only the objects to edit (they're
  selected) and the reference objects listed above, if any; nothing else is in the file. The user keeps working in their own Blender meanwhile. When
  you finish, TT_retopo copies the meshes you changed back into their scene and updates its panel, so
  don't save, measure or care about selection or Edit Mode here.
- Only mesh data goes back, not modifiers or object settings: apply any modifier you add. Edit with
  bmesh (bmesh.new(), from_mesh, to_mesh) or applied modifiers.
- """ + SHOT_AIM + """
""" + SHAPE_COMMON

EDIT_PROMPT = """You are editing meshes in Blender through the Blender MCP tool execute_blender_code. This is
free-form shape work, not the retopo pipeline: do what the request asks to the geometry, nothing more.
It's a one-off task and nobody can answer questions, so make sensible choices and say what you chose.

Request: {request}
Objects to edit: {selected}
{references}
""" + SHAPE_HIDDEN + """
{thrift}
Before you finish, take one screenshot of the edited spot and check it looks right (no notches,
gaps, dark or faceted patches); fix what doesn't. Finish with one to three sentences: what you
changed and the new triangle count of each object you changed.
"""

# the chat window: interactive Claude in a console, on copies in a hidden Blender like Claude Edit
CHAT_PROMPT = """You are chatting with a 3D artist in a console window and editing meshes in Blender through
the Blender MCP tool execute_blender_code. This is free-form shape work, not the retopo pipeline: do
what the user asks to the geometry, nothing more. Objects you have: {selected}
{references}
""" + SHAPE_HIDDEN + """
{thrift}
Talking with the user:
- Keep answers short. Before a bigger change, say in one line what you're about to do; after each
  change, say what you changed and the new triangle count.
- The user can't see your screenshots. To show them something, call show_user() inside
  execute_blender_code: it renders the spot full size and opens it on their screen, e.g.
  result = {{"shown": show_user(min=[x, y, z], max=[x, y, z], dir=[1, -1, 0.7], zoom=1.5)}} or
  show_user(objects=[names]).
  Tell them what to look at in it. open_copy() opens a copy of this Blender in a normal window for
  them to look around (changes there don't come back). They can type /look or /open for these.
- When you're stuck, ask for direction instead of trying more: when a fix didn't look right twice,
  when two approaches are equally plausible, or when you can't tell what they mean. Then stop, call
  show_user() framed on the problem, explain the problem in one or two sentences, offer two or three
  concrete options (A/B/C) with your pick, and wait for their answer.
- Your edits reach the user's Blender when they click Bring Edits Over in TT_retopo's panel or close
  this window (then they get an Apply popup). Say so when you finish a change they asked for.
- When the user moves on to an unrelated task, suggest /clear to start fresh.
- Use the Blender tools as real tool calls. Never write a tool call out as text: if execute_blender_code
  isn't in your tools, tell the user "my Blender tools aren't connected yet, send any message to retry".
"""


# ---------------------------------------------------------------- run control

# Up to MAX_AGENTS Claude jobs (Ask Claude or Claude Edit) run at once, each in its own hidden Blender.
# A job is a dict in _runs from start until its result is applied or set aside. The helpers below work
# on the module-level _run: every entry point (start, timers, apply/skip) first points it at its job.
MAX_AGENTS = 3
_runs = []
_next_id = [1]


def _use(r):
    global _run
    _run = r
    return r


def _active(r):
    return (r["proc"] is not None and r["proc"].poll() is None) or r.get("hidden") is not None


def jobs():
    """Every job not finished with yet, oldest first: active ones and ones whose result waits."""
    return list(_runs)


def running(kind=None):
    """A Claude job is working (of this kind: "edit" or "pipeline")."""
    return any(_active(r) and (kind is None or r["kind"] == kind) for r in _runs)


def agents_free():
    return MAX_AGENTS - sum(1 for r in _runs if _active(r))


def pipeline_running():
    """Kept for the panel: Ask Claude and Claude Edit both work in a hidden Blender now, so neither
    blocks processing here."""
    return False


def elapsed(r=None):
    r = r or _run
    return time.time() - r["started"] if _active(r) else 0.0


def _busy_ids():
    """Parts and objects already in a job (working or waiting), so a new job doesn't take them too."""
    ids, names = set(), set()
    for r in _runs:
        ids.update(r["ids"])
        names.update(r.get("sent") or ())
    return ids, names


HIDDEN_SCRIPT = os.path.join(os.path.dirname(__file__), "hidden.py")
HIDDEN_START_TIMEOUT = 90.0   # seconds for the hidden Blender to load the copies and open its port
WORK_DIR = "claude_edit_work"


def start(item_ids, tolerance, instructions=""):
    """Ask Claude: rework the parts through the TT_retopo pipeline, on copies in a hidden Blender
    (Before, Subdiv and Realtime of each part, plus a copy of the manifest), so this Blender stays free
    and can keep processing. _collect_pipeline copies the results back. Parts already in another job are
    left out. Returns the parts left out."""
    if agents_free() < 1:
        raise RuntimeError("All %d Claude agents are busy" % MAX_AGENTS)
    if not item_ids:
        raise RuntimeError("Nothing to do: check parts or highlight one in the list first")
    busy = _busy_ids()[0]
    left_out = [pid for pid in item_ids if pid in busy]
    item_ids = [pid for pid in item_ids if pid not in busy]
    if not item_ids:
        raise RuntimeError("Those parts are already in another Claude job")
    objs = [o for pid in item_ids for role in core.ROLES if (o := core.find_object(pid, role)) is not None]
    m = core.read_manifest()
    unit = m["source"]["linear_unit"]

    def prompt(work):
        return PROMPT.format(job_dir=work, unit=unit, ids=", ".join(item_ids), tol=tolerance,
                             smooth="%g" % core.SMOOTH_ANGLE, instructions=instructions.strip() or "(none)",
                             thrift=_thrift(SHOTS_FEW))
    r = _start_hidden(objs, prompt, "pipeline", item_ids, manifest=m)
    r["sent_items"] = {pid: json.dumps(core._get(m, pid), sort_keys=True) for pid in item_ids}
    r["label"] = "Rework: %d part(s)" % len(item_ids)
    bpy.context.scene["ttr_claude_last"] = "Agent %d: starting a hidden Blender with %d part(s)..." % (
        r["agent"], len(item_ids))
    return left_out


def edit_targets(objs=None):
    """The meshes Edit and the Chat Window work on, from the selection: a selected Before stands for its
    part's Realtime (or Subdiv if it has none yet), since Before is never edited. No duplicates."""
    out, seen = [], set()
    for o in (bpy.context.selected_objects if objs is None else objs):
        if o.type != "MESH":
            continue
        if o.get("ttr_role") == "before":
            o = core.find_object(o["ttr_id"], "rt") or core.find_object(o["ttr_id"], "subdiv")
            if o is None:
                continue
        if o.name not in seen:
            seen.add(o.name)
            out.append(o)
    return out


def start_edit(request):
    """Claude Edit box: one free-form shape edit, fresh each time (no history, so it stays cheap).

    Claude works on copies of the selected objects in a hidden Blender (hidden.py), so this one stays
    free: no freezes, no viewport moves, and the selection can change. When Claude is done, _collect_edit
    copies the meshes it changed back here."""
    if agents_free() < 1:
        raise RuntimeError("All %d Claude agents are busy" % MAX_AGENTS)
    request = request.strip()
    if not request:
        raise RuntimeError("Type what Claude should change first")
    objs = _edit_objects()
    names = [o.name for o in objs]
    selected = ", ".join(names[:20]) + (" and %d more" % (len(names) - 20) if len(names) > 20 else "")
    jd = core.job_dir()
    refs = _references(objs)
    prompt = EDIT_PROMPT.format(job_dir=jd, unit=core.cached_manifest()["source"]["linear_unit"],
                                request=request, selected=selected, thrift=_thrift(SHOTS_OK),
                                references=_ref_line(refs))
    r = _start_hidden(objs, lambda _work: prompt, "edit", [], refs=refs)
    r["label"] = "Claude Edit: %s" % (names[0] if len(names) == 1 else "%d objects" % len(names))
    bpy.context.scene["ttr_edit_last"] = "Agent %d: starting a hidden Blender with %d object(s)..." % (
        r["agent"], len(objs))
    return r


def _edit_objects():
    busy = _busy_ids()[1]
    objs = edit_targets()
    if objs and all(o.name in busy for o in objs):
        raise RuntimeError("Those objects are already in another Claude job")
    objs = [o for o in objs if o.name not in busy]
    if not objs:
        raise RuntimeError("Select the meshes to edit first (a Before with no Subdiv or Realtime yet can't be "
                           "edited: process it first)")
    return objs


def start_chat(first_message=""):
    """Chat window: an interactive Claude console on copies of the selected objects in a hidden Blender
    (like Claude Edit), so you can follow it and give direction. It holds an agent until the console is
    closed. Bring Edits Over (bring_over) copies its meshes back any time; closing the console asks to
    apply what's left."""
    if agents_free() < 1:
        raise RuntimeError("All %d Claude agents are busy" % MAX_AGENTS)
    objs = _edit_objects()
    names = [o.name for o in objs]
    selected = ", ".join(names[:20]) + (" and %d more" % (len(names) - 20) if len(names) > 20 else "")
    refs = _references(objs)
    prompt = CHAT_PROMPT.format(selected=selected, unit=core.cached_manifest()["source"]["linear_unit"],
                                thrift=_thrift(SHOTS_OK), references=_ref_line(refs))
    r = _start_hidden(objs, lambda _work: prompt, "edit", [], refs=refs)
    r["chat"] = True
    r["first"] = " ".join(first_message.split())
    r["label"] = "Chat: %s" % (names[0] if len(names) == 1 else "%d objects" % len(names))
    bpy.context.scene["ttr_edit_last"] = "Agent %d: starting a hidden Blender for the chat window..." % r["agent"]
    return r


def _launch_chat(r):
    """Open the interactive Claude console against the job's hidden Blender."""
    claude, cfg = find_claude(), _mcp_config(r["work"], r["port"])
    _write_chat_commands(r["work"])                 # /look and /open
    # not --tools "": in an interactive window that also drops the MCP tools (Claude then has no Blender
    # tools and types tool calls out as text). The built-in tools are denied by name instead.
    args = [claude, "--mcp-config", cfg, "--strict-mcp-config", "--disallowedTools", CHAT_DENIED,
            "--allowedTools", ALLOWED_TOOLS, *_model_args(), "--append-system-prompt", r["prompt"]]
    if r.get("first"):
        args.append(r["first"])
    env = _clean_env()
    # an interactive window answers its first message before MCP servers connect unless told to wait:
    # without its Blender tools, Claude then writes tool calls out as plain text and stops
    env.update(MCP_CONNECTION_NONBLOCKING="0", MCP_CONNECT_TIMEOUT_MS="60000")
    proc = subprocess.Popen(args, cwd=r["work"], env=env,
                            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    r.update(proc=proc, out=None)
    bpy.app.timers.register(functools.partial(_poll, r), first_interval=2.0, persistent=True)


PEEK_CODE = {"look": "result = {'path': show_user()}",       # a render of the spot Claude framed last
             "open": "result = {'path': open_copy()}"}       # a copy of the hidden Blender in a real window


def peek(job_id, what):
    """Show what a running job's hidden Blender holds: "look" opens a render in the image viewer, "open"
    opens a copy in a normal Blender window. Runs in a thread: the hidden Blender answers between
    Claude's steps, and this Blender stays free meanwhile."""
    r = _job(job_id)
    if r is None or r.get("hidden") is None or r["hidden"].poll() is not None:
        raise RuntimeError("That Claude job's hidden Blender isn't running")
    port = r["port"]
    threading.Thread(target=lambda: _send(port, PEEK_CODE[what], timeout=600), daemon=True).start()


# the chat window's own commands (Claude Code reads them from the work folder's .claude/commands)
CHAT_COMMANDS = {
    "look": "Show me what you're looking at: call show_user() with no arguments in execute_blender_code (it "
            "renders the spot you framed last and opens it on my screen). Then say in one line what's in it.",
    "open": "Open your hidden Blender for me: run result = {'path': open_copy()} in execute_blender_code. It "
            "opens a copy in a normal Blender window. Tell me it's a copy for looking around: changes made "
            "there don't come back.",
}


def _write_chat_commands(work):
    folder = os.path.join(work, ".claude", "commands")
    os.makedirs(folder, exist_ok=True)
    for name, text in CHAT_COMMANDS.items():
        with open(os.path.join(folder, name + ".md"), "w", encoding="utf-8") as f:
            f.write(text + "\n")


def bring_over(job_id):
    """Chat: copy the meshes Claude has changed so far into this scene (same conflict rules and undo
    as Claude Edit's Apply), without ending the chat. Returns the panel line."""
    r = _job(job_id)
    if r is None or not r.get("chat") or r.get("hidden") is None:
        raise RuntimeError("That chat isn't running any more")
    _use(r)
    out = os.path.join(r["work"], "out.blend")      # the latest state; Re-apply Last Result reads it
    resp = _send(r["port"], _save_code(out))
    info = resp.get("result") or {}
    if not info or not os.path.isfile(out):
        raise RuntimeError("The hidden Blender didn't save (%s)" % (resp.get("message") or "no answer"))
    if not _sig_changed(info, r["sent"]):
        return "Nothing new from Claude since the last bring-over."
    # Claude's version always wins; only a mesh in Edit Mode keeps yours (Claude's comes as <name>_CLAUDE)
    clean = [n for n in r["sent"] if (o := bpy.data.objects.get(n)) is not None and o.mode != "EDIT"]
    line = _collect_edit(out, info)
    _rebase(r, clean)
    bpy.context.scene["ttr_edit_last"] = "Agent %d (%s): %s" % (r["agent"], r["label"], line)
    _last_cache.clear()
    core.sync_ui()
    core.redraw()
    return line


def _rebase(r, names):
    """After a bring-over: what's in this scene now counts as sent, so the next one only brings newer
    changes and an edit you make here afterwards is still noticed."""
    for name in names:
        o = bpy.data.objects.get(name)
        if o is not None and o.mode != "EDIT":
            r["sent"][name] = _fingerprint(o.data)


REFERENCE_ROLES = ("before", "subdiv", "rt")   # the other versions of a selected part that go along as references


def _references(objs):
    """The Before / Subdiv / Realtime versions of the selected parts that aren't selected. They go to
    the hidden Blender read-only (hidden there, never copied back), so Claude can reuse their geometry."""
    names = {o.name for o in objs}
    refs = []
    for o in objs:
        pid = o.get("ttr_id")
        if not pid:
            continue
        for role in REFERENCE_ROLES:
            ref = core.find_object(pid, role) if role != o.get("ttr_role") else None
            if ref is not None and ref.type == "MESH" and ref.name not in names:
                names.add(ref.name)
                refs.append(ref)
    return refs


def _ref_line(refs):
    if not refs:
        return ""
    return ("Reference objects, the other versions of the same parts: " + ", ".join(
        "%s (%s)" % (o.name, {"before": "Before, the original CAD", "subdiv": "Subdiv"}.get(o.get("ttr_role"), "Realtime"))
        for o in refs) +
        ".\n" + REFERENCE_RULE)


REFERENCE_RULE = """They sit in the same place as the parts, hidden (unhide one only for a screenshot, then hide it
again). Read and copy their geometry freely, e.g. rebuild an RT region exactly from the Subdiv, or
transfer the Before's normals with a Data Transfer modifier (apply it), but don't edit them: they
never go back to the user's scene.
"""


def _start_hidden(objs, prompt, kind, ids, manifest=None, refs=()):
    """Make a new job: copy objs (and the read-only refs) to its work folder, start a hidden Blender on
    them and, once it's up, Claude against it. With manifest, the hidden Blender gets its own copy of it
    (Ask Claude writes statuses and notes there, not into the job). Returns the job."""
    for o in objs:
        if o.mode == "EDIT":
            o.update_from_editmode()        # send what you see, without leaving Edit Mode
    used = {x["agent"] for x in _runs if _active(x)}
    r = _use({"id": _next_id[0], "agent": min(a for a in range(1, MAX_AGENTS + 1) if a not in used),
              "proc": None, "log": None, "out": None, "pending": None, "asked": False, "label": kind})
    _next_id[0] += 1
    _runs.append(r)
    jd = core.job_dir()
    work = os.path.join(jd, WORK_DIR, "%s_%d" % (datetime.datetime.now().strftime("%Y%m%d_%H%M%S"), r["id"]))
    os.makedirs(work, exist_ok=True)
    if manifest is not None:
        with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=1, default=sorted)
    src = os.path.join(work, "in.blend")
    with open(os.path.join(work, "refs.json"), "w", encoding="utf-8") as f:
        json.dump([o.name for o in refs], f)        # hidden.py hides these
    bpy.data.libraries.write(src, set(objs) | set(refs), fake_user=True)
    port = _free_port()
    hlog = open(os.path.join(work, "hidden.log"), "w", encoding="utf-8")
    hidden = subprocess.Popen([bpy.app.binary_path, "-b", src, "--python", HIDDEN_SCRIPT, "--", str(port),
                               work if manifest is not None else jd, str(os.getpid())],
                              env=_clean_env(), stdout=hlog, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    r.update(hidden=hidden, hidden_log=hlog, work=work, port=port, started=time.time(), kind=kind,
             ids=list(ids), prompt=prompt(work), cancelled=False,
             sent={o.name: _fingerprint(o.data) for o in objs if o.get("ttr_role") != "before"})
    bpy.app.timers.register(functools.partial(_start_when_ready, r), first_interval=0.5, persistent=True)
    return r


def _finish(r):
    """The job is done with: drop it (its agent was already free once Claude and its Blender stopped)."""
    if r in _runs:
        _runs.remove(r)


def _free_port():
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


def _fingerprint(me):
    """Cheap signature of a mesh's geometry, shading and UVs, to tell whether it changed."""
    co = np.empty(len(me.vertices) * 3)
    me.vertices.foreach_get("co", co)
    sig = [len(me.vertices), len(me.edges), len(me.polygons), len(me.loops), round(float(co.sum()), 6),
           round(float((co * co).sum()), 6)]
    for name in ("sharp_face", "sharp_edge", "material_index"):
        a = me.attributes.get(name)
        if a is not None:
            vals = np.zeros(len(a.data), np.int64)
            a.data.foreach_get("value", vals)
            sig.append(int(vals.sum()))
        else:
            sig.append(None)
    uv = me.uv_layers.active
    if uv is not None:
        uvs = np.empty(len(uv.uv) * 2)
        uv.uv.foreach_get("vector", uvs)
        sig.append(round(float(uvs.sum()), 6))
    if me.has_custom_normals:            # a normals-only fix must count as a change too
        nrm = np.empty(len(me.loops) * 3)
        me.corner_normals.foreach_get("vector", nrm)
        sig.append(round(float((nrm * np.arange(1, len(nrm) + 1) % 7).sum()), 4))
    return sig


# taken once, when the add-on loads: inspect re-reads the file from disk, so after an edit of this file
# without a reload it would return whatever now sits at those line numbers (and the hidden save breaks)
FINGERPRINT_SRC = inspect.getsource(_fingerprint)


def _send(port, code, timeout=120):
    """Run code in the hidden Blender over the MCP bridge protocol; returns the response dict."""
    with socket.create_connection(("localhost", port), timeout=timeout) as s:
        s.sendall((json.dumps({"type": "execute", "code": code, "strict_json": True}) + "\0").encode("utf-8"))
        buf = bytearray()
        while b"\0" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
    return json.loads(buf.partition(b"\0")[0])


def _stop_hidden():
    hidden = _run.get("hidden")
    if hidden is not None:
        if hidden.poll() is None:
            hidden.terminate()
            try:
                hidden.wait(timeout=10)
            except subprocess.TimeoutExpired:
                hidden.kill()
        _run["hidden_log"].close()
    _run["hidden"] = None


def _hidden_log_text():
    try:
        with open(os.path.join(_run["work"], "hidden.log"), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _start_when_ready(r):
    """Timer: once the job's hidden Blender serves its port, start Claude against it."""
    _use(r)
    if _run.get("hidden") is None:
        return None
    text = _hidden_log_text()
    failed = None
    if _run["cancelled"]:
        failed = "Stopped."
    elif "TTR_HIDDEN_ERROR" in text or _run["hidden"].poll() is not None:
        failed = "The hidden Blender didn't start: see %s" % os.path.join(_run["work"], "hidden.log")
    elif time.time() - _run["started"] > HIDDEN_START_TIMEOUT:
        failed = "The hidden Blender took too long to start: see %s" % os.path.join(_run["work"], "hidden.log")
    msg_key = "ttr_edit_last" if _run["kind"] == "edit" else "ttr_claude_last"
    if failed:
        _stop_hidden()
        _finish(r)
        bpy.context.scene[msg_key] = "Agent %d: %s" % (r["agent"], failed)
        core.redraw()
        return None
    if "TTR_HIDDEN_READY" not in text:
        return 0.5
    try:
        if r.get("chat"):
            _launch_chat(r)
        else:
            _launch(core.job_dir(), _run["prompt"], "claude_edit" if _run["kind"] == "edit" else "claude_run",
                    _run["kind"], _run["ids"], cfg=_mcp_config(_run["work"], _run["port"]))
    except RuntimeError as ex:
        _stop_hidden()
        _finish(r)
        bpy.context.scene[msg_key] = "Agent %d: %s" % (r["agent"], ex)
        return None
    bpy.context.scene[msg_key] = "Agent %d is working: %s..." % (r["agent"], r["label"])
    core.redraw()
    return None


def _save_hidden():
    """Have the hidden Blender save its file, then stop it. Returns (path, {object name: {mats, id,
    role}}), the dict empty when nothing came back."""
    out = os.path.join(_run["work"], "out.blend")
    try:
        info = _send(_run["port"], _save_code(out)).get("result") or {}
    except (OSError, ValueError):
        info = {}
    _stop_hidden()
    return out, (info if os.path.isfile(out) else {})


def _save_code(out):
    """Code for the hidden Blender: save a copy to out, return {object name: {mats, id, role, sig}}
    (sig = _fingerprint of its mesh, so we can tell what changed without loading it)."""
    # all inside one function: the MCP add-on may run code with separate globals and locals, and then
    # neither a comprehension nor a function defined at top level sees the snippet's own imports
    body = ("import bpy\nimport numpy as np\n" + FINGERPRINT_SRC +
            "bpy.ops.wm.save_as_mainfile(filepath=%r, copy=True)\n"
            "out = {}\n"
            "for o in bpy.data.objects:\n"
            "    if o.type == 'MESH':\n"
            "        out[o.name] = {'mats': [m.name if m else None for m in o.data.materials],\n"
            "                       'id': o.get('ttr_id'), 'role': o.get('ttr_role'), 'sig': _fingerprint(o.data)}\n"
            "return out\n" % out)
    return "def _ttr_save():\n" + "".join("    " + line + "\n" for line in body.splitlines()) + "result = _ttr_save()\n"


def _sig_changed(info, sent):
    """Objects sent to the job whose mesh in the hidden Blender differs from what was sent."""
    return [n for n in sent if n in info and json.loads(json.dumps(sent[n])) != info[n].get("sig")]


def _load_objects(out, names, info):
    """Append objects from the hidden Blender's file. Same-named materials come in as duplicates, so
    their slots are pointed back at ours. Returns {name in the hidden file: loaded object}."""
    with bpy.data.libraries.load(out) as (_src, dst):
        dst.objects = list(names)   # Blender swaps the names in this list for the loaded objects
    loaded = {}
    for name, lo in zip(names, dst.objects):
        if lo is None:
            continue
        me = lo.data
        for i, wanted in enumerate(info[name]["mats"]):
            ours = bpy.data.materials.get(wanted) if wanted else None
            if ours is not None and i < len(me.materials) and me.materials[i] is not ours:
                dup = me.materials[i]
                me.materials[i] = ours
                if dup is not None and dup.users == 0:
                    bpy.data.materials.remove(dup)
        loaded[name] = lo
    return loaded


def _drop(lo):
    me = lo.data
    bpy.data.objects.remove(lo)
    if me is not None and me.users == 0:
        bpy.data.meshes.remove(me)


def _swap_mesh(orig, lo):
    """Give orig the loaded object's mesh, keeping orig's mesh name, and drop the loaded object."""
    old, me = orig.data, lo.data
    orig.data = me
    bpy.data.objects.remove(lo)
    if old.users == 0:
        old_name = old.name
        bpy.data.meshes.remove(old)
        me.name = old_name


def _undo_push(message):
    try:
        win = bpy.context.window_manager.windows[0]
        with bpy.context.temp_override(window=win):
            bpy.ops.ed.undo_push(message=message)
    except (RuntimeError, IndexError):
        pass


def _changed_here(obj):
    """You edited this object here after it was sent (or are editing it in Edit Mode)."""
    sent = _run["sent"].get(obj.name)
    return obj.mode == "EDIT" or sent is None or _fingerprint(obj.data) != sent


def _collect_pipeline(out, info):
    """Ask Claude's results (out.blend and its object info from _save_hidden): copy back the
    Subdiv/Realtime meshes and the manifest entries (status, flags, stats, deviation, settings, note)
    of the parts Claude changed, and its report. Claude's version always wins, also over what you did
    to the part meanwhile; only a part whose Subdiv or Realtime is in Edit Mode is left as yours.
    Returns (panel line, ids applied, Claude's new report or None)."""
    if not info:
        return "Couldn't get Claude's results back from the hidden Blender: nothing was changed here.", [], None
    with open(os.path.join(_run["work"], "manifest.json"), "r", encoding="utf-8") as f:
        hm = json.load(f)
    ids, sent_items = _run["ids"], _run["sent_items"]
    wanted = {(v["id"], v["role"]): n for n, v in info.items() if v["id"] in ids and v["role"] in ("subdiv", "rt")}
    m = core.read_manifest()
    # ours, looked up before loading: the loaded copies carry the same ttr_id/ttr_role
    here = {(pid, role): core.find_object(pid, role) for pid in ids for role in core.ROLES}
    todo, kept = [], []
    for pid in ids:
        if json.dumps(core._get(hm, pid), sort_keys=True) == sent_items[pid]:
            continue                                     # Claude didn't change this part
        mine = [o for role in ("subdiv", "rt") if (o := here[pid, role]) is not None]
        if any(o.mode == "EDIT" for o in mine):            # Claude wins, except over Edit Mode
            kept.append(core._get(m, pid)["name"])
        else:
            todo.append(pid)
    loaded = _load_objects(out, [wanted[k] for k in wanted if k[0] in todo], info)
    by_key = {(lo["ttr_id"], lo["ttr_role"]): lo for lo in loaded.values()}
    try:
        for pid in todo:
            it, hit = core._get(m, pid), core._get(hm, pid)
            before = here[pid, "before"]
            for role in ("subdiv", "rt"):
                lo = by_key.pop((pid, role), None)
                if lo is None:
                    continue
                orig = here[pid, role]
                if orig is not None:
                    _swap_mesh(orig, lo)
                else:                                    # first build of this stage
                    core._place(lo, role, it["dag_path"])
                    if before is not None:
                        lo.matrix_world = before.matrix_world.copy()
            for k in ("status", "flags", "stats", "deviation", "params", "note"):
                if k in hit:
                    it[k] = hit[k]
                else:
                    it.pop(k, None)
    finally:
        for lo in by_key.values():                       # not applied (an error stopped us): no duplicates left
            _drop(lo)
    report = hm.get("report") if hm.get("report") and hm.get("report") != m.get("report") else None
    if report:
        m["report"] = report
    core.write_manifest(m)
    core.sync_ui()
    core.view(bpy.context.scene.ttr_view)
    if todo:
        _undo_push("Ask Claude")
    names = {pid: core._get(m, pid)["name"] for pid in todo}
    changed = todo + [pid for pid in ids if core._get(m, pid)["name"] in kept]
    _keep_result("pipeline", {wanted[k]: info[wanted[k]] for k in wanted if k[0] in changed}, ids=changed)
    lines = ["Copied back %d part(s)." % len(todo)] if todo else ["Claude changed no part."]
    if kept:
        lines.append("%s was in Edit Mode, so Claude's result for it wasn't applied (leave Edit Mode, then "
                     "Re-apply Last Result)." % ", ".join(kept))
    return " ".join(lines), list(names), report


def _collect_edit(out, info):
    """Copy the meshes Claude changed (out.blend and its object info from _save_hidden) back into this
    scene. Claude's version always replaces the mesh, also when you changed it here meanwhile; only a
    mesh in Edit Mode is kept, with Claude's version next to it as <name>_CLAUDE. Returns a line."""
    sent = _run["sent"]
    names = [n for n in sent if n in info]
    if not names:
        return "Couldn't get the edited meshes back from the hidden Blender: nothing was changed here."
    copied, conflicts, gone = [], [], []
    for name, lo in _load_objects(out, names, info).items():
        orig = bpy.data.objects.get(name)
        if _fingerprint(lo.data) == sent[name] or orig is None:
            if orig is None:
                gone.append(name)
            _drop(lo)
            continue
        if orig.mode == "EDIT":   # can't swap a mesh that's in Edit Mode: Claude's comes next to it
            for key in ("ttr_id", "ttr_role", "ttr_job"):  # a second object with the part's id would confuse TT_retopo
                if key in lo:
                    del lo[key]
            lo.name = name + "_CLAUDE"
            for col in orig.users_collection:
                col.objects.link(lo)
            lo.matrix_world = orig.matrix_world.copy()
            conflicts.append(name)
            continue
        _swap_mesh(orig, lo)
        copied.append(name)
        if orig.get("ttr_role") == "rt":
            try:
                core.measure(orig["ttr_id"])
            except RuntimeError:
                pass
        elif orig.get("ttr_role") == "subdiv":
            core.store_stats(orig["ttr_id"], "subdiv")
    if copied or conflicts:
        _undo_push("Claude Edit")
    lines = []
    if copied:
        lines.append("Copied back: %s." % ", ".join(copied))
    if conflicts:
        lines.append("%s was in Edit Mode, so Claude's version is next to it as <name>_CLAUDE."
                     % ", ".join(conflicts))
    if gone:
        lines.append("Gone from your scene, so not copied: %s." % ", ".join(gone))
    if not lines:
        lines.append("Claude changed no mesh.")
    changed = copied + conflicts
    _keep_result("edit", {n: info[n] for n in changed})
    return " ".join(lines)


RESULT_FILES = ("out.blend", "result.json")   # all Re-apply Last Result needs from a finished job


def _keep_result(kind, objects, ids=()):
    """Note what this run changed next to its out.blend (result.json), so Re-apply Last Result can
    bring it back after an undo or a conflict; then prune the job's work folders (_prune_work)."""
    if objects:
        with open(os.path.join(_run["work"], "result.json"), "w", encoding="utf-8") as f:
            json.dump({"kind": kind, "time": datetime.datetime.now().isoformat(timespec="seconds"),
                       "objects": objects, "ids": list(ids)}, f, indent=1)
    elif not _run.get("chat"):     # a chat's folder is in use, and may hold an earlier bring-over
        shutil.rmtree(_run["work"], ignore_errors=True)    # nothing to re-apply
    _prune_work()


def _in_use():
    """Work folders of jobs still running or waiting for Apply / Not Now."""
    return {os.path.normcase(os.path.normpath(r["work"])) for r in _runs if r.get("work")}


def _work_folders():
    try:
        root = os.path.join(core.job_dir(), WORK_DIR)
        return root, sorted((d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))), reverse=True)
    except (OSError, RuntimeError):
        return None, []


def _prune_work():
    """Keep the job's claude_edit_work small on the server: folders in use stay; of the finished ones
    only the newest result of each kind (Rework, Edit) stays, trimmed to out.blend + result.json; the
    rest is deleted."""
    root, folders = _work_folders()
    if root is None:
        return
    busy, kept = _in_use(), set()
    for d in folders:                                  # newest first
        path = os.path.join(root, d)
        if os.path.normcase(os.path.normpath(path)) in busy:
            continue
        kind = None
        try:
            with open(os.path.join(path, "result.json"), "r", encoding="utf-8") as f:
                kind = json.load(f).get("kind")
        except (OSError, ValueError):
            pass
        if kind and kind not in kept and os.path.isfile(os.path.join(path, "out.blend")):
            kept.add(kind)
            for name in os.listdir(path):
                if name not in RESULT_FILES:
                    p = os.path.join(path, name)
                    shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else _remove(p)
        else:
            shutil.rmtree(path, ignore_errors=True)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _old_logs(root):
    """Claude's logs in the job folder, except those of jobs still running or waiting."""
    mine = {os.path.normcase(os.path.normpath(p)) for r in _runs for p in (r.get("log"), (r.get("log") or "") + ".tmp") if p}
    return [f for f in glob.glob(os.path.join(os.path.dirname(root), "claude_*.json*"))
            if os.path.normcase(os.path.normpath(f)) not in mine]

def work_size():
    """(folders, bytes) Clean Up would delete: every work folder not in use, plus Claude's logs."""
    root, folders = _work_folders()
    if root is None:
        return 0, 0
    busy, n, size = _in_use(), 0, 0
    for d in folders:
        path = os.path.join(root, d)
        if os.path.normcase(os.path.normpath(path)) in busy:
            continue
        n += 1
        for base, _dirs, files in os.walk(path):
            size += sum(os.path.getsize(os.path.join(base, f)) for f in files)
    for f in _old_logs(root):
        size += os.path.getsize(f)
    return n, size


def clean_work():
    """Delete every Claude work folder of the job that isn't in use (Re-apply Last Result has nothing
    left afterwards) and Claude's logs in the job folder. Returns (folders, bytes) freed."""
    n, size = work_size()
    root, folders = _work_folders()
    if root is None:
        return 0, 0
    busy = _in_use()
    for d in folders:
        path = os.path.join(root, d)
        if os.path.normcase(os.path.normpath(path)) not in busy:
            shutil.rmtree(path, ignore_errors=True)
    for f in _old_logs(root):
        _remove(f)
    _last_cache.clear()
    return n, size


_last_cache = {}


def last_result_time(kind):
    """"HH:MM" of the newest kept result of this kind, for the panel (re-read at most every 2 s)."""
    t, value = _last_cache.get(kind, (0.0, None))
    if time.time() - t > 2.0:
        found = last_result(kind)
        value = found[1]["time"][11:16] if found else None
        _last_cache[kind] = (time.time(), value)
    return value


def last_result(kind):
    """(work folder, result dict) of the newest kept result of this kind ("edit" or "pipeline"), or None."""
    try:
        root = os.path.join(core.job_dir(), WORK_DIR)
        folders = sorted(os.listdir(root), reverse=True)
    except (OSError, RuntimeError):
        return None
    for d in folders:
        path = os.path.join(root, d, "result.json")
        if os.path.isfile(path) and os.path.isfile(os.path.join(root, d, "out.blend")):
            with open(path, "r", encoding="utf-8") as f:
                res = json.load(f)
            if res.get("kind") == kind:
                return os.path.join(root, d), res
    return None


def reapply(kind):
    """Copy the newest kept Claude result of this kind into the scene again, over what's there now
    (e.g. after Ctrl+Z took it back, or when it stayed out because you'd changed the part). Ask Claude
    results also bring back the parts' manifest entries. One undo step. Returns a line for the panel."""
    found = last_result(kind)
    if found is None:
        raise RuntimeError("No kept Claude result to re-apply")
    work, res = found
    objects = res["objects"]
    if kind == "edit":
        targets = {n: bpy.data.objects.get(n) for n in objects}
    else:                                      # by part and role: yours may have been rebuilt or renamed
        targets = {n: core.find_object(v["id"], v["role"]) for n, v in objects.items()}
    busy = [o.name for o in targets.values() if o is not None and o.mode == "EDIT"]
    if busy:
        raise RuntimeError("Leave Edit Mode on %s first" % ", ".join(busy))
    loaded = _load_objects(os.path.join(work, "out.blend"), list(objects), objects)
    applied, gone = [], []
    m = core.read_manifest() if kind == "pipeline" else None
    for name, lo in loaded.items():
        orig = targets.get(name)
        v = objects[name]
        if orig is not None:
            _swap_mesh(orig, lo)
            applied.append(orig.name)
        elif kind == "pipeline" and v["id"]:   # first build of that stage: place Claude's object
            it = core._get(m, v["id"])
            core._place(lo, v["role"], it["dag_path"])
            before = core.find_object(v["id"], "before")
            if before is not None:
                lo.matrix_world = before.matrix_world.copy()
            applied.append(lo.name)
        else:
            gone.append(name)
            _drop(lo)
    if kind == "pipeline":
        with open(os.path.join(work, "manifest.json"), "r", encoding="utf-8") as f:
            hm = json.load(f)
        for pid in res.get("ids", []):
            it, hit = core._get(m, pid), core._get(hm, pid)
            for k in ("status", "flags", "stats", "deviation", "params", "note"):
                if k in hit:
                    it[k] = hit[k]
                else:
                    it.pop(k, None)
        core.write_manifest(m)
        for pid in res.get("ids", []):
            try:
                core.smooth_by_angle(pid)
            except RuntimeError:
                pass
    else:
        for name in applied:
            o = bpy.data.objects.get(name)
            if o is not None and o.get("ttr_role") == "rt":
                try:
                    core.measure(o["ttr_id"])
                except RuntimeError:
                    pass
    core.sync_ui()
    core.view(bpy.context.scene.ttr_view)
    if applied:
        _undo_push("Re-apply Claude result")
    line = "Re-applied Claude's result from %s: %s." % (res["time"].replace("T", " ")[:16], ", ".join(applied) or "nothing")
    if gone:
        line += " Not in your scene any more: %s." % ", ".join(gone)
    return line


def _launch(jd, prompt, log_prefix, kind, ids, cfg=None):
    claude, cfg = find_claude(), cfg or _mcp_config(jd)
    log = os.path.join(jd, "%s_%s_a%d.json" % (log_prefix, datetime.datetime.now().strftime("%Y%m%d_%H%M%S"),
                                                _run.get("agent", 1)))
    # Claude's steps stream into the work folder as they happen (Watch window); the final result line
    # goes into the log when it ends (_finalize_log), so the log keeps its one-JSON format
    stream = _stream_path(_run)
    out = open(stream, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [claude, "-p", "--mcp-config", cfg, "--strict-mcp-config", "--tools", "", "--allowedTools", ALLOWED_TOOLS,
         *_model_args(), "--output-format", "stream-json", "--verbose"],
        cwd=jd, env=_clean_env(), stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.stdin.write(prompt + "\n" + NO_TOOLS_RULE + "\n")
    proc.stdin.close()
    _run.update(proc=proc, log=log, ids=list(ids), out=out, kind=kind, stream=stream)
    bpy.app.timers.register(functools.partial(_poll, _run), first_interval=2.0, persistent=True)


STREAM_FILE = "claude_stream.jsonl"
WATCH_SCRIPT = os.path.join(os.path.dirname(__file__), "watch.py")


def _stream_path(r):
    return os.path.join(r["work"], STREAM_FILE)


def _finalize_log(stream, log):
    """Put the stream's final result line into log (the one-JSON format tidy_log/_summary read); with no
    result line (the CLI failed before starting), the raw output, so the error shows."""
    try:
        with open(stream, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return
    final = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and '"type":"result"' in line.replace(" ", ""):
            try:
                final = json.loads(line)
                break
            except ValueError:
                continue
    with open(log, "w", encoding="utf-8") as f:
        if final is not None:
            json.dump(final, f, ensure_ascii=False)
        else:
            f.write(text)


def watch(job_id=None, r=None):
    """Open a console window that shows a job's Claude steps live (read-only: it only follows the stream
    file, typing there does nothing to the job). Closing it doesn't stop the job."""
    r = r or _job(job_id)
    if r is None or not r.get("work"):
        raise RuntimeError("That Claude job is gone")
    title = "Agent %d - %s" % (r["agent"], r["label"])
    subprocess.Popen([sys.executable, "-I", WATCH_SCRIPT, _stream_path(r), title],
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def cancel(job_id=None, kind=None):
    """Stop one job (job_id), every job of a kind, or all. A stopped job copies nothing back."""
    for r in list(_runs):
        if not _active(r) or (job_id is not None and r["id"] != job_id) or (kind is not None and r["kind"] != kind):
            continue
        r["cancelled"] = True
        if r["proc"] is not None and r["proc"].poll() is None:
            r["proc"].terminate()


def _poll(r):
    _use(r)
    proc = _run["proc"]
    core.sync_ui()                 # rows update as Claude reworks them
    core.redraw()
    if proc is None:
        return None
    if proc.poll() is None:
        return 2.0
    if r.get("chat"):                  # the console was closed (or the chat stopped)
        result, cost = "Chat window closed.", ""
    else:
        _run["out"].close()
        _finalize_log(_run["stream"], _run["log"])
        usage = tidy_log(_run["log"], _run["ids"])
        result = _summary(_run["log"], proc.returncode)
        cost = ("\n\n(%s: $%.2f, %d steps, %ds)" % (usage["model"], usage["cost_usd"], usage["turns"] or 0,
                                                     usage["seconds"]) if usage else "")
    _run["proc"] = None
    key = "ttr_edit_last" if _run.get("kind") == "edit" else "ttr_claude_last"
    who = "Agent %d (%s): " % (r["agent"], r["label"])
    if _run["cancelled"]:
        _stop_hidden()
        _finish(r)
        bpy.context.scene[key] = who + "stopped, nothing was copied back." + cost
    else:
        try:
            out, info = _save_hidden()
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _stop_hidden()
            out, info = None, {}
            result += "\n\nCouldn't get the result from the hidden Blender (%s)." % ex
        if info and r.get("chat") and not _sig_changed(info, _run["sent"]):
            _finish(r)                 # everything was brought over already (or nothing changed)
            bpy.context.scene[key] = who + result + " Nothing new to bring over."
        elif info:
            # hold it until the user says so (popup, or the panel's Apply / Not Now on this job)
            _run["pending"] = {"kind": _run["kind"], "result": result, "cost": cost, "out": out, "info": info}
            bpy.context.scene[key] = who + "done, apply its result?\n\n" + result + cost
            bpy.app.timers.register(_ask_apply, first_interval=0.1)
        else:
            _finish(r)
            bpy.context.scene[key] = who + result + "\n\nNothing came back from the hidden Blender." + cost
    core.sync_ui()
    core.redraw()
    return None


def _job(job_id):
    return next((r for r in _runs if r["id"] == job_id), None)


def waiting(kind=None):
    """Jobs whose finished result waits for Apply / Not Now, oldest first."""
    return [r for r in _runs if r.get("pending") and (kind is None or r["kind"] == kind)]


def pending(kind=None):
    """Kind of the oldest waiting result ("edit" / "pipeline"), or None."""
    w = waiting(kind)
    return w[0]["kind"] if w else None


def pending_summary(job_id):
    r = _job(job_id)
    return r["pending"]["result"] if r and r.get("pending") else ""


def _ask_apply():
    """Timer: pop up the Apply dialog for the oldest waiting result not asked about yet, one at a time
    (the next one comes up after this one is answered)."""
    r = next((x for x in waiting() if not x["asked"]), None)
    if r is None:
        return None
    # another popup went up moments ago and isn't answered: let it be, try again shortly
    # (a popup closed without an answer stops holding the next one up after 20 s)
    if any(x.get("asked_at", 0) > time.time() - 20 for x in waiting() if x["asked"]):
        return 3.0
    r["asked"], r["asked_at"] = True, time.time()
    try:
        win = bpy.context.window_manager.windows[0]
        area = next((a for a in win.screen.areas if a.type == "VIEW_3D"), win.screen.areas[0])
        with bpy.context.temp_override(window=win, screen=win.screen, area=area):
            bpy.ops.tt_retopo.apply_result("INVOKE_DEFAULT", ask=True, job=r["id"])
    except (RuntimeError, IndexError):
        pass                            # no window to show it in: the panel buttons still work
    return None


def skip_pending(job_id):
    """Not Now: keep the job's result on disk for Re-apply Last Result, change nothing here."""
    r = _job(job_id)
    if r is None or not r.get("pending"):
        return
    _use(r)
    p = r.pop("pending")
    _finish(r)
    bpy.app.timers.register(_ask_apply, first_interval=0.2)
    if p["kind"] == "edit":
        objects = {n: p["info"][n] for n in _run["sent"] if n in p["info"]}
        _keep_result("edit", objects)
    else:
        with open(os.path.join(_run["work"], "manifest.json"), "r", encoding="utf-8") as f:
            hm = json.load(f)
        ids = [pid for pid in _run["ids"] if json.dumps(core._get(hm, pid), sort_keys=True) != _run["sent_items"][pid]]
        objects = {n: v for n, v in p["info"].items() if v["id"] in ids and v["role"] in ("subdiv", "rt")}
        _keep_result("pipeline", objects, ids=ids)
    key = "ttr_edit_last" if p["kind"] == "edit" else "ttr_claude_last"
    bpy.context.scene[key] = (p["result"] + "\n\nNot applied. Use Re-apply Last Result to apply it later."
                              + p["cost"])
    _last_cache.clear()
    core.redraw()


def apply_pending(job_id):
    """Apply: copy the job's held result back (same conflict rules as before), one undo step."""
    r = _job(job_id)
    if r is None or not r.get("pending"):
        raise RuntimeError("That Claude result isn't waiting any more")
    _use(r)
    p = r.pop("pending")
    _finish(r)
    bpy.app.timers.register(_ask_apply, first_interval=0.5)
    result, cost = "Agent %d (%s): %s" % (r["agent"], r["label"], p["result"]), p["cost"]
    if p["kind"] == "edit":
        try:
            result += "\n\n" + _collect_edit(p["out"], p["info"])
        except Exception as ex:  # pylint: disable=broad-exception-caught
            result += "\n\nCopying the meshes back failed (%s). Claude's version is in %s" % (ex, p["out"])
        bpy.context.scene["ttr_edit_last"] = result + cost
        _last_cache.clear()
        core.sync_ui()
        core.redraw()
        return
    applied, copied, report = [], "", None
    try:
        copied, applied, report = _collect_pipeline(p["out"], p["info"])
    except Exception as ex:  # pylint: disable=broad-exception-caught
        copied = "Copying the results back failed (%s). Claude's version is in %s" % (ex, p["out"])
    skipped = []
    for item_id in applied:           # whatever Claude did: plain normals + Smooth by Angle modifier
        try:
            core.smooth_by_angle(item_id)
        except RuntimeError:          # in Edit Mode
            skipped.append(item_id)
    text = "Agent %d (%s): %s" % (r["agent"], r["label"], report) if report else result
    if copied:
        text += "\n\n" + copied
    if skipped:
        text += ("\n\nNormals NOT reset on %s (Edit Mode): leave Edit Mode and click Rework again,"
                 "or use Shade Auto Smooth at %g°." % (", ".join(skipped), core.SMOOTH_ANGLE))
    bpy.context.scene["ttr_claude_last"] = text + cost
    _last_cache.clear()
    core.sync_ui()
    core.redraw()


def tidy_log(log, ids=None):
    """Rewrite the CLI's one-line JSON log indented, with a usage summary at the top; returns the summary.

    Leaves the file as it is when it holds no JSON (e.g. the CLI crashed) and returns None."""
    try:
        with open(log, "r", encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text[text.index("{"):])
    except (OSError, ValueError):
        return None
    if "summary" in data:
        return data["summary"]
    u = data.get("usage") or {}
    tokens = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
              "cache_read": u.get("cache_read_input_tokens", 0),
              "cache_write": u.get("cache_creation_input_tokens", 0)}
    tokens["total"] = sum(tokens.values())
    summary = {"parts": ids or None, "model": ", ".join(data.get("modelUsage") or {}) or None,
               "cost_usd": round(data.get("total_cost_usd") or 0.0, 4),
               "tokens": tokens, "turns": data.get("num_turns"),
               "seconds": round((data.get("duration_ms") or 0) / 1000.0, 1),
               "error": bool(data.get("is_error"))}
    with open(log + ".tmp", "w", encoding="utf-8") as f:
        json.dump(dict({"summary": summary}, **data), f, indent=2, ensure_ascii=False)
    os.replace(log + ".tmp", log)
    return summary


def _summary(log, code):
    try:
        with open(log, "r", encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text[text.index("{"):])
    except (OSError, ValueError):
        return "Claude stopped (exit %s). See %s" % (code, log)
    msg = (data.get("result") or "").strip()
    if data.get("is_error") or "/login" in msg:
        if "/login" in msg or "Not logged in" in msg:
            return "Claude Code is not logged in. Open a terminal, run `claude` once and log in, then retry."
        return "Claude failed: %s" % (msg or data.get("subtype"))
    # one turn means no tool ran: an answer that claims edits or writes tool calls as text is made up
    if NO_TOOLS in msg or (data.get("num_turns") == 1 and "<invoke" in msg):
        return NO_TOOLS_MSG
    return msg or "Claude finished."
