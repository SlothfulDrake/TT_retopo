# TT_retopo

TT_retopo takes whole CAD assets (hundreds of parts) from Maya 2023 to Blender 5.2. There it
builds two retopo stages for every part, and you review only the parts that need attention. The
realtime meshes then go back to Maya.

| Version | What it is | Where |
|---|---|---|
| **Before** | the CAD mesh from Maya | Blender, and the untouched originals in Maya |
| **Subdiv** | clean quads: overlapping vertices merged (within 0.01 mm, or 0.0001% of the part's size if that's larger), degenerate geometry removed, triangle pairs joined into quads. Same shape and same UVs. This is the base for the realtime mesh | Blender only |
| **Realtime** | made from Subdiv: flat faces merged, triangulated, then decimated to the lowest triangle count within **Max dev** of Before | Blender, then Maya under `TTR:move_GRP` |

All three versions sit in the same place, overlapping. **Your original Maya hierarchy is never
edited.**

---

## Manual round trip

### 1. Maya: send the asset
1. Select the asset (or any groups/meshes). Selecting a group includes every mesh inside it.
2. Click **TT_retopo > Export Selected to Blender**, or the **Exp** button on the shelf.

All parts go into one file: `<scene folder>/TT_retopo/<date_time>_<scene>/before/asset.obj`, a
**new job**. For example, 100 parts exported in 0.4 s. Nothing in the Maya scene changes. Save the
scene first: an unsaved scene has no folder to export to.

**Everything stays in the pipeline's scene folder.** A job folder holds the manifest, the Before and
After OBJs, and Blender's Claude work folders and logs. It sits in `TT_retopo/` next to the Maya scene:
```
props/aerzen_gr_01/scenes/aerzen_gr_01_v023.ma
props/aerzen_gr_01/scenes/aerzen_gr_01_v002.blend
props/aerzen_gr_01/scenes/TT_retopo/20261110_162802_aerzen_gr_01_v019/manifest.json, before/, after/, ...
```
Save the .blend in the same scenes folder (**Create Blender File** does that), and Maya and Blender
find the same jobs with no setting. The environment variable `TT_RETOPO_JOBS` overrides the folder.
Jobs made earlier in the shared `~/TT_retopo/jobs` are still found. **TT_retopo > Move Old Jobs Next
to Their Scenes...** moves them (close Blender's Claude chats first); a .blend that had one loaded
follows it to its new place when opened.

**Adding parts later**: select them and click **TT_retopo > Add Selected to Current Job** (shelf
**Add**). Maya asks which job ("current" = see **Switch Job** below; **Other Job...** picks
another folder), then adds them as new pending parts numbered after the last one, in their own
`before/add_<time>.obj`. Parts already in that job are skipped. In Blender, click the **refresh**
icon next to the job field: it imports just the new Before parts. Don't use Export Selected for
this: a new job numbers its parts from p0000 again, which clashes with the job you have loaded.

**Maya scene, Blender file and job must be the same asset.** The asset is the file name without
folder, extension and the `_v###` version with anything after it (`_v002.test`, autosave
`_v019.0001`), ignoring case: `aerzen_gr_01_v023.ma`,
`aerzen_gr_01_v002.blend` and the job `20261110_162802_aerzen_gr_01_v019` are all `aerzen_gr_01`, so
they work together; versions don't have to match. A job of another asset is never used:
- Maya only sees jobs of the open scene's asset (Import, Add, Switch Job, the menu's job line). With
  none, it says to export from this scene first.
- Blender's load (empty field) takes the newest job of the .blend's asset and refuses a job folder of
  another asset. When you open a .blend, the job of the file open before is forgotten, and a job of
  another asset (say you used Save As with a new name) is unloaded with a message in the console.
- An unsaved Maya scene or .blend has no asset yet, so it may use any job.

**Switch Job**: every Maya command (Import, Re-import, Add, Discard, Open Folder) works on the
**current job**, shown greyed out at the top of the TT_retopo menu. By default it **follows
Blender**: it's the job of this scene's asset whose manifest Blender wrote last. **TT_retopo >
Switch Job...** (shelf **Job**) lists this asset's jobs with their part counts and last change.
Pick one to pin it, or pick **Follow Blender** to go back. The pin is saved in Maya's preferences
(optionVar `ttrJob`), so it lasts across Maya restarts and nothing is stored in the scene; a pin of
another asset is ignored while a different scene is open.

### 2. Blender: load and process
**Shortcut from Maya: TT_retopo > Create Blender File.** It makes `<asset>_v###.blend` in the Maya
scene's folder, one version after the highest `.blend` of that asset there (`v001` if none), with
Maya's current job already loaded, then offers to open it. Without a job yet the file is empty. It
uses the newest Blender that has the TT_retopo add-on; set another with
`cmds.optionVar(stringValue=('ttrBlenderExe', r'C:\...\blender.exe'))`. The job is then already
loaded, so you can skip the loading below.

1. In the 3D Viewport, press **N** and open the **TT_retopo** tab.
2. Save the .blend under the asset's name first (e.g. `aerzen_gr_01_v001.blend`), then leave the
   job folder field empty and click the import icon to load that asset's newest job. All parts
   are imported in one go, placed exactly as in Maya. The Maya group hierarchy is rebuilt as
   nested collections inside each version's collection: `..._BEFORE/…/move_GRP/base_GRP/…`, and
   the same groups with `_SUBD` / `_RT` on the end for the other two versions. Loading again sorts
   parts from older jobs into it too. The job's statuses live on disk, not in the .blend: if you
   open a file saved before some parts were processed, loading (or the refresh icon) puts those
   parts back to pending, keeping their settings, so **Process N Pending** rebuilds them.
3. Set **Max dev**: the largest allowed distance from the original, in Maya units (0.2 = 2 mm
   in a cm scene).
4. Click **Process N Pending**. Parts are processed one at a time in the background, with a
   progress bar. ✕ stops the run after the current part.

**Switch versions** with the **Before | Subdiv | Realtime** buttons, or **Alt+T** to cycle them.
**UV Checker** (next to Hide Approved) puts a numbered color grid on every part instead of its
materials, in whichever version you're looking at, to check the UVs: stretching, seams, flipped or
overlapping islands and texel density across parts. Your materials aren't touched: the grid sits on
top as an object-level material and goes away when you turn it off, and Send to Maya always writes
the real materials. The deviation numbers are in the part's box (Deviation max / mean).

### 3. Blender: review by exception
A part is **flagged** when:
- it *failed*, or
- it goes *over tolerance* (even the cleanup alone exceeds Max dev), or
- its *Subdiv was rebuilt*: the Subdiv is further than Max dev from the Before, so it was reshaped on
  purpose (by you, by Claude, or copied from a Realtime). Redo Realtime then treats the Subdiv as the
  shape to keep and reduces as far as it stays within Max dev of the Subdiv; the flag shows how far
  the result is from the Before. Moved or mirrored Subdiv objects are fine: the Realtime lands
  where the Subdiv is. A Process (both stages) rebuilds the Subdiv from the Before and drops your
  rebuild, so use Redo Realtime for these parts, or
- it gets a *low gain*: less than 10% reduction on a part with 1,000 or more triangles. Small
  parts like bolts and plates are never flagged for this.

The list has three tabs:
- **To Do**: every part that isn't approved yet. Flagged parts show a warning icon and their flag.
- **Checked (N)**: the parts you checked, with how many there are.
- **Approved**: approved parts, together with parts already sent to or imported in Maya. Approving
  checked parts unchecks them, so they leave To Do and Checked.

In the viewport, approved parts are **yellow** and parts sent to Maya are **green**; the rest are
grey. That's the solid shading's Object color, which the Before / Subdiv / Realtime views switch on
(Deviation uses its own colors and switches back when you leave it).

**Hide Approved (N)**, under the view buttons, hides approved parts and parts sent to Maya in every
version, so only the work left stays in view. Parts you approve while it's on disappear right away;
reject one and it comes back. Turn it off to see them again. Parts you hid yourself (H) stay hidden
either way, and Deviation still shows the highlighted part even if it's approved.

Select a part to see:
- Before / Subdiv / Realtime stats: triangles, vertices, GPU vertices, quads %
- the deviation
- its flags

Clicking a part in the viewport or Outliner highlights its row, so the Redo buttons,
Approve/Reject and Rework act on what you picked last (unless parts are checked, see below).

For each part:
- **Approve** or **Reject**.
- **Redo Subdiv** rebuilds only that part's Subdiv. Realtime, its stats and its status stay as
  they are.
- **Redo Realtime** rebuilds only Realtime from the *current* Subdiv, using the current
  **Max dev**. Hand edits you made to the Subdiv in Blender are kept.
- **Approve** marks the part for **Send Approved to Maya**. **Reject** keeps it out of the export,
  so Maya keeps only the original.
- **Remove from Job** (the bin icon next to Reject) takes the part out of the job for good, after a
  confirmation: its Before, Subdiv and Realtime objects are deleted in Blender and it leaves the list.
  It can't be undone, but you can add the part again from Maya with **Add Selected to Current Job**
  (it gets a new id). Anything already imported in Maya stays there. Parts in a running Claude job
  can't be removed. From Maya: select the originals (or their After parts) and use **TT_retopo >
  Remove Selected from Current Job...**; Blender deletes them at its next **Refresh** (or job load).

**Several parts at once**: tick the checkbox on each row, or select the parts in the viewport or
Outliner (any version: Before, Subdiv or Realtime) and click **Check All Selected**. It adds to the
checks you already have, and tells you if some checked parts aren't in the current list tab. While
any part is checked, the buttons act on all the checked parts and say
so (for example **Approve 3 Checked**). With nothing checked, they act on the highlighted part.
**Process N Checked** (next to Process Pending) builds both stages for the checked parts.
TT_retopo knows a part's versions by tags on the objects, not by name. If a Subdiv or Realtime lost
its tags (for example you swapped in a `_CLAUDE` copy and renamed it), select it: **Retag N Selected
Untagged (by name)** appears and tags it again from its name (`<Before name>_RT` / `_SUBD`, also
with `_CLAUDE` or a `.001` ending), and re-measures a Realtime. A part that already has a tagged
object in that role is skipped, so delete or untag the old one first.

**Splitting and joining parts.** Each part is one Maya mesh: one Before, one Subdiv, one Realtime.
- **Split:** keep the pieces inside the part's `_RT` object (Edit Mode, **Y** / **V**). Don't use
  **P > Separate**: the new object copies the part's tags, and only one of the objects would go to
  Maya. If it happens anyway, a red box in the panel lists the split parts. **Select Them** selects
  them, **Join Pieces Back** joins them into the object named `<Before name>_RT` (Ctrl+Z undoes it),
  and **Send to Maya** refuses approved parts that are still split. Separate in Maya after Import if
  you need separate nodes there.
- **Join A and B into A:** Ctrl+J B's `_RT` into A's `_RT` (A active; same for `_SUBD`), **Reject**
  B (only a rejected part isn't rebuilt when its Realtime is gone), approve A even if flagged (it's
  measured against A's Before only), and don't Process A again (that rebuilds it from A alone).
- **Never delete or join Befores:** refresh imports any missing Before again.
**Select All Checked** selects the checked parts in the viewport, in the version you're viewing.
**Uncheck All** clears the checks.

Both Redo buttons reuse the part's previous settings (including ones Claude tuned) and run in
the background. Use the search box under the list to find a part by name; `*` works as a
wildcard. **Process** on a whole part rebuilds both stages, so it overwrites hand edits to
Subdiv.

**The Claude panel** (under the TT_retopo one) has one text box, **What should Claude do?**, and
three buttons. The buttons say what they'll act on and grey out when there's nothing:

| Button | Acts on | What Claude does | Text |
|---|---|---|---|
| **Rework N Checked** (or **Rework Highlighted**) | the checked parts in the list, else the highlighted one | reruns the pipeline (settings, Max dev), re-flags, writes notes and a report | optional |
| **Edit N Selected** | the selected objects in the viewport | edits the geometry directly | required |
| **Chat Window on N Selected** | the selected objects | a console chat for back-and-forth | its first message |

To do several things at once, start another job or open another Chat Window (up to 3 agents).

**Rework** has Claude rework the checked parts, or the highlighted part when nothing is checked,
following what you typed (if anything) and each part's own note, if it has one. Cost grows with the number of parts: one part is
about $0.20. Like Claude Edit, Rework works on **copies in a hidden Blender** (each part's Before,
Subdiv and Realtime, plus a copy of the job's manifest), so your Blender never freezes and **Process**,
Redo, Approve and the rest stay available while it runs. When Claude finishes, the parts it changed
come back in one step (Ctrl+Z undoes it): their meshes, status, flags, stats, settings and note, and
its report. A part you processed, approved or edited yourself while Claude was working stays yours,
and the panel says so (Claude's version is kept in the job's `claude_edit_work` folder). ✕ stops
Claude and copies nothing back. Only one Claude run (Rework or Claude Edit) goes at a time. The part's flags and status
don't matter: Claude doesn't go after flags you didn't ask about. With no instructions, it aims for
the fewest triangles that keep the shape within Max dev, and it may go up to twice that on large or
hidden parts. Claude leaves a short note on the part and a short **report**. Panel text can't be
selected, so the report header has two buttons: copy the whole report to the clipboard, or open it
in a Text Editor window (a "Claude report" text in the file), where you can select any part of it.
Claude Edit's answer has the same two buttons.

If the pipeline settings can't do what you asked (bevel, fill a hole, flatten, delete or move faces),
Claude first does what the settings can, then edits the part's Realtime (or Subdiv) mesh by hand with
bmesh or modifiers. It never edits Before. It re-measures the part afterwards and says in the note what
it edited by hand. Hand edits on Realtime are lost the next time you use **Redo Realtime** or Process.

**Marking a spot for Claude**: press Tab on any version of a part (Before too) and select the problem
area (vertices, edges or faces). Type what's wrong in the note box next to **Mark** ("faceted, make it
round", "gap, close it"), then click **Mark**. Vertex, edge and face select
mode all work; the info box says what you picked ("8 faces"). If what you picked includes open
mesh borders (the rim of a hole), the mark records them ("hole rim: 25 edges") and tells Claude the
hole itself is the problem, so it doesn't fix some other feature in the same spot. The part is checked, the marked
vertices turn **magenta** in the viewport on whichever version is shown (drawn on top: nothing is
written to the mesh), the list shows "N marked", and its info box lists the marks.
Rework fixes every marked spot first and says per mark what it did. A mark shows Claude where to
look, not where to stop: it may change the surrounding geometry (whole edge loops, the full ring) or
the whole part's settings if the fix needs it. Claude Edit also knows the marks,
so "fix the marked spot" works there. A mark stores the world positions of the vertices you picked (up
to 4,000), and on every version of the part the vertices near those count as marked, so marks keep
their place after rebuilds and scattered picks don't mark what lies between them. Marks made before
that change are a box around the pick: clear and re-mark them if they cover too much. Each mark has
its own row in the part's box, numbered, with a **pencil** (rename: change its note, which is what
Claude reads as the problem there) and an **X** (delete just that mark). **Clear All** in the header
removes every mark of the part, and approving a part clears them too.

When Claude finishes, TT_retopo resets the normals of every part it worked on: custom normals are
cleared and a **Smooth by Angle** modifier at 25° is added (the same as Shade Auto Smooth). The
modifier is applied when the part is sent to Maya. Geometry and deviation don't change. A part left
in Edit Mode is skipped, and the report says so. **Redo Realtime** builds a new mesh without the
modifier. For transferred normals on a part, use Redo Realtime with `normals: "transfer"`
afterwards (transfer matches each corner to the original corner whose face points the same way).

**Edit** (Claude Edit) is for free-form mesh edits without the retopo pipeline ("close the hole in
this pipe and keep it round", "make the bend less faceted"). Select the objects, type the request in
the Claude panel's box, click **Edit N Selected**. The box clears, and Claude's answer appears
under your request, with what it cost. Every request starts fresh (Claude doesn't remember earlier
ones), which keeps it cheap, so say everything it needs in one request.

Claude Edit works on **copies in a hidden Blender**, so you can keep working while it runs: no
freezes, no viewport jumps, and you can change the selection, use Edit Mode, undo or process other
parts. The selection is read once, when you click. When Claude finishes, the meshes it changed are
copied back into your scene in one step (Ctrl+Z undoes it), and Realtime parts are re-measured. If
you changed one of those meshes yourself meanwhile, or are still in its Edit Mode, yours stays and
Claude's version is added next to it as `<name>_CLAUDE`. ✕ stops Claude and copies nothing back.
Claude sees only the selected objects, not the parts around them. Its check images are renders
from the hidden Blender (it aims them at the spot), not screenshots of your screen. Starting the
hidden Blender takes a few seconds.

Claude Edit and the Chat Window **can see the Before**: each selected part's other versions (Before,
Subdiv or Realtime) go along as hidden, read-only references, so "match the normals to the before",
"copy the flange from the subdiv" or "make the bore like the original" work. Your request is still
the target: anything you call a nick or defect is removed even if the CAD has it, and "make it a
round cylinder" builds a clean cylinder fitted to the part instead of patching triangles. Deviation
from Before only matters when you ask for it (the part may show as flagged afterwards). Before is
never edited and never copied back.
A re-measured Realtime part goes back to done/flagged: approve and send it again. Only mesh data
comes back (your object's modifiers and settings stay as they are), and it doesn't reset normals.
Each request leaves a `claude_edit_<time>.json` log in the job folder; its working files go in
`claude_edit_work/`. To keep the server tidy, a finished job's folder is deleted, except the newest
result of each kind (Edit, Rework), which is trimmed to what Re-apply Last Result needs (`out.blend`,
`result.json`). **Clean Up Claude Files (N, X MB)** at the bottom of the Claude panel deletes those
too, plus Claude's logs, after a confirmation; running jobs and results waiting for Apply are kept.

**Three Claude agents.** Up to 3 Claude jobs run at the same time, Rework and Claude Edit sharing
the pool; each job is one click and gets its own hidden Blender. The Claude panel shows **Claude agents:
N/3 available**, a row per working job ("Agent 2: Rework: 12 part(s), 45s") with its own ✕, and
Apply / Not Now for finished ones. A part or object that's already in a job is left out of a new one.
With all 3 busy, the Rework, Edit and Chat buttons wait. Each job costs what it would alone.

**Nothing is copied back without your OK.** When Claude Edit or Rework finishes, a popup shows
Claude's answer and asks **Apply** or not. Apply copies the result in (one undo step); closing the
popup or **Not Now** leaves your scene as it is. While a result waits, the panel shows **Apply
Claude's Result / Not Now** (handy if the popup closed). Starting another Claude run sets a waiting
result aside, and Re-apply Last Result can still bring it in.

**Re-apply Last Result (HH:MM)**, under the Claude Edit answer (and under Claude's report for Ask
Claude), copies Claude's newest kept result into the scene again, over what's there now. Use it when
Ctrl+Z took a result back (the copy-back is a normal undo step, so undoing your own work right after
it arrives can undo it too), or when Claude's version stayed out because you had changed the part
meanwhile. Rework results also bring back the parts' status, stats, settings and note. It's one
undo step itself, and asks you to leave Edit Mode on those objects first.

**Chat Window** (button under Edit): chat with Claude in a console window about the selected
objects. Like Edit, it works on copies in a hidden Blender and holds one agent while the window is
open ("Chat: ..." in the agents list), so your Blender never freezes or jumps. What you typed in the
box becomes its first message, and you can type more direction in the console any time. It
remembers the conversation, so each reply costs more than a fresh Edit; type `/clear` between
unrelated tasks.
- **When it's stuck** (a fix didn't look right twice, or it can't tell what you mean), Claude stops,
  opens a render of the problem spot in your image viewer (`ask_01.png`, ... in the chat's work
  folder), explains the problem and offers options A/B/C. Ask "show me" any time for a render.
- **Bring Over** (in the chat's agent row) copies the meshes Claude has changed so far into your
  scene, one undo step, same rules as Apply: a mesh you changed here meanwhile stays yours and
  Claude's comes as `<name>_CLAUDE`. You can bring over as often as you like; only newer changes
  come each time. Leave Edit Mode first.
- **Closing the console** ends the chat and frees the agent. Anything not brought over yet gets the
  usual Apply / Not Now popup; with nothing new, it just closes. ✕ in the panel stops it without
  copying anything.
- Claude only has the objects selected when the chat started (plus the other version of each part,
  hidden, to copy geometry from); for others, open a new chat.
- **/look** in the chat: Claude opens a render of what it's looking at. **/open**: Claude opens a
  copy of its hidden Blender in a normal Blender window to look around (changes there don't come
  back; `look_01.blend`, ... in the work folder).

**Looking into any running job** without asking Claude (no cost): each working agent row has two
more buttons. The camera opens a render of the spot Claude framed last in your image viewer; the
Blender logo opens a copy of that job's hidden Blender in a normal Blender window. They answer
between Claude's steps, so they can take a moment while Claude is busy, and your Blender stays free.

**Watching Claude work**: every running Edit or Rework job has a console button in its agent
row. It opens a window that shows Claude's steps live: its messages, the code it runs, short tool
results, `[screenshot]` for each render, and at the end the result with cost, steps and time. It's
read-only (typing there does nothing), and closing it doesn't stop the job. Claude's raw step stream
is kept as `claude_stream.jsonl` in the job's work folder (`claude_edit_work/<time>_<n>/`).

Both have only the Blender tools (no shell or file access).

**Cost**: Rework, Claude Edit and the chat window use **Opus** by default (Preferences > Add-ons >
TT_retopo > Claude model: Opus, Sonnet, Haiku or the CLI default). Opus costs several times what
Sonnet does; switch to Sonnet for simple, repetitive settings runs. Each tool call re-sends the whole
conversation, so Claude is told to batch its work, keep returned data small and take at most one
reduced-size screenshot per request. Neither has Claude Code's built-in tools, which also keeps every
call smaller.

Use **Rework** with "remove inner/hidden faces" and it rebuilds Realtime with them deleted after
decimating: faces no view from outside the part can reach, like pipe bores or faces buried between
touching pieces. Near an open pipe end, the bore stays, since you can see into it there. Deviation
and the Deviation view then ignore those faces of the original, so the missing bore isn't counted
as an error. Only Rework removes hidden faces: **Process** and **Redo Realtime** reuse the part's
other settings but always keep hidden faces, so rebuilding a part from the panel brings them back.

When you're done, click **Approve N Unflagged** to approve everything that wasn't flagged.
Then click **Send N Approved to Maya**, which writes all realtime parts into one file.

**Start Fresh**, at the bottom of the panel, deletes every TT_retopo part (Before, Subdiv and
Realtime, from every job) and all TT_retopo collections from the Blender file, then unloads the job.
It asks for confirmation first, and Ctrl+Z undoes it. The job folders on disk are kept, including
their statuses and notes; load a job again to bring its parts back.

### 4. Maya: bring the results back
Click **TT_retopo > Import from Blender (current job)**, or the **Imp** button on the shelf.

Each part is rebuilt under a mirror of its original hierarchy, starting at `move_GRP`:
```
|..._GRP|..._GEO|move_GRP|base_GRP|base_frame_GRP|base_frame_strut_01_GEO              original, untouched
|..._GRP|..._GEO|TTR:move_GRP|TTR:base_GRP|TTR:base_frame_GRP|...|TTR:base_frame_strut_01_GEO   After
```
The After root sits in the same group as the original `move_GRP`, so Before and After are siblings.
The `TTR:` namespace keeps short names from clashing with your originals. Remove or rename it when
you're ready (Namespace Editor).

**After always shares its parent with Before.** Every After root is created next to the original
group it mirrors:

| Original part is in | After root |
|---|---|
| `move_GRP` (any depth) | `TTR:move_GRP`, next to `move_GRP` |
| another group next to `move_GRP`, e.g. `aerzen_gr_01_GEO|gr_stage_blower_GRP|...` | `TTR:gr_stage_blower_GRP`, next to `gr_stage_blower_GRP` |
| right next to `move_GRP` (no group) | the After part itself, next to the original part |
| a branch with no `move_GRP` | `TTR:<its own group>`, next to that group |

An After root that already mirrors a group on the part's path is reused (also one you moved), so
parts never get a second copy of the hierarchy. Before / After Only switch every such pair.

**`TTR:move_GRP` is the After root, and you can move, rotate or scale it freely.** It remembers which
original group it mirrors: Import, Re-import and Keep As Is put it back onto that group while they
add parts, then return it to where you had it, so new parts always land in the right spot. Scenes
made with the older `TTR_AFTER_GRP` wrapper, or with the After root at the top level, are converted
automatically: the root moves into the original's group and keeps its place and offset. A root you put
inside some other group yourself stays there.

**Import from Blender** adds parts that have no realtime mesh in the scene yet (also ones imported into
a scene you didn't save). A part you sent again from Blender (after a redo) replaces its realtime
mesh here **only if you haven't edited that mesh in Maya**: its shape and UVs are compared with what
Blender sent (a fingerprint stored at import; for older imports, the earlier versions in the job's
`after/` folder). Meshes you changed in Maya, UV or texel-density work included, are kept, and the
Script Editor lists them. **Re-import Current Job (replaces your Maya edits)** replaces every part's
realtime mesh with Blender's, so use it only when you want that. Each original has at most one
realtime part. Save the Maya scene after importing.

Duplicating or extracting from a `TTR:` node in Maya copies its TT_retopo tags. Import and Re-import
only ever replace the node they imported themselves (recorded by its Maya UUID in the job), so such
copies are never deleted; they do follow the Before/After toggles like the part they came from.

### 5. Maya: toggle
| Shelf | Menu | Result |
|---|---|---|
| **Bef** | Before Only | shows the original `move_GRP`, hides `TTR:move_GRP` |
| **Aft** | After Only | hides the original `move_GRP`, shows `TTR:move_GRP` |
| **B\|A** | Toggle Before / After | flips between Before Only and After Only |
| | Show both | shows both groups |
| | Toggle Side by Side | moves `TTR:move_GRP` sideways next to the original (by the original's width plus 15%, along X) and shows both; again moves it back by the same amount |

Both only switch those two top groups: no single part, `hide_grp`, light or camera changes, so
anything you hid yourself inside them stays hidden. (If you put `TTR:move_GRP` inside the original
`move_GRP`, the original's other branches are switched instead.) The first time you use them after
older TT_retopo versions, parts those versions hid one by one are shown again once.

#### Parts that need no retopo
Some originals are already light enough to use as they are. To put them into `TTR:move_GRP` too, so
After shows the complete asset:
1. **Select Parts Not in After** (shelf **Rest**) switches to After with the rest of the asset visible
   and selects every original that has nothing in `TTR:move_GRP` yet (parts you hid yourself are
   skipped). The Script Editor lists them by their status in the jobs.
2. Deselect the ones that still need retopo.
3. **Keep Selected As Is** (shelf **Keep**) copies them into the mirrored hierarchy with their own
   materials. The originals aren't touched. In every job that holds the part it becomes **kept**:
   Blender shows it under Approved (green) after Refresh, and won't send a replacement.

**Undo Keep for Selected** (select the copy or the original) deletes the copy and gives the part back
its old status. Approving the part in Blender later and sending it replaces the copy, as long as you
haven't edited the copy in Maya.

#### Fixing links (Retag)
Each part under `TTR:move_GRP` knows which original it replaces; that link decides what Before/After
hides. Duplicating or extracting copies the link, so a copy can point at the wrong original. Select
the After part(s) together with their original(s) and use **Retag Selected**:
- one After part: it replaces every selected original (e.g. parts you merged into one);
- several: each original goes to the After part with the same name (ignoring `TTR:`), else to the
  nearest one.
An original can belong to one After part only, so Retag takes it away from any other. Only our nodes
get tags; jobs where the original was imported or kept now point at the new part.

Before every save, everything is made visible again automatically (originals keep the visibility
they had), so originals are never saved hidden. **Discard Imported** deletes the job's realtime parts and any mirror groups left empty.

---

## What's recorded (no per-part changelog)

`manifest.json` holds, per part, only what the round trip needs:
- the Maya UUID, path and world matrix
- materials
- status and flags
- the before/subdiv/realtime stats, the deviation, and the settings used

On top of that there's one Claude **report** for the whole asset, and a note only on the parts
Claude flagged. Each Claude run also leaves a log, `claude_run_<time>.json`, in the job folder. Its
`summary` block at the top has the parts, model, cost (at API prices), tokens (input, output, cache
read/write, total), turns and seconds; Claude's full answer follows.

Status flow:
```
pending → done / flagged → approved / rejected / redo → exported → imported (or discarded)
```

## Setup

**Blender 5.2**: the add-on (`blender/tt_retopo`) is linked into
`%APPDATA%\Blender Foundation\Blender\5.2\scripts\addons\tt_retopo` and enabled.

**Rework**: needs the Claude Code CLI (`winget install Anthropic.ClaudeCode`), logged in once
(run `claude` in a terminal). The add-on finds `claude.exe` and `blender-mcp.exe` automatically;
if needed, set their paths under Preferences > Add-ons > TT_retopo. The MCP server Blender
uses is at `~/.local/share/uv/bin/blender-mcp.exe`. Don't use the copy in `~/.local/bin`: it was
installed from inside the Claude desktop app, and its Python only exists there, so it fails with
"Connection closed" when started from Blender. Claude and the server are started without
`PYTHONPATH`, `PYTHONHOME` and `VIRTUAL_ENV`: a Blender opened from a pipeline launcher (tructure)
carries those for another Python, and they crash the server on startup. If Claude still gets no
Blender tools, the panel says so ("Claude got no Blender tools") instead of a made-up answer.
Claude may only use the
Blender MCP tools: no shell and no file edits. It never approves, sends or saves anything.

**Your own menu layout**: the TT_retopo menu and shelf come from `maya/tt_retopo_menu.txt`. Open it
with **TT_retopo > Edit This Menu...**, rename, reorder or regroup, save, then **TT_retopo > Reload
Menu**. One line per item, `Label = command` (change the label, keep the command); `---` is a divider;
`> Name` ... `<` makes a submenu; `#` starts a comment. Shelf lines, under `[Shelf]`, are
`Button | hover text = command`. A line Maya can't read is skipped with a warning in the Script Editor,
and the rest of the menu still builds.

**Maya 2023**: Maya keeps neither the menu nor the shelf buttons between sessions (with several shelf
folders, the TT_retopo tab comes back empty). To get both at every start, add this to `userSetup.py`
in your Maya scripts folder; it rebuilds the menu and the shelf. Here that's
`C:\Users\creanovo\tructure\maya\2023\scripts\userSetup.py`; in Maya,
`cmds.internalVar(userScriptDir=True)` shows it:
```python
import maya.cmds as cmds
def _ttr():
    import sys
    p = r"<this folder>\maya"
    if p not in sys.path:
        sys.path.insert(0, p)
    import tt_retopo_maya
    tt_retopo_maya.install_menu()
cmds.evalDeferred(_ttr)
```

## How data travels

- **Format**: OBJ with one object per part, in object space, Maya units, Y-up. Before goes as
  one file to Blender, and Realtime comes back as one file. A round trip with no changes measured
  a maximum error of 0.0008 mm.
- **Identity**: originals are found by Maya node UUID. Imported parts carry `ttrOrigUuid`,
  `ttrOrigVis` and `ttrJob` attributes on themselves, never on your nodes.
- **Materials**: shading groups per face travel by name.
- **UVs**: the single UV set (`map1`) is preserved.
- **Normals**: Realtime normals come back **exactly as in Blender**, custom (transferred) normals
  included, and stay locked so Maya doesn't recompute them. Edges are also flagged hard where
  Blender's normals split across them (more than 1°) and soft elsewhere, which doesn't change the
  normals. No history node is added. (To have Maya recompute them from the edge flags instead, set
  `KEEP_NORMALS = False` in `tt_retopo_maya.py`, or use Mesh Display › Unlock Normals on a part.)
- **What you see is what's sent**: Realtime is written with its modifiers applied, so a fix like
  Shade Smooth by Angle (which adds a Smooth by Angle modifier) reaches Maya. Redo Realtime
  rebuilds the mesh without your modifiers.

## Tested on `aerzen_vr536_metal_01` › `base_GRP` (100 parts, Max dev 1 cm)

- **Speed**: Maya export took 0.4 s, Blender import 0.5 s, and processing about a minute for all
  100 parts.
- **Result**: 60,674 → 5,236 triangles (−91%). Max deviation ≤ 1 cm on every part, and nothing
  flagged.
- **Back in Maya**: all 100 parts came back with exact triangle counts and exact world matrices,
  in the mirrored hierarchy.

## Known limits (v0.3)

- Subdiv is quad-dominant (about 40–60% quads on CAD parts), not a hand-made subdiv cage with
  support loops. It's meant as the clean base for Realtime.
- Each instance is exported as its own part. Instanced shapes aren't de-duplicated yet.
- There's no GLB export to three.js. The deliverable is the `TTR:move_GRP` branch in Maya.
- The largest single meshes (around 340k triangles) take roughly 10–20 s each to process.
