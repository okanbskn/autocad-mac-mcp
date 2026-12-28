# AutoCAD for Mac MCP Server — connect Claude / AI to AutoCAD

An [MCP](https://modelcontextprotocol.io) server that lets Claude (or any MCP client) draw, query and edit drawings in **AutoCAD for Mac** — using nothing but AutoLISP.

*Türkçe: [README.tr.md](README.tr.md)*

> Not affiliated with or endorsed by Autodesk. AutoCAD is a trademark of Autodesk, Inc.

## Why

AutoCAD for Mac has no ActiveX/COM, no .NET API, no sockets and no AppleScript dictionary, so the Windows MCP servers don't work there. AutoLISP is the one scripting interface it has. This project bridges MCP to AutoLISP through files:

```
MCP client ──stdio──▶ autocad_mcp_server.py ──files──▶ ~/acad-mcp/ ◀──files── acad-mcp.lsp (inside AutoCAD)
```

- **`acad-mcp.lsp`** runs inside AutoCAD. Its `MCPRUN` command evaluates the pending request files in `~/acad-mcp/`, writes each result back as JSON and returns immediately (no blocking loop, AutoCAD stays responsive).
- **`autocad_mcp_server.py`** speaks MCP over stdio. For each request it writes a `req-<id>.lsp` file, brings AutoCAD to the front and types `MCPRUN` via System Events, then waits for `res-<id>.json`. If the keystroke gets lost it re-triggers automatically. Pure Python 3.8+, no dependencies.

## Requirements

- macOS, AutoCAD for Mac (developed and tested on AutoCAD 2027, Apple Silicon)
- Python 3.8+ (`python3` that ships with Xcode Command Line Tools is fine)
- macOS **Accessibility** permission for the app that runs the server (to type `MCPRUN`)
- macOS **Screen Recording** permission, only for the `capture_view` tool

## Install

1. **Put the files somewhere permanent**, e.g. `~/autocad-mac-mcp/`.
2. **Load the LISP in AutoCAD:** run `APPLOAD`, pick `acad-mcp.lsp`, click **Load**. Add it to the **Startup Suite** in the same dialog so it loads into every drawing. If AutoCAD warns about security, add the folder to `TRUSTEDPATHS`.
3. **Grant Accessibility:** System Settings → Privacy & Security → Accessibility → enable the app that runs the MCP server (Claude, Terminal, …). macOS asks on first use.
4. **Register the server with your client.**

   Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`):

   ```json
   {
     "mcpServers": {
       "autocad": {
         "command": "python3",
         "args": ["/Users/YOU/autocad-mac-mcp/autocad_mcp_server.py"]
       }
     }
   }
   ```

   Claude Code:

   ```bash
   claude mcp add autocad -- python3 ~/autocad-mac-mcp/autocad_mcp_server.py
   ```

Then ask the client to `ping` AutoCAD.

## Tools

| Tool | What it does |
|---|---|
| `ping`, `get_drawing_info` | Check the connection; drawing name, units, extents, counts |
| `list_layers`, `create_layer`, `set_current_layer` | Layer management |
| `draw_line`, `draw_polyline`, `draw_rectangle`, `draw_circle`, `draw_arc` | Geometry |
| `add_text`, `add_mtext`, `add_dimension` | Text and dimensions |
| `list_entities`, `get_entity` | List entities filtered by type, layer and window (with text contents and block names); raw DXF data of one entity |
| `move_entities`, `copy_entities`, `rotate_entities`, `scale_entities` | Transformations |
| `change_properties`, `delete_entities` | Change layer/color, delete (`dry_run: true` previews what would be deleted) |
| `list_blocks`, `insert_block`, `get_block_attributes`, `set_block_attributes` | Blocks and attributes |
| `add_hatch` | Hatch by boundary objects or by an inner point (ANSI31, AR-CONC, SOLID, …) |
| `offset_entity`, `mirror_entities`, `array_rectangular`, `array_polar` | Offset, mirror, arrays |
| `measure_area` | Area and perimeter of closed objects (also in m² / m when units are known) |
| `set_text` | Change the text of TEXT, MTEXT or a block attribute |
| `zoom_extents`, `zoom_window`, `capture_view` | View control and a screenshot of the AutoCAD window (lets the model see the result) |
| `batch` | Run many tools in one trigger. `atomic: true` stops at the first error and rolls everything back; `dry_run: true` only validates and returns the generated LISP |
| `undo` | Undo the last N changes made by this server (each tool call or batch is one step) |
| `snapshot_drawing`, `load_dxf` | Load the open drawing (one AutoCAD call, nothing is saved) or an ASCII DXF file (no AutoCAD needed) into an in-memory model |
| `snapshot_query`, `snapshot_summary` | Query / summarize that model without touching AutoCAD: filter by type, layer, block, text, window; lengths, closed areas, block attributes; group totals in m / m² |
| `save_drawing` | Save |
| `run_command` | Run any AutoCAD command with arguments |
| `execute_lisp` | Evaluate arbitrary AutoLISP |

Angles are in degrees. Points are `[x, y]` or `[x, y, z]` in WCS (the bridge converts to the current UCS where AutoCAD commands need it; `run_command` points are taken as UCS). Drawing tools return the new entity's **handle**; editing tools take handles.

## Safety and undo

- **Every call that changes the drawing is undoable.** Before running it the bridge puts an `UNDO Mark`; the `undo` tool goes back to it with `UNDO Back`. Only changes made by this server in the current drawing session can be undone. If you edited the drawing by hand after that mark, or another MCP session changed it, `undo` stops and says so; `discard_manual: true` undoes your manual edits as well.
- **Failed calls leave nothing behind.** If a changing call errors half-way, its partial changes are rolled back automatically. `batch` with `atomic: true` does the same for the whole batch.
- **Existing files are not overwritten.** `save_drawing` fails if the target file exists; pass `overwrite: true` to replace it.
- **Sessions take turns.** When several MCP sessions are open, their AutoCAD requests wait for each other.
- **Misspelled parameters are errors**, not silently ignored.
- **No redo.** On AutoCAD for Mac `REDO` does not work after `UNDO Back`; repeat the call instead.
- **Read-only mode.** With `ACAD_MCP_READ_ONLY=1` only tools that don't modify the drawing are offered.
- **Tool annotations.** Every tool declares `readOnlyHint` / `destructiveHint` / `idempotentHint`, so clients can ask for confirmation before destructive calls.

## Offline model (fast reading)

Asking AutoCAD for entities one request at a time is slow. `snapshot_drawing` dumps the whole open drawing (entities, layers and block definitions) in a single `MCPRUN` to `~/acad-mcp/snapshot.ndjson` without saving or renaming the drawing. `load_dxf` reads a DXF file you give it instead. Both produce the same model, which `snapshot_query` and `snapshot_summary` search instantly.

- Computed per entity: bounding box, length (lines, polylines incl. arcs/bulges, circles, arcs, ellipses; splines approximated) and area of closed shapes, cleaned MTEXT, block attributes.
- Text search is case-insensitive and Turkish-aware (I/ı/İ/i).
- DXF: ASCII only (R12–2018), old code pages such as `ANSI_1254` and `\U+XXXX` escapes are decoded. DWG is not read directly.
- The model is a snapshot: take a new one after the drawing changes. Responses include its age.
- `drawing_model.py` must stay next to `autocad_mcp_server.py`.

## Resources and prompts

- Resources: `acad://drawing/info`, `acad://drawing/layers`, `acad://drawing/blocks` (JSON).
- Prompts: `metraj` (quantity takeoff), `cizim_kontrolu` (drawing QA check), `oda_alanlari` (room areas).
- Long waits send `notifications/progress` when the client provides a `progressToken`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ACAD_MCP_DIR` | `~/acad-mcp` | Bridge folder. If you change it, AutoCAD must see the same value. |
| `ACAD_MCP_TIMEOUT` | `30` | Seconds to wait for a result |
| `ACAD_MCP_DISABLE_RAW` | — | `1` disables `execute_lisp` and `run_command` |
| `ACAD_MCP_READ_ONLY` | — | `1` offers only tools that don't modify the drawing |
| `ACAD_MCP_RESTORE_FOCUS` | — | `1` switches back to the previous app after each call |
| `ACAD_MCP_APP_ID` | `com.autodesk.AutoCAD2027` | Bundle id for another AutoCAD version |

## Limitations

- **Every call brings AutoCAD to the front** and types ESC ESC `MCPRUN` ⏎ on its command line. A command you are in the middle of gets cancelled; don't type in AutoCAD while the model is working.
- **The LISP must be loaded in each drawing** (use the Startup Suite). `Unknown command "MCPRUN"` means it isn't.
- **An open dialog blocks requests**; they time out and are cancelled.
- Hatching by inner point temporarily pans the view to that point (AutoCAD can only pick visible areas) and then restores it.
- **Security:** `execute_lisp` and `run_command` can do anything AutoCAD can, including deleting files. Set `ACAD_MCP_DISABLE_RAW=1` if you don't want that.
- Saving an unsaved drawing needs a full path for `save_drawing`.

## Tests

`python3 -m unittest discover -s tests` runs without AutoCAD (a small fake stands in for it).

## License

[MIT](LICENSE)
