"""TT_retopo: two-stage retopo (clean quads, then realtime) of whole Maya assets, reviewed by exception."""
import re
import textwrap

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from . import claude_runner, core, overlay

bl_info = {
    "name": "TT_retopo",
    "author": "creanovo",
    "version": (0, 4, 0),
    "blender": (5, 2, 0),
    "location": "3D Viewport > Sidebar > TT_retopo",
    "description": "Retopo Maya assets in two stages, review flagged parts, send realtime meshes back",
    "category": "Mesh",
}

STATUS_ICON = {"pending": "TIME", "done": "RADIOBUT_OFF", "flagged": "ERROR", "approved": "CHECKMARK",
               "rejected": "CANCEL", "redo": "FILE_REFRESH", "exported": "EXPORT", "imported": "IMPORT",
               "discarded": "TRASH", "kept": "LOCKED"}
VIEW_LABEL = {"BEFORE": "Before", "SUBDIV": "Subdiv", "RT": "Realtime", "OVERLAY": "Deviation", "UV": "UV Checker"}
APPROVED = ("approved", "exported", "imported", "kept")   # approved, on its way to / in Maya, or kept as is in Maya
LIST_FILTERS = {"ALL": lambda r: r.status not in APPROVED,
                "CHECKED": lambda r: r.checked,
                "APPROVED": lambda r: r.status in APPROVED}


def _count(n):
    return "%.2fM" % (n / 1e6) if n >= 1e6 else "%.1fk" % (n / 1e3) if n >= 1e4 else str(n)


class TTR_Item(bpy.types.PropertyGroup):
    item_id: StringProperty()
    status: StringProperty()
    flags: StringProperty()
    tris_before: IntProperty()
    tris_after: IntProperty()
    dev_max: FloatProperty()
    marks: IntProperty()
    checked: BoolProperty(name="Check", description="Check parts to act on several at once")


_visible = []   # item ids the list shows after search and filter (set on every draw)


def _select_active(scene, _context):
    if not (0 <= scene.ttr_index < len(scene.ttr_items)):
        return
    item_id = scene.ttr_items[scene.ttr_index].item_id
    overlay = scene.ttr_view == "OVERLAY"
    if overlay:
        core.view("OVERLAY")            # Overlay shows only the highlighted part: follow it
    active = bpy.context.view_layer.objects.active
    if not overlay and active is not None and active.get("ttr_id") == item_id:
        return                          # already on this part (e.g. picked in the viewport)
    for o in bpy.context.selected_objects:
        o.select_set(False)
    for role in ("rt", "subdiv", "before"):
        o = core.find_object(item_id, role)
        if o and o.visible_get():
            # in Overlay the part is active but not selected: selection would paint both wires orange
            o.select_set(not overlay)
            bpy.context.view_layer.objects.active = o
            break


_msgbus_owner = object()


def _active_object_changed():
    """Picking a part in the viewport or Outliner highlights its row, so Selected / Redo act on it."""
    o = bpy.context.view_layer.objects.active
    scene = bpy.context.scene
    if o is None or "ttr_id" not in o or not hasattr(scene, "ttr_items"):
        return
    if 0 <= scene.ttr_index < len(scene.ttr_items) and scene.ttr_items[scene.ttr_index].item_id == o["ttr_id"]:
        return
    for i, r in enumerate(scene.ttr_items):
        if r.item_id == o["ttr_id"]:
            scene.ttr_index = i
            break


@bpy.app.handlers.persistent
def _subscribe(*args):
    if args:                        # as the load_post handler: a .blend was opened
        core.on_file_loaded()       # drop the previous file's job; unload a job of another asset
    bpy.msgbus.clear_by_owner(_msgbus_owner)
    bpy.msgbus.subscribe_rna(key=(bpy.types.LayerObjects, "active"), owner=_msgbus_owner, args=(),
                             notify=_active_object_changed)


def _view_changed(scene, _context):
    try:
        core.view(scene.ttr_view)
    except (RuntimeError, OSError):
        pass  # no job loaded yet


def _object_mode(context):
    """Mesh data reads as empty in Edit Mode, so leave it before working on meshes."""
    if context.mode != "OBJECT" and context.view_layer.objects.active:
        bpy.ops.object.mode_set(mode="OBJECT")


class TTR_UL_items(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "checked", text="")
        row.label(text=item.name, icon=STATUS_ICON.get(item.status, "DOT"))
        if item.marks:
            row.label(text="%d marked" % item.marks, icon="PINNED")
        elif item.flags:
            row.label(text=item.flags)
        elif item.tris_after:
            pct = 100 - item.tris_after / max(1, item.tris_before) * 100
            row.label(text="%s -> %s (-%.0f%%)" % (_count(item.tris_before), _count(item.tris_after), pct))
        else:
            row.label(text="%s tris" % _count(item.tris_before))

    def filter_items(self, context, data, propname):
        # overriding filter_items turns off Blender's own search, so apply the search box,
        # invert and A-Z sort here, then the To Do / Checked / Approved switch on top
        rows = getattr(data, propname)
        helper = bpy.types.UI_UL_list
        if self.filter_name:
            flags = helper.filter_items_by_name(self.filter_name, self.bitflag_filter_item, rows, "name",
                                                reverse=self.use_filter_invert)
        else:
            flags = [self.bitflag_filter_item] * len(rows)
        shown = LIST_FILTERS[context.scene.ttr_list_filter]
        flags = [f if shown(r) else 0 for f, r in zip(flags, rows)]
        order = helper.sort_items_by_name(rows, "name") if self.use_filter_sort_alpha else []
        _visible[:] = [r.item_id for f, r in zip(flags, rows) if f]
        return flags, order


def _active(context):
    s = context.scene
    if 0 <= s.ttr_index < len(s.ttr_items):
        return s.ttr_items[s.ttr_index]
    return None


def _num(v):
    """113616 -> '113 616' (a space between thousands); floats keep one decimal; missing -> '-'."""
    if v is None:
        return "-"
    if isinstance(v, float) and not v.is_integer():
        return "{:,.1f}".format(v).replace(",", " ")
    return "{:,}".format(int(v)).replace(",", " ")


def _ratio(tris, base):
    """This version's tris as a share of Before's: '3.5%  (1:28)'."""
    if not tris or not base:
        return "-"
    pct = 100.0 * tris / base
    text = ("%.1f%%" % pct) if pct < 10 else ("%.0f%%" % pct)
    return text if tris >= base else "%s  (1:%s)" % (text, _num(round(base / tris)))


def _targets(context, scope):
    """Item ids an action works on: the checked parts, or the active one."""
    if scope == "CHECKED":
        return [r.item_id for r in context.scene.ttr_items if r.checked]
    row = _active(context)
    return [row.item_id] if row else []


class TTR_OT_check(bpy.types.Operator):
    bl_idname = "tt_retopo.check"
    bl_label = "Check Parts"
    action: StringProperty(default="SELECTED")

    @classmethod
    def description(cls, context, props):
        return {"SELECTED": "Check every part with a version selected in the viewport or Outliner",
                "SELECT": "Select the checked parts in the viewport (the versions currently shown)",
                "NONE": "Uncheck all parts"}.get(props.action, "")

    def execute(self, context):
        rows = context.scene.ttr_items
        if self.action == "NONE":
            for r in rows:
                r.checked = False
            return {"FINISHED"}
        if self.action == "SELECT":
            ids = {r.item_id for r in rows if r.checked}
            objs = [o for o in context.view_layer.objects if o.get("ttr_id") in ids and o.visible_get()]
            for o in context.selected_objects:
                o.select_set(False)
            for o in objs:
                o.select_set(True)
            if objs and context.view_layer.objects.active not in objs:
                context.view_layer.objects.active = objs[0]
            if len(objs) < len(ids):
                self.report({"INFO"}, "Selected %d of %d checked parts: the others are hidden in this view"
                            % (len({o["ttr_id"] for o in objs}), len(ids)))
            return {"FINISHED"}
        picked = {o.get("ttr_id") for o in context.selected_objects} - {None}
        hidden = 0
        for r in rows:
            if r.item_id in picked:
                r.checked = True
                hidden += r.item_id not in _visible
        if not picked:
            self.report({"WARNING"}, "No TT_retopo parts selected")
        elif hidden:
            self.report({"INFO"}, "Checked %d parts, %d of them not in this list" % (len(picked), hidden))
        return {"FINISHED"}


class TTR_OT_load(bpy.types.Operator):
    bl_idname = "tt_retopo.load_job"
    bl_label = "Load Job"
    bl_description = "Load the job folder (empty = newest job) and import all its parts"

    def execute(self, context):
        _object_mode(context)
        try:
            r = core.load_job(context.scene.ttr_job_path or None)
        except Exception as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        context.scene.ttr_job_path = r["job_dir"]
        self.report({"INFO"}, "Loaded %s: %d parts (%d new)" % (r["job_id"], r["parts"], r["imported"]))
        return {"FINISHED"}


class TTR_OT_clear(bpy.types.Operator):
    bl_idname = "tt_retopo.clear"
    bl_label = "Start Fresh"
    bl_description = ("Delete all TT_retopo parts (Before, Subdiv, Realtime) and their collections from this "
                      "Blender file and unload the job. Job folders on disk stay; Ctrl+Z undoes it")
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(
            self, event, title="Start Fresh?",
            message="Deletes all TT_retopo parts and collections in this file (Ctrl+Z undoes it)",
            confirm_text="Delete", icon="WARNING")

    def execute(self, context):
        if core.batch_running() or claude_runner.running():
            self.report({"ERROR"}, "Stop the running batch or Claude first")
            return {"CANCELLED"}
        _object_mode(context)
        n_obj, n_col = core.clear_scene()
        self.report({"INFO"}, "Removed %d object(s) and %d collection(s)" % (n_obj, n_col))
        return {"FINISHED"}


class TTR_OT_refresh(bpy.types.Operator):
    bl_idname = "tt_retopo.refresh"
    bl_label = "Refresh"
    bl_description = ("Re-read the job: imports parts added from Maya (Add Selected to Current Job), and "
                      "processed parts whose Subdiv or Realtime isn't in this file go back to pending")

    def execute(self, context):
        _object_mode(context)
        dropped = core.drop_removed()      # parts removed from the job in Maya
        if dropped:
            self.report({"INFO"}, "Deleted %d part(s) removed from the job" % dropped)
        present = core._objects_by_key()
        added = [it for it in core.read_manifest()["items"]
                 if it["status"] != "discarded" and (it["id"], "before") not in present]
        if added:
            _object_mode(context)
            core.load_job(core.job_dir())   # imports just the missing Before parts, then sorts and syncs
            self.report({"INFO"}, "Imported %d new part(s): %s" % (
                len(added), ", ".join(it["name"] for it in added[:5]) + (" ..." if len(added) > 5 else "")))
        n = core.reset_missing()
        core.clear_stale_mark_layers()
        core.sync_ui()
        if n:
            self.report({"WARNING"}, "%d part(s) had no Subdiv/Realtime in this file: back to pending" % n)
        return {"FINISHED"}


class TTR_OT_process(bpy.types.Operator):
    bl_idname = "tt_retopo.process"
    bl_label = "Process"
    bl_description = "Build Subdiv and Realtime versions within Max dev, one part at a time in the background"
    scope: StringProperty(default="PENDING")

    def execute(self, context):
        _object_mode(context)
        s = context.scene
        if self.scope in ("ACTIVE", "CHECKED"):
            ids = _targets(context, self.scope)
        else:
            ids = [r.item_id for r in s.ttr_items if r.status in ("pending", "redo")]
        try:
            core.start_batch(ids, s.ttr_tolerance)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        self.report({"INFO"}, "Processing %d part(s)" % len(ids))
        return {"FINISHED"}


class TTR_OT_redo_stage(bpy.types.Operator):
    bl_idname = "tt_retopo.redo_stage"
    bl_label = "Redo Stage"
    stage: StringProperty(default="rt")
    scope: StringProperty(default="ACTIVE")

    @classmethod
    def description(cls, context, props):
        what = "the checked parts" if props.scope == "CHECKED" else "this part"
        if props.stage == "subdiv":
            return "Rebuild only the Subdiv of %s (Realtime stays as it is)" % what
        return "Rebuild only the Realtime of %s from the current Subdiv, with the current Max dev" % what

    def execute(self, context):
        _object_mode(context)
        ids = _targets(context, self.scope)
        if not ids:
            return {"CANCELLED"}
        try:
            core.start_batch(ids, context.scene.ttr_tolerance, stages=(self.stage,))
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        return {"FINISHED"}


class TTR_OT_cancel(bpy.types.Operator):
    bl_idname = "tt_retopo.cancel"
    bl_label = "Stop"
    bl_description = "Stop after the current part (or stop Claude)"
    what: StringProperty(default="ALL")   # BATCH, CLAUDE or ALL: processing and Claude jobs run independently
    job: IntProperty(default=-1)          # with CLAUDE: just this Claude job

    def execute(self, context):
        if self.what in ("BATCH", "ALL"):
            core.cancel_batch()
        if self.what in ("CLAUDE", "ALL"):
            claude_runner.cancel(self.job if self.job >= 0 else None)
        return {"FINISHED"}


class TTR_OT_set_status(bpy.types.Operator):
    bl_idname = "tt_retopo.set_status"
    bl_label = "Set Status"
    status: StringProperty()
    scope: StringProperty(default="ACTIVE")

    @classmethod
    def description(cls, context, props):
        what = "the checked parts" if props.scope == "CHECKED" else "this part"
        return {"approved": "Approve %s: Send Approved to Maya exports it" % what,
                "rejected": "Reject %s: it won't go back to Maya" % what}.get(props.status, "")

    def execute(self, context):
        ids = _targets(context, self.scope)
        if not ids:
            return {"CANCELLED"}
        core.set_status(ids, self.status)
        if self.status == "approved":    # they leave To Do: don't let later buttons act on hidden checks
            for r in context.scene.ttr_items:
                if r.item_id in ids:
                    r.checked = False
        return {"FINISHED"}


class TTR_OT_remove(bpy.types.Operator):
    bl_idname = "tt_retopo.remove_parts"
    bl_label = "Remove from Job"
    bl_description = ("Take the part(s) out of the job: their Before, Subdiv and Realtime objects are deleted here "
                      "and they leave the list for good. Parts already imported in Maya stay there")
    scope: StringProperty(default="ACTIVE")

    def invoke(self, context, event):
        ids = _targets(context, self.scope)
        if not ids:
            return {"CANCELLED"}
        names = [r.name for r in context.scene.ttr_items if r.item_id in ids]
        return context.window_manager.invoke_confirm(
            self, event, title="Remove %d part(s) from the job?" % len(ids),
            message="%s%s\nThis can't be undone." % (", ".join(names[:4]), " ..." if len(names) > 4 else ""),
            confirm_text="Remove", icon="WARNING")

    def execute(self, context):
        ids = _targets(context, self.scope)
        if not ids:
            return {"CANCELLED"}
        busy = set(ids) & claude_runner._busy_ids()[0]
        if busy:
            self.report({"ERROR"}, "%d of them are in a running Claude job: wait for it or cancel it" % len(busy))
            return {"CANCELLED"}
        _object_mode(context)
        names = core.remove_parts(ids)
        self.report({"INFO"}, "Removed from the job: %s" % ", ".join(names[:5]) + (" ..." if len(names) > 5 else ""))
        return {"FINISHED"}


class TTR_OT_approve_unflagged(bpy.types.Operator):
    bl_idname = "tt_retopo.approve_unflagged"
    bl_label = "Approve All Unflagged"
    bl_description = "Approve every processed part that has no flag"

    def execute(self, context):
        n = core.approve_unflagged()
        self.report({"INFO"}, "Approved %d part(s)" % n)
        return {"FINISHED"}


class TTR_OT_send(bpy.types.Operator):
    bl_idname = "tt_retopo.send_to_maya"
    bl_label = "Send Approved to Maya"
    bl_description = "Write approved realtime parts to the job folder, then use TT_retopo > Import from Blender in Maya"

    def execute(self, context):
        _object_mode(context)
        m = core.cached_manifest()
        approved = {it["id"] for it in m["items"] if it["status"] == "approved"}
        split = [keep for item_id, role, keep, _x in core.duplicate_roles() if role == "rt" and item_id in approved]
        if split:
            self.report({"ERROR"}, "Not sent: %d approved part(s) are split into several objects (%s%s). Use Join "
                        "Pieces Back in the panel first" % (len(split), ", ".join(split[:3]),
                                                             " ..." if len(split) > 3 else ""))
            return {"CANCELLED"}
        sent = core.send_to_maya()
        self.report({"INFO"}, "Sent %d part(s) to Maya" % len(sent))
        return {"FINISHED"}


class TTR_OT_frame(bpy.types.Operator):
    bl_idname = "tt_retopo.frame"
    bl_label = "Frame"
    bl_description = "Frame the selected part in the viewport"

    def execute(self, context):
        _select_active(context.scene, context)
        active = context.view_layer.objects.active
        if active and not active.select_get():
            active.select_set(True)           # Overlay leaves the part unselected; frame needs a selection
            bpy.ops.view3d.view_selected()
            active.select_set(False)
        else:
            bpy.ops.view3d.view_selected()
        return {"FINISHED"}


class TTR_OT_toggle(bpy.types.Operator):
    bl_idname = "tt_retopo.toggle"
    bl_label = "Next Version"
    bl_description = "Cycle Before -> Subdiv -> Realtime (Alt+T in the 3D Viewport)"

    def execute(self, context):
        try:
            mode = core.toggle_view()
        except RuntimeError as ex:
            self.report({"WARNING"}, str(ex))
            return {"CANCELLED"}
        self.report({"INFO"}, "Showing %s" % VIEW_LABEL[mode])
        return {"FINISHED"}


class TTR_OT_ask_claude(bpy.types.Operator):
    bl_idname = "tt_retopo.ask_claude"
    bl_label = "Rework Parts"
    bl_description = ("Claude reruns the pipeline on the checked parts (or the highlighted part if none are "
                      "checked) following what you typed, if anything (flags don't matter), then writes a short "
                      "report. Works on copies in a hidden Blender, so you can keep working and processing here; "
                      "the results come back when it's done")

    def execute(self, context):
        s = context.scene
        ids = _targets(context, "CHECKED") or _targets(context, "ACTIVE")
        try:
            left_out = claude_runner.start(ids, s.ttr_tolerance, s.ttr_edit_request)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        s["ttr_edit_asked"] = s.ttr_edit_request.strip() or "Rework %d part(s)" % len(ids)
        s.ttr_edit_request = ""
        if left_out:
            self.report({"WARNING"}, "%d part(s) left out: already in another Claude job" % len(left_out))
        else:
            self.report({"INFO"}, "Claude is working on %d part(s)" % len(ids))
        return {"FINISHED"}


class TTR_OT_mark(bpy.types.Operator):
    bl_idname = "tt_retopo.mark"
    bl_label = "Mark for Claude"
    bl_description = ("Mark the selected vertices/edges/faces as a spot for Claude to fix, with the note above, "
                      "and check the part. Rework and Edit fix marked spots first")

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    def execute(self, context):
        s = context.scene
        done = []
        for obj in context.objects_in_mode_unique_data:
            if obj.get("ttr_id") is None:
                continue
            try:
                core.mark(obj, s.ttr_mark_note)
            except RuntimeError:
                continue                            # nothing selected on this one
            done.append(obj["ttr_id"])
        if not done:
            self.report({"WARNING"}, "Select part of a TT_retopo part first")
            return {"CANCELLED"}
        for r in s.ttr_items:
            if r.item_id in done:
                r.checked = True
        s.ttr_mark_note = ""
        self.report({"INFO"}, "Marked %d part(s) for Claude" % len(done))
        return {"FINISHED"}


class TTR_OT_reapply(bpy.types.Operator):
    bl_idname = "tt_retopo.reapply"
    bl_label = "Re-apply Last Result"
    bl_description = ("Copy Claude's last result into the scene again, over what's there now: after Ctrl+Z took "
                      "it back, or when it stayed out because you had changed the part. One undo step")
    kind: StringProperty(default="edit")   # "edit" (Claude Edit) or "pipeline" (Ask Claude)

    def execute(self, context):
        try:
            line = claude_runner.reapply(self.kind)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        context.scene["ttr_edit_last" if self.kind == "edit" else "ttr_claude_last"] = line
        self.report({"INFO"}, line)
        return {"FINISHED"}


class TTR_OT_apply_result(bpy.types.Operator):
    bl_idname = "tt_retopo.apply_result"
    bl_label = "Claude is done"
    bl_description = "Copy Claude's finished result into the scene (one undo step)"
    ask: BoolProperty(default=False, options={"SKIP_SAVE"})   # True: show the popup first
    job: IntProperty(default=-1)

    def invoke(self, context, event):
        if not self.ask:
            return self.execute(context)
        r = claude_runner._job(self.job)
        title = "Agent %d is done: apply its result?" % r["agent"] if r else "Claude is done: apply its result?"
        return context.window_manager.invoke_props_dialog(self, width=480, confirm_text="Apply", title=title)

    def draw(self, context):
        r = claude_runner._job(self.job)
        self.layout.label(text="%s, finished in the hidden Blender." % (r["label"] if r else "Claude"), icon="LIGHT_SUN")
        _wrapped(self.layout.box(), re.sub(r"\*\*|`", "", claude_runner.pending_summary(self.job)), width=70,
                 max_lines=12)
        self.layout.label(text="Not now: nothing changes; Apply / Not Now stay in the panel.", icon="INFO")

    def execute(self, context):
        try:
            claude_runner.apply_pending(self.job)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        return {"FINISHED"}


class TTR_OT_skip_result(bpy.types.Operator):
    bl_idname = "tt_retopo.skip_result"
    bl_label = "Not Now"
    bl_description = "Leave the scene as it is; Claude's result is kept for Re-apply Last Result"
    job: IntProperty(default=-1)

    def execute(self, context):
        claude_runner.skip_pending(self.job)
        return {"FINISHED"}


_work_size = {"t": 0.0, "value": (0, 0)}


def _cached_work_size():
    """claude_runner.work_size() at most every 10 s: it walks folders on the server."""
    import time
    if time.time() - _work_size["t"] > 10.0:
        _work_size["value"], _work_size["t"] = claude_runner.work_size(), time.time()
    return _work_size["value"]


class TTR_OT_clean_work(bpy.types.Operator):
    bl_idname = "tt_retopo.clean_work"
    bl_label = "Clean Up Claude Files"
    bl_description = ("Delete this job's Claude work folders (copies of meshes, renders, logs) and Claude's logs, "
                      "except for jobs still running or waiting for Apply. Re-apply Last Result has nothing left "
                      "afterwards")

    def invoke(self, context, event):
        n, size = claude_runner.work_size()
        return context.window_manager.invoke_confirm(
            self, event, title="Delete %d Claude work folder(s), %.0f MB?" % (n, size / 2**20),
            message="Running and waiting jobs are kept. Re-apply Last Result won't have anything left.",
            confirm_text="Delete", icon="WARNING")

    def execute(self, context):
        n, size = claude_runner.clean_work()
        _work_size["t"] = 0.0
        self.report({"INFO"}, "Deleted %d Claude work folder(s), %.0f MB" % (n, size / 2**20))
        return {"FINISHED"}


class TTR_OT_peek(bpy.types.Operator):
    bl_idname = "tt_retopo.peek"
    bl_label = "Look at Claude's Blender"
    what: StringProperty(default="look")
    job: IntProperty(default=-1)

    @classmethod
    def description(cls, context, props):
        return ("Open a render of the spot Claude is looking at, in your image viewer" if props.what == "look" else
                "Open a copy of Claude's hidden Blender in a normal Blender window to look around. It's a copy: "
                "changes there don't come back")

    def execute(self, context):
        try:
            claude_runner.peek(self.job, self.what)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        self.report({"INFO"}, "Opens in a moment (after Claude's current step)")
        return {"FINISHED"}


def _agents(layout, kind=None):
    """Pool display: free agents out of MAX_AGENTS, a row per working job (Look, Open, its own stop),
    and Apply / Not Now for finished jobs (of this kind; None: every kind)."""
    free, total = claude_runner.agents_free(), claude_runner.MAX_AGENTS
    row = layout.row(align=True)
    row.label(text="Claude agents: %d/%d available" % (free, total))
    for i in range(total):
        row.label(text="", icon="RADIOBUT_OFF" if i < free else "RADIOBUT_ON")
    for r in claude_runner.jobs():
        if r.get("pending"):
            if kind is not None and r["kind"] != kind:
                continue
            box = layout.row(align=True)
            box.alert = True
            box.label(text="Agent %d done: %s" % (r["agent"], r["label"]), icon="CHECKMARK")
            box.operator("tt_retopo.apply_result", text="Apply").job = r["id"]
            box.operator("tt_retopo.skip_result", text="Not Now").job = r["id"]
        elif claude_runner._active(r):
            line = layout.row(align=True)
            line.label(text="Agent %d: %s, %ds" % (r["agent"], r["label"], claude_runner.elapsed(r)), icon="SORTTIME")
            if r.get("chat"):
                line.operator("tt_retopo.bring_over", text="Bring Over", icon="IMPORT").job = r["id"]
            else:
                line.operator("tt_retopo.watch", text="", icon="CONSOLE").job = r["id"]
            if r.get("port"):
                op = line.operator("tt_retopo.peek", text="", icon="RESTRICT_RENDER_OFF")
                op.what, op.job = "look", r["id"]
                op = line.operator("tt_retopo.peek", text="", icon="BLENDER")
                op.what, op.job = "open", r["id"]
            op = line.operator("tt_retopo.cancel", text="", icon="CANCEL")
            op.what, op.job = "CLAUDE", r["id"]


def _reapply_button(layout, kind):
    when = claude_runner.last_result_time(kind)
    if when and not claude_runner.waiting(kind):
        op = layout.operator("tt_retopo.reapply", text="Re-apply Last Result (%s)" % when, icon="RECOVER_LAST")
        op.kind = kind


def _untagged(context):
    """Selected meshes whose TT_retopo tags are missing or don't match their name."""
    return [o for o in context.selected_objects if core.needs_retag(o)]


class TTR_OT_retag(bpy.types.Operator):
    bl_idname = "tt_retopo.retag"
    bl_label = "Retag Selected"
    bl_description = ("Tag selected meshes from their names: <Before name>_RT becomes that part's Realtime, "
                      "_SUBD its Subdiv. For meshes that lost their tags, or carry another part's tags (e.g. "
                      "duplicated and renamed). Skipped when the part already has one")

    def execute(self, context):
        done, skipped = core.retag(_untagged(context))
        for name, why in skipped:
            self.report({"WARNING"}, "%s: %s" % (name, why))
        self.report({"INFO"} if done else {"WARNING"}, "Retagged %d of %d" % (len(done), len(done) + len(skipped)))
        return {"FINISHED"} if done else {"CANCELLED"}


class TTR_OT_duplicates(bpy.types.Operator):
    bl_idname = "tt_retopo.duplicates"
    bl_label = "Split Parts"
    bl_description = ("A part's Realtime or Subdiv was split into several objects (e.g. P > Separate). Only one of "
                      "them would go to Maya. Join puts the pieces back into one object (Ctrl+Z undoes it); "
                      "keep pieces apart inside that object with Y / V instead")
    bl_options = {"REGISTER", "UNDO"}
    action: bpy.props.EnumProperty(items=[("SELECT", "Select", ""), ("JOIN", "Join", "")])

    def execute(self, context):
        dups = core.duplicate_roles()
        if self.action == "SELECT":
            names = {n for _i, _r, keep, extras in dups for n in [keep] + extras}
            if context.mode != "OBJECT":
                self.report({"WARNING"}, "Switch to Object Mode first")
                return {"CANCELLED"}
            for o in context.view_layer.objects:
                o.select_set(o.name in names and o.visible_get())
            first = bpy.data.objects.get(dups[0][2]) if dups else None
            if first and first.name in context.view_layer.objects:
                context.view_layer.objects.active = first
            shown = sum(1 for n in names if bpy.data.objects[n].visible_get())
            self.report({"INFO"}, "Selected %d of %d objects (hidden ones can't be selected)" % (shown, len(names)))
            return {"FINISHED"}
        done, skipped = core.join_duplicates(dups)
        for name, why in skipped:
            self.report({"WARNING"}, "%s: %s" % (name, why))
        self.report({"INFO"} if done else {"WARNING"}, "Joined pieces back into %d part(s)" % len(done))
        return {"FINISHED"} if done else {"CANCELLED"}


class TTR_OT_clear_marks(bpy.types.Operator):
    bl_idname = "tt_retopo.clear_marks"
    bl_label = "Clear Marks"
    bl_description = "Remove the highlighted part's marks (approving a part also clears them)"

    def execute(self, context):
        act = _active(context)
        if act:
            core.clear_marks(act.item_id)
        return {"FINISHED"}


class TTR_OT_mark_delete(bpy.types.Operator):
    bl_idname = "tt_retopo.mark_delete"
    bl_label = "Delete Mark"
    bl_description = "Remove this mark only; the part's other marks stay"
    index: IntProperty()

    def execute(self, context):
        act = _active(context)
        if act is None:
            return {"CANCELLED"}
        try:
            left = core.delete_mark(act.item_id, self.index)
        except RuntimeError as ex:
            self.report({"WARNING"}, str(ex))
            return {"CANCELLED"}
        self.report({"INFO"}, "Mark deleted, %d left" % left)
        return {"FINISHED"}


class TTR_OT_mark_rename(bpy.types.Operator):
    bl_idname = "tt_retopo.mark_rename"
    bl_label = "Rename Mark"
    bl_description = "Change this mark's note: what Claude reads as the problem at this spot"
    index: IntProperty()
    note: StringProperty(name="Note")

    def invoke(self, context, event):
        act = _active(context)
        marks = core._get(core.cached_manifest(), act.item_id).get("marks") or [] if act else []
        if not 0 <= self.index < len(marks):
            return {"CANCELLED"}
        self.note = marks[self.index].get("note", "")
        return context.window_manager.invoke_props_dialog(self, width=420, title="Rename mark %d" % (self.index + 1),
                                                          confirm_text="Rename")

    def draw(self, context):
        self.layout.prop(self, "note", text="")

    def execute(self, context):
        act = _active(context)
        if act is None:
            return {"CANCELLED"}
        try:
            core.rename_mark(act.item_id, self.index, self.note)
        except RuntimeError as ex:
            self.report({"WARNING"}, str(ex))
            return {"CANCELLED"}
        return {"FINISHED"}


class _EditStart:
    """Shared by Edit and Edit + Watch Window: same job, same agents; the second also opens the watcher."""
    watch = False

    def execute(self, context):
        s = context.scene
        try:
            r = claude_runner.start_edit(s.ttr_edit_request)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        s["ttr_edit_asked"] = s.ttr_edit_request.strip()
        s.ttr_edit_request = ""
        if self.watch:
            try:
                claude_runner.watch(r=r)
            except (RuntimeError, OSError) as ex:
                self.report({"WARNING"}, "Edit started, but the watch window didn't open: %s" % ex)
        return {"FINISHED"}


class TTR_OT_claude_edit(_EditStart, bpy.types.Operator):
    bl_idname = "tt_retopo.claude_edit"
    bl_label = "Claude Edit"
    bl_description = ("Claude makes the change you typed to the selected objects, on copies in a hidden Blender, "
                      "so you can keep working here; the changed meshes come back when it's done. Every request "
                      "starts fresh (Claude doesn't remember earlier ones), which keeps it cheap")


class TTR_OT_shape_chat(bpy.types.Operator):
    bl_idname = "tt_retopo.shape_chat"
    bl_label = "Chat Window"
    bl_description = ("Chat with Claude in a console window about the selected objects. Like Edit, it works on "
                      "copies in a hidden Blender (one agent while the window is open): you see each step and "
                      "can give direction, and when it's stuck it asks you, opening a render of the spot. "
                      "Bring Edits Over copies its meshes here any time; closing the window offers the rest. "
                      "What you typed in the box is its first message")

    def execute(self, context):
        s = context.scene
        try:
            claude_runner.start_chat(s.ttr_edit_request)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        if s.ttr_edit_request.strip():
            s["ttr_edit_asked"] = s.ttr_edit_request.strip()
            s.ttr_edit_request = ""
        self.report({"INFO"}, "Chat window opens once the hidden Blender is up (a few seconds)")
        return {"FINISHED"}


class TTR_OT_bring_over(bpy.types.Operator):
    bl_idname = "tt_retopo.bring_over"
    bl_label = "Bring Edits Over"
    bl_description = ("Copy the meshes Claude has changed in this chat into your scene now (one undo step). "
                      "Claude's version always replaces yours; only a mesh in Edit Mode stays, with Claude's next to it as <name>_CLAUDE")
    bl_options = {"REGISTER"}
    job: bpy.props.IntProperty()

    def execute(self, context):
        if any(o.mode == "EDIT" for o in context.objects_in_mode):
            self.report({"WARNING"}, "Leave Edit Mode first")
            return {"CANCELLED"}
        try:
            line = claude_runner.bring_over(self.job)
        except (RuntimeError, OSError, ValueError) as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        self.report({"INFO"}, line)
        return {"FINISHED"}


class TTR_OT_watch(bpy.types.Operator):
    bl_idname = "tt_retopo.watch"
    bl_label = "Watch"
    bl_description = "Open a console window that shows this Claude job's steps live (closing it doesn't stop the job)"
    job: bpy.props.IntProperty()

    def execute(self, context):
        try:
            claude_runner.watch(self.job)
        except (RuntimeError, OSError) as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        return {"FINISHED"}


def _reply(context, source):
    """Claude's text as the panel shows it: the Ask Claude report, or the last Claude Edit exchange."""
    s = context.scene
    if source == "EDIT":
        text = "You: %s\n\n%s" % (s.get("ttr_edit_asked", ""), s.get("ttr_edit_last", ""))
    else:
        text = s.get("ttr_claude_last") or core.summary()["report"]
    return re.sub(r"\*\*|`", "", text or "").strip()


class TTR_OT_reply_text(bpy.types.Operator):
    bl_idname = "tt_retopo.reply_text"
    bl_label = "Claude's Text"
    bl_description = "Copy Claude's text, or open it in a Text Editor window where you can select any part of it"
    source: EnumProperty(items=[("REPORT", "Report", ""), ("EDIT", "Edit", "")])
    action: EnumProperty(items=[("COPY", "Copy", "Copy to the clipboard"),
                                ("OPEN", "Open", "Open in a Text Editor window, selectable")])

    @classmethod
    def description(cls, _context, props):
        return ("Copy Claude's text to the clipboard" if props.action == "COPY" else
                "Open Claude's text in a Text Editor window, where you can select and copy any part of it")

    def execute(self, context):
        text = _reply(context, self.source)
        if self.action == "COPY":
            context.window_manager.clipboard = text
            self.report({"INFO"}, "Copied Claude's text")
            return {"FINISHED"}
        name = "Claude Edit" if self.source == "EDIT" else "Claude report"
        txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
        txt.from_string(text)
        for win in context.window_manager.windows:   # reuse a Text Editor that's already open
            for area in win.screen.areas:
                if area.type == "TEXT_EDITOR":
                    area.spaces.active.text = txt
                    area.tag_redraw()
                    return {"FINISHED"}
        bpy.ops.wm.window_new()
        win = context.window_manager.windows[-1]
        area = max(win.screen.areas, key=lambda a: a.width * a.height)
        area.type = "TEXT_EDITOR"
        space = area.spaces.active
        space.text, space.show_word_wrap = txt, True
        with context.temp_override(window=win, area=area):
            bpy.ops.screen.screen_full_area()
        return {"FINISHED"}


def _reply_buttons(row, source):
    for action, icon in (("COPY", "COPYDOWN"), ("OPEN", "TEXT")):
        op = row.operator("tt_retopo.reply_text", text="", icon=icon, emboss=False)
        op.source, op.action = source, action


class TTR_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    claude_path: StringProperty(name="Claude Code CLI", subtype="FILE_PATH",
                                description="claude.exe (empty = find automatically)")
    blender_mcp_path: StringProperty(name="Blender MCP server", subtype="FILE_PATH",
                                     description="blender-mcp.exe (empty = find automatically)")
    claude_model: EnumProperty(name="Claude model", default="opus", items=[
        ("opus", "Opus", "Most capable, several times the cost of Sonnet"),
        ("sonnet", "Sonnet", "Cheaper; fine for simple retopo settings"),
        ("haiku", "Haiku", "Cheapest, for simple edits"),
        ("default", "Claude Code default", "Whatever the Claude Code CLI is set to"),
    ], description="Model for Ask Claude and the Shape Chat window")

    def draw(self, context):
        self.layout.prop(self, "claude_path")
        self.layout.prop(self, "blender_mcp_path")
        self.layout.prop(self, "claude_model")


def _wrapped(layout, text, width=48, max_lines=None):
    col = layout.column(align=True)
    lines = [line for para in text.splitlines() for line in (textwrap.wrap(para, width) or [""])]
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines - 1] + [lines[max_lines - 1][:width - 3] + "..."]
    for line in lines:
        col.label(text=line)


class TTR_PT_review(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "TT_retopo"
    bl_label = "TT_retopo"

    def draw(self, context):
        s = context.scene
        layout = self.layout
        row = layout.row(align=True)
        row.prop(s, "ttr_job_path", text="")
        row.operator("tt_retopo.load_job", text="", icon="IMPORT")
        row.operator("tt_retopo.refresh", text="", icon="FILE_REFRESH")
        if not len(s.ttr_items):
            layout.label(text="Load a job exported from Maya")
            if bpy.data.collections.get("TT_retopo"):
                layout.operator("tt_retopo.clear", icon="TRASH")
            return
        manifest = core.cached_manifest()
        unit = manifest["source"]["linear_unit"]
        sm = core.summary()

        views = layout.row()
        views.scale_y = 1.3
        views.prop(s, "ttr_view", expand=True)       # Alt+T still cycles them
        n_appr = sum(1 for r in s.ttr_items if r.status in APPROVED)
        toggles = layout.row(align=True)
        toggles.prop(s, "ttr_hide_approved", text="Hide Approved (%d)" % n_appr,
                     icon="HIDE_ON" if s.ttr_hide_approved else "HIDE_OFF")
        toggles.prop(s, "ttr_uv_checker", text="UV Checker", icon="TEXTURE")
        act = _active(context)
        if s.ttr_view == "OVERLAY" and act and act.tris_after:
            lim = core.heat_limit(act.item_id)
            legend = layout.row(align=True)
            legend.alignment = "CENTER"
            for icon, text in (("STRIP_COLOR_05", "0"), ("STRIP_COLOR_04", "%.3g" % (lim / 2)),
                               ("STRIP_COLOR_03", "%.3g" % lim), ("STRIP_COLOR_01", "%.3g+ %s" % (2 * lim, unit))):
                legend.label(text=text, icon=icon)

        st = sm["status"]
        box = layout.box()
        box.label(text="%d parts   %s -> %s tris (-%.0f%%)" % (
            sm["parts"], _count(sm["tris_before"]), _count(sm["tris_rt"]),
            100 - sm["tris_rt"] / max(1, sm["tris_before"]) * 100))
        box.label(text="  ".join("%s %d" % (k, v) for k, v in sorted(st.items())))

        # processing
        work = layout.box()
        work.prop(s, "ttr_tolerance", text="Max dev (%s)" % unit)
        if core.batch_running() or claude_runner.pipeline_running():
            r = work.row()
            if core.batch_running():
                done, total = core.batch_progress()
                r.progress(factor=done / max(1, total), text="Processing %d / %d" % (done, total))
                r.operator("tt_retopo.cancel", text="", icon="CANCEL").what = "BATCH"
            else:
                r.label(text="Claude is working... %ds" % claude_runner.elapsed(), icon="SORTTIME")
                r.operator("tt_retopo.cancel", text="", icon="CANCEL").what = "CLAUDE"
        else:
            r = work.row(align=True)
            r.scale_y = 1.4
            n = st.get("pending", 0) + st.get("redo", 0)
            op = r.operator("tt_retopo.process", text="Process %d Pending" % n, icon="MOD_DECIM")
            op.scope = "PENDING"
            n_checked = sum(1 for x in s.ttr_items if x.checked)
            sub = r.row(align=True)
            sub.enabled = n_checked > 0
            op = sub.operator("tt_retopo.process", text="Process %d Checked" % n_checked)
            op.scope = "CHECKED"
            mk = work.row(align=True)
            if context.mode == "EDIT_MESH":
                mk.prop(s, "ttr_mark_note", text="", icon="GREASEPENCIL")
                mk.operator("tt_retopo.mark", text="Mark", icon="PINNED")
            else:
                mk.label(text="To point Claude at a spot: Tab, select it, Mark", icon="PINNED")
        reply = s.get("ttr_claude_last") or sm["report"]
        if reply:
            head = work.row()
            head.prop(s, "ttr_show_reply", text="Claude's report", emboss=False,
                      icon="DISCLOSURE_TRI_DOWN" if s.ttr_show_reply else "DISCLOSURE_TRI_RIGHT")
            _reply_buttons(head.row(align=True), "REPORT")
            _wrapped(work, re.sub(r"\*\*|`", "", reply), max_lines=None if s.ttr_show_reply else 4)
        _reapply_button(work, "pipeline")

        # review by exception
        n_checked = sum(1 for r in s.ttr_items if r.checked)
        tabs = layout.row(align=True)
        tabs.prop_enum(s, "ttr_list_filter", "ALL")
        tabs.prop_enum(s, "ttr_list_filter", "CHECKED", text="Checked (%d)" % n_checked)
        tabs.prop_enum(s, "ttr_list_filter", "APPROVED")
        layout.template_list("TTR_UL_items", "", s, "ttr_items", s, "ttr_index", rows=6)
        busy = core.batch_running() or claude_runner.pipeline_running()
        r = layout.row(align=True)
        op = r.operator("tt_retopo.check", text="Check All Selected", icon="CHECKBOX_HLT")
        op.action = "SELECTED"
        sub = r.row(align=True)
        sub.enabled = n_checked > 0
        op = sub.operator("tt_retopo.check", text="Select All Checked", icon="RESTRICT_SELECT_OFF")
        op.action = "SELECT"
        op = sub.operator("tt_retopo.check", text="Uncheck All", icon="CHECKBOX_DEHLT")
        op.action = "NONE"
        n_untagged = len(_untagged(context))
        if n_untagged:
            layout.operator("tt_retopo.retag", text="Retag %d Selected (by name)" % n_untagged,
                            icon="LINKED")
        dups = core.duplicate_roles()
        if dups:
            box = layout.box()
            box.alert = True
            box.label(text="%d part(s) split into several objects: only one goes to Maya" % len(dups), icon="ERROR")
            col = box.column(align=True)
            for item_id, role, keep, extras in dups[:5]:
                col.label(text="%s: %s + %d piece(s)" % ("Realtime" if role == "rt" else "Subdiv", keep, len(extras)))
            if len(dups) > 5:
                col.label(text="... and %d more" % (len(dups) - 5))
            r = box.row(align=True)
            r.operator("tt_retopo.duplicates", text="Select Them", icon="RESTRICT_SELECT_OFF").action = "SELECT"
            r.operator("tt_retopo.duplicates", text="Join Pieces Back", icon="AUTOMERGE_ON").action = "JOIN"
        row = _active(context)
        if row:
            it = next(i for i in manifest["items"] if i["id"] == row.item_id)
            box = layout.box()
            head = box.row()
            head.label(text=it["name"], icon=STATUS_ICON.get(it["status"], "DOT"))
            head.operator("tt_retopo.frame", text="", icon="ZOOM_SELECTED")
            for flag in it.get("flags") or []:
                box.label(text=flag, icon="ERROR")
            stats = dict(it.get("stats") or {})
            stats.update(core.live_stats(row.item_id))   # the meshes as they are now, hand edits included
            grid = box.grid_flow(row_major=True, columns=4, even_columns=True, align=True)
            for label in ("", "Before", "Subdiv", "Realtime"):
                grid.label(text=label)
            for label, key in (("Tris", "tris"), ("Verts", "verts"), ("GPU verts", "gpu_verts"), ("Quads %", "quads_pct")):
                grid.label(text=label)
                for role in ("before", "subdiv", "rt"):
                    grid.label(text=_num((stats.get(role) or {}).get(key)))
            base = (stats.get("before") or {}).get("tris")
            grid.label(text="Tris vs Before")
            for role in ("before", "subdiv", "rt"):
                tris = (stats.get(role) or {}).get("tris")
                grid.label(text=_ratio(tris, base))
            dev = it.get("deviation")
            if dev:
                box.label(text="Deviation max %.4g %s (%.3f%% of size), mean %.3g" %
                          (dev["max_src"], unit, dev["max_pct_diag"], dev["mean_src"]))
            if it.get("note"):
                _wrapped(box.box(), "Claude: " + it["note"])
            if it.get("user_note"):
                box.label(text="Your note: " + it["user_note"], icon="TEXT")
            if it.get("marks"):
                mb = box.box()
                head = mb.row()
                head.label(text="Marked for Claude: %d" % len(it["marks"]), icon="PINNED")
                head.operator("tt_retopo.clear_marks", text="Clear All", icon="X")
                for i, mk in enumerate(it["marks"]):
                    picked = mk.get("picked", "verts")
                    border = mk.get("open_border")
                    line = mb.row(align=True)
                    line.label(text="%d. %s (%d %s on %s%s)" % (
                        i + 1, mk["note"] or "no note", mk.get(picked, mk["verts"]), picked, mk["role"],
                        ", hole rim: %d edges" % sum(r["edges"] for r in border) if border else ""))
                    line.operator("tt_retopo.mark_rename", text="", icon="GREASEPENCIL").index = i
                    line.operator("tt_retopo.mark_delete", text="", icon="X").index = i
            # one set of buttons: the checked parts if any are checked, otherwise this part
            scope = "CHECKED" if n_checked else "ACTIVE"
            suffix = " %d Checked" % n_checked if n_checked else ""
            actions = box.row(align=True)
            for status, text, icon in (("approved", "Approve", "CHECKMARK"), ("rejected", "Reject", "CANCEL")):
                op = actions.operator("tt_retopo.set_status", text=text + suffix, icon=icon)
                op.status, op.scope = status, scope
            actions.operator("tt_retopo.remove_parts", text="", icon="TRASH").scope = scope
            stages = box.row(align=True)
            stages.enabled = not busy
            for stage, text, icon in (("subdiv", "Redo Subdiv", "MOD_REMESH"), ("rt", "Redo Realtime", "MOD_DECIM")):
                op = stages.operator("tt_retopo.redo_stage", text=text + suffix, icon=icon)
                op.stage, op.scope = stage, scope

        layout.separator()
        r = layout.row()
        r.enabled = st.get("done", 0) > 0
        r.operator("tt_retopo.approve_unflagged", text="Approve %d Unflagged" % st.get("done", 0), icon="CHECKBOX_HLT")
        r = layout.row()
        r.scale_y = 1.4
        r.enabled = st.get("approved", 0) > 0
        r.operator("tt_retopo.send_to_maya", text="Send %d Approved to Maya" % st.get("approved", 0), icon="EXPORT")
        layout.separator()
        layout.operator("tt_retopo.clear", icon="TRASH")


class TTR_PT_edit(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "TT_retopo"
    bl_label = "Claude"

    def draw(self, context):
        s = context.scene
        layout = self.layout
        if not len(s.ttr_items):
            layout.label(text="Load a job first")
            return
        layout.label(text="What should Claude do?")
        layout.prop(s, "ttr_edit_request", text="", icon="TEXT")
        n_sel = len(claude_runner.edit_targets())     # a selected Before counts as its part's Realtime
        n_checked = sum(1 for x in s.ttr_items if x.checked)
        act = _active(context)
        free = claude_runner.agents_free()
        typed = bool(s.ttr_edit_request.strip())
        if not free:
            layout.label(text="All %d Claude agents are busy" % claude_runner.MAX_AGENTS, icon="SORTTIME")
        r = layout.row(align=True)
        r.scale_y = 1.4
        rework = r.row(align=True)
        rework.enabled = (bool(n_checked) or act is not None) and free > 0
        rework.operator("tt_retopo.ask_claude", icon="MOD_DECIM",
                        text="Rework %d Checked" % n_checked if n_checked else "Rework Highlighted")
        edit = r.row(align=True)
        edit.enabled = typed and n_sel > 0 and free > 0
        edit.operator("tt_retopo.claude_edit", icon="LIGHT_SUN", text="Edit %d Selected" % n_sel)
        r = layout.row()
        r.enabled = n_sel > 0 and free > 0
        r.operator("tt_retopo.shape_chat", icon="CONSOLE", text="Chat Window on %d Selected" % n_sel)
        _agents(layout)
        asked = s.get("ttr_edit_asked")
        if asked:
            box = layout.box()
            reply = s.get("ttr_edit_last")
            if reply:
                _reply_buttons(box.row(align=True), "EDIT")
            _wrapped(box, "You: " + asked)
            if reply:
                _wrapped(box, re.sub(r"\*\*|`", "", reply))
        _reapply_button(layout, "edit")
        n, size = _cached_work_size()
        if n:
            layout.operator("tt_retopo.clean_work", icon="TRASH",
                            text="Clean Up Claude Files (%d, %.0f MB)" % (n, size / 2**20))


_classes = (TTR_Item, TTR_UL_items, TTR_OT_check, TTR_OT_load, TTR_OT_clear, TTR_OT_refresh, TTR_OT_process, TTR_OT_redo_stage, TTR_OT_cancel,
            TTR_OT_set_status, TTR_OT_remove, TTR_OT_peek, TTR_OT_clean_work, TTR_OT_mark_delete, TTR_OT_mark_rename,
            TTR_OT_approve_unflagged, TTR_OT_send, TTR_OT_frame, TTR_OT_toggle, TTR_OT_ask_claude, TTR_OT_claude_edit,
            TTR_OT_mark, TTR_OT_clear_marks, TTR_OT_shape_chat, TTR_OT_bring_over, TTR_OT_watch, TTR_OT_reply_text, TTR_OT_retag, TTR_OT_duplicates,TTR_OT_reapply, TTR_OT_apply_result, TTR_OT_skip_result,
            TTR_Preferences,
            TTR_PT_review, TTR_PT_edit)
_keymaps = []
_props = ("ttr_items", "ttr_index", "ttr_job_path", "ttr_view", "ttr_uv_checker", "ttr_tolerance",
          "ttr_show_reply", "ttr_hide_approved", "ttr_list_filter", "ttr_edit_request", "ttr_mark_note")


def register():
    for c in _classes:
        bpy.utils.register_class(c)
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name="Object Mode", space_type="EMPTY")
        _keymaps.append((km, km.keymap_items.new("tt_retopo.toggle", "T", "PRESS", alt=True)))
    S = bpy.types.Scene
    S.ttr_items = CollectionProperty(type=TTR_Item)
    S.ttr_index = IntProperty(update=_select_active)
    S.ttr_job_path = StringProperty(name="Job", subtype="DIR_PATH",
                                    description="TT_retopo job folder (empty = newest job)")
    S.ttr_view = EnumProperty(name="View", update=_view_changed, items=[
        ("BEFORE", "Before", "Original CAD meshes"),
        ("SUBDIV", "Subdiv", "Clean quads (base for realtime)"),
        ("RT", "Realtime", "Optimized realtime meshes"),
    ], default="RT")
    S.ttr_uv_checker = BoolProperty(
        name="UV Checker", default=False, update=_view_changed,
        description="Show a UV grid on every part instead of its materials, in whichever version you're looking "
                    "at (Before, Subdiv or Realtime). Your materials come back when you turn it off; Maya "
                    "always gets them")
    S.ttr_hide_approved = BoolProperty(
        name="Hide Approved", default=False, update=_view_changed,
        description="Hide approved parts and parts sent to Maya in the viewport, in every version")
    S.ttr_tolerance = FloatProperty(name="Max deviation", default=0.2, min=0.0, precision=3,
                                    description="Largest allowed distance from the original surface, in Maya units")
    S.ttr_show_reply = BoolProperty(name="Show full report", default=False)
    S.ttr_edit_request = StringProperty(
        name="What should Claude do?",
        description="For Edit: the change, e.g. 'close the hole in this pipe and keep it round'. For Rework "
                    "(optional): how to rerun the pipeline, e.g. 'keep bolt holes round, max 1 mm on flanges'. "
                    "For the Chat Window: its first message")
    S.ttr_mark_note = StringProperty(
        name="Mark note", description="What's wrong here, e.g. 'faceted, make it round', 'gap, close it'")
    S.ttr_list_filter = EnumProperty(name="List", items=[
        ("ALL", "To Do", "Every part not approved yet"),
        ("CHECKED", "Checked", "The parts you checked"),
        ("APPROVED", "Approved", "Approved parts, also those sent to or imported in Maya"),
    ], default="ALL")
    _subscribe()
    bpy.app.handlers.load_post.append(_subscribe)   # msgbus subscriptions are dropped when a file loads
    overlay.register()



def unregister():
    overlay.unregister()
    bpy.msgbus.clear_by_owner(_msgbus_owner)
    if _subscribe in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_subscribe)
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()
    for p in _props:
        delattr(bpy.types.Scene, p)
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
