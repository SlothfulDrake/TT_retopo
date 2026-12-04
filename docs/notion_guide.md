# Maya ↔ Blender AI-assisted Retopo (TT_retopo)

TT_retopo takes a whole CAD asset (hundreds of parts) from Maya to Blender, builds a clean realtime version of every part automatically, lets you review only the parts that need attention, and brings the realtime meshes back into Maya next to the originals. Claude helps inside Blender (rework, mesh edits, chat) and can drive Maya and Blender directly through the MCP bridge.

Every part has three versions:
- **Before**: the CAD mesh from Maya (never edited)
- **Subdiv**: clean quads, same shape and UVs, the base for the realtime mesh
- **Realtime (RT)**: reduced to the fewest triangles that stay within **Max dev** of the Before; this is what goes back to Maya

Your original Maya hierarchy is never edited. The realtime parts go into `TTR:` groups next to the originals.

## 1. One-time setup (per machine)

**Maya 2023**
- `userSetup.py` (in your Maya scripts folder; `cmds.internalVar(userScriptDir=True)` shows where) loads two things at every start: the **TT_retopo** menu and shelf, and the **MayaMCP** menu (the bridge, see section 2).
- After a restart you should see the menus **TT_retopo** and **MayaMCP** in Maya's main menu bar.

**Blender 5.2**
- Add-on **TT_retopo** enabled (Edit › Preferences › Add-ons).
- Add-on **MCP** (Blender MCP) enabled; it's the bridge Claude uses.
- The TT_retopo panel is in the 3D Viewport sidebar: press **N**, tab **TT_retopo**.

**Claude Code CLI** (used by Blender's Rework, Edit and Chat Window)
- Install: `winget install Anthropic.ClaudeCode`, then run `claude` once in a terminal and log in.
- Update: `winget upgrade Anthropic.ClaudeCode` (close all Blender chat windows first, otherwise Windows can't replace the file).

## 2. The bridge: let Claude work in Maya and Blender

The bridge (MCP) lets Claude in the Claude desktop app run commands in your open Maya and Blender: inspect scenes, fix hierarchies, select parts, run TT_retopo steps.

**Maya: three slots, so three Maya windows can be connected at once**
- Menu **MayaMCP › Connect (first free slot)**, or the **MCP** shelf button. The window takes slot **A**, **B** or **C** (ports 50008 / 50009 / 50010); the shelf button shows which ("MCP A").
- **MayaMCP › Connect when Maya starts** does it automatically.
- **Disconnect** frees the slot for another Maya window.
- Tell Claude which slot you mean: "in Maya slot B, select the screw…".

**Blender: one Blender at a time**
- Edit › Preferences › Add-ons › **MCP** › **Start** (port 9876).
- To switch Claude to another Blender window: **Stop** in the first one, **Start** in the other.
- Blender's own Claude jobs (Rework, Edit, Chat Window) don't need this bridge: they run in their own hidden Blender.

**Good to know**
- Claude can do anything a script can, so say exactly what you want and in which window.
- Claude doesn't save your scenes unless you ask.
- Don't let Claude switch Blender into Edit Mode through the bridge (it can freeze Blender); do it yourself.

## 3. The round trip

**Maya: send the asset**
1. Save the scene (the job is stored next to it).
2. Select the asset (groups include everything inside) › **TT_retopo › Export Selected to Blender** (shelf **Exp**). This makes a new *job*.
3. **TT_retopo › Create Blender File**: makes `<asset>_v###.blend` in the same scenes folder with the job loaded, and offers to open it.

Parts added later: select them › **Add Selected to Current Job** (shelf **Add**), then click the **refresh** icon in Blender's TT_retopo panel. Don't export a new job for that.

**Blender: process and review**
1. Set **Max dev** (largest allowed distance from the CAD, in Maya units; 0.2 = 2 mm in a cm scene).
2. **Process N Pending**. Parts are built one by one in the background.
3. Review by exception: only **flagged** parts need a look (over tolerance, low gain, failed, Subdiv rebuilt).
   - **Before | Subdiv | Realtime** buttons (or **Alt+T**) switch the version you see.
   - **UV Checker** puts a numbered grid on every part to check UVs (your materials come back when it's off).
   - **Hide Approved** hides what's done.
   - The part box shows tris / verts / GPU verts per version, **Tris vs Before** (e.g. 3.5% (1:28)) and the deviation.
4. Per part (or for all checked parts): **Approve**, **Reject**, **Redo Subdiv**, **Redo Realtime**, or the **bin** icon to remove the part from the job. **Approve N Unflagged** approves everything clean at once.
5. **Send N Approved to Maya**.

Viewport colors: grey = to do, yellow = approved, green = sent to Maya.

**Maya: bring it back**
1. **TT_retopo › Import from Blender** (shelf **Imp**). Each realtime part lands in the mirrored hierarchy, e.g. `TTR:move_GRP` next to `move_GRP` (always under the same parent as the original group).
2. Parts you edited in Maya are kept; **Re-import Current Job** (asks first) or **Reimport Selected with Blender's Version** replace them anyway.

## 4. Claude inside Blender

The **Claude** panel (under TT_retopo) has one text box, *What should Claude do?*, and three buttons:

| Button | Works on | What Claude does |
|---|---|---|
| **Rework N Checked** | checked parts (or the highlighted one) | reruns the pipeline with better settings, re-flags, writes a note. Text optional |
| **Edit N Selected** | selected objects | edits the geometry directly ("close this hole and keep it round"). Text required |
| **Chat Window on N Selected** | selected objects | a console chat for back-and-forth; your text is the first message |

- Claude works on **copies in a hidden Blender**, so you keep working. Up to **3 agents** at once: open another chat or job for parallel work.
- Claude also gets each part's other versions (Before, Subdiv, Realtime) as hidden references: "match the normals to the before" or "copy the flange from the subdiv" work.
- **Point at a spot**: Tab into the part, select the area, type a note next to **Mark**, click **Mark**. Claude fixes marked spots first.
- **Nothing comes back without your OK**: a popup asks **Apply** or **Not Now**. In a chat, **Bring Over** (in its agent row) copies Claude's changes any time. **Re-apply Last Result** brings back the last result after an undo.
- **See what Claude sees**: in each running agent row, the **camera** button opens a render of Claude's view; the **Blender** button opens a copy of Claude's hidden Blender in a normal window (look only, changes there don't come back). In a chat you can also type **/look** or **/open**.
- **Clean Up Claude Files** (bottom of the panel) deletes old Claude work folders from the server.

## 5. Maya: viewing and fixing

| Menu / shelf | What it does |
|---|---|
| **Before Only** (Bef) | shows the original `move_GRP`, hides `TTR:move_GRP` |
| **After Only** (Aft) | the other way round |
| **Toggle Before / After** (B\|A) | flips between the two |
| **Show both** | both visible |
| **Toggle Side by Side** | moves `TTR:move_GRP` next to the original, and back |
| **Select Parts Not in After** (Rest) | selects originals with no realtime part yet |
| **Keep Selected As Is** (Keep) | parts that need no retopo: copies them into the After as they are |
| **Undo Keep for Selected** | removes those copies again |
| **Retag Selected** | fixes the link between After parts and their originals |
| **Remove Selected from Current Job...** | takes parts out of the job (Blender deletes them at its next Refresh) |

Only the top groups are switched, never single parts, `hide_grp`, lights or cameras.

**Your own menu**: **TT_retopo › Edit This Menu...** opens a text file: rename, reorder or group items (one per line, `Label = command`, `---` divider, `> Name` … `<` submenu), save, then **TT_retopo › Reload Menu**.

## 6. Files and names

- Jobs live in the scene folder: `…/scenes/TT_retopo/<date>_<scene>/` (manifest, OBJs, Claude files).
- **Maya scene, Blender file and job must be the same asset**: the name without the `_v###` version and anything after it. `aerzen_gr_01_v024.ma`, `aerzen_gr_01_v002.test.blend` and job `…_aerzen_gr_01_v019` all match. Versions don't have to match.
- Keep the .blend in the same scenes folder as the Maya scene (Create Blender File does that).

## 7. Troubleshooting

| Problem | Fix |
|---|---|
| Maya changes don't show up in Blender | click the **refresh** icon in the TT_retopo panel; check the .blend's name matches the asset (section 6) |
| Blender panel says "Load a job first" | file saved under another asset name, or not in the scenes folder; use **Create Blender File** from Maya |
| Chat window types `<invoke …>` text instead of working | the chat has no Blender tools: close it and start a new Chat Window (fixed in TT_retopo since 17.11.) |
| Chat window shows "waiting for API response" for minutes | press **Esc** in the chat and send again |
| Bring Over fails | tell Claude in the desktop app; the chat's work is kept in the job's `claude_edit_work` folder |
| Claude in the desktop app can't reach Blender | Preferences › Add-ons › MCP › Stop, then Start (only one Blender at a time) |
| Claude can't reach Maya | **MayaMCP › Reconnect**; check the slot letter on the MCP shelf button |
| Numbers in the part box look old | they're read live from the meshes; leave Edit Mode to update them |
