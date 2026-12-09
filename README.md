# freecad-mcp-headless

An MCP (Model Context Protocol) server for **headless FreeCAD** — no GUI, no X server, no RPC add-on.

It drives the official `freecadcmd` binary through a persistent worker process, so a document is opened
once and stays open across tool calls. Everything FreeCAD can script, this server can expose:
`.FCStd` documents, STEP/IGES import and export, measurements, parameter changes, feature trees,
mesh export and PNG renders.

```
MCP client  <--stdio-->  freecad-mcp-headless  <--TCP-->  freecadcmd worker (persistent)
                                      \-->  FreeCAD GUI worker (optional TechDraw)
```

## Why

FreeCAD ships a full Python API but no MCP server. The community MCP projects require a running
FreeCAD **GUI** with an RPC socket, which rules out servers and containers. The default mode has no
GUI dependency: it starts `freecadcmd`, keeps one worker alive, and speaks a small JSON protocol
over loopback TCP. The opt-in `--gui` mode starts a separate GUI worker for TechDraw rendering.

## Status

Working and tested against FreeCAD 1.1.4 on Linux, plus a CI job that runs the integration suite on
every push. See `PLAN.md` for the build plan and `docs/TOOLS.md` for the tool reference.

![Example render](docs/example-render.png)

*`screenshot` output for a 10 × 20 × 30 mm block: orthographic, flat-shaded, annotated — produced
without a display, GPU or OpenGL.*

## How it works

1. The server binds a TCP port on `127.0.0.1`, generates a one-time token and starts `freecadcmd`.
2. The worker connects back, proves the token and then serves JSON lines: one request, one reply.
3. Documents stay open in that worker, so `open_document` → `measure` → `export_document` costs one
   FreeCAD startup, not three.
4. A call that exceeds `--timeout` kills the worker; the next call starts a new one. A crash is
   detected the same way, and the log tail is attached to the error.

Because FreeCAD's console build has no OpenGL, `screenshot` renders the tessellated geometry in
software (matplotlib for PNG, a built-in writer for SVG). That is also why the tool never needs an
X server.

## Quick start

```bash
pip install -e .
freecad-mcp-headless --allow-path ~/cad --allow-path /tmp
```

For a Flatpak installation, use the explicit app adapter:

```bash
freecad-mcp-headless --flatpak-app org.freecad.FreeCAD --allow-path ~/cad
```

Combine it with `--gui` to expose the GUI TechDraw tools:

```bash
freecad-mcp-headless --flatpak-app org.freecad.FreeCAD --gui --allow-path ~/cad
```

Arbitrary Python execution is disabled by default. Enable it only for a trusted
local client with `--allow-execute`; it is not a sandbox.

MCP client configuration (mcporter / Claude Desktop / any stdio MCP client):

```json
{
  "mcpServers": {
    "freecad": {
      "command": "freecad-mcp-headless",
      "args": ["--allow-path", "/root/cad-work"]
    }
  }
}
```

## Tools

| Tool | What it does |
| --- | --- |
| `freecad_info` | Version, Python version, worker PID, loaded documents |
| `create_document` | Create an empty document |
| `create_sketch` | Create planar lines, circles, arcs, and common constraints |
| `extrude_sketch` | Create a solid from one closed planar sketch wire |
| `edge_feature` | Apply fillets or chamfers to solid edges |
| `revolve_sketch` / `loft_sketches` / `linear_pattern` | Generate additional parametric-style features |
| `open_document` | Open `.FCStd`, `.step`, `.stp`, `.iges`, `.igs`, `.brep`, `.stl`, `.obj` |
| `list_documents` / `close_document` | Session bookkeeping |
| `inspect_document` | Objects, types, visibility, key properties, feature timeline |
| `measure` | Volume, surface area, bounding box, centre of mass, face/edge/vertex counts |
| `bounding_box` | Compact size report in mm |
| `export_document` | STEP, IGES, BREP, STL, OBJ, 3MF, DXF, SVG, AMF |
| `save_document` | Save as `.FCStd`, optionally with a copy |
| `parameters` / `set_parameter` | Read and drive FreeCAD expressions, then rebuild |
| `recompute` | Re-evaluate the document timeline |
| `undo` / `redo` | Navigate the native FreeCAD document undo stack |
| `create_primitive` | Create a box, cylinder, sphere, cone, or torus with millimetre dimensions |
| `validate_document` | Check document shapes for empty, non-finite, or invalid geometry |
| `backup_document` / `restore_document` | Create and restore guarded FCStd backups |
| `snapshot_document` / `transaction` | Create document snapshots and native rollback transactions |
| `boolean_operation` | Create fuse, cut, or common results from two solid objects |
| `transform_object` | Set object translation and axis-angle rotation |
| `check_interference` | Report collision, overlap volume, and minimum distance between solids |
| `create_assembly` / `add_component` / `list_components` | Build and inspect linked component assemblies |
| `assign_material` / `physical_properties` | Attach materials and calculate mass properties |
| `bill_of_materials` | Generate a grouped BOM |
| `package_project` | Create a guarded ZIP project/manufacturing package |
| `create_drawing_page` | Create native headless-compatible TechDraw pages and views |
| `gui_open_document` / `gui_status` | Open and inspect a document in the optional FreeCAD GUI worker |
| `gui_activate_page` / `gui_update_view` | Show and adjust a TechDraw page/view through `FreeCADGui` |
| `gui_export_page` / `gui_close_document` | Export SVG/PDF/DXF and close the GUI document |
| `gui_capture_page` | Capture a PNG preview of the actual rendered TechDraw page |
| `gui_capture_viewport` / `gui_camera` | Real OpenGL viewport PNGs and camera/view controls |
| `gui_set_display` / `gui_selection` | Visibility, display mode, colors, transparency, selection and highlighting |
| `gui_clipping` / `gui_workbench` / `gui_diagnostics` | Clipping planes, workbench switching, and GUI health diagnostics |
| `gui_update_page` / `gui_set_template` | TechDraw metadata, title-block fields, scales, and SVG templates |
| `gui_add_annotation` / `gui_add_dimension` / `gui_add_balloon` | Add typed TechDraw annotations and callouts |
| `gui_add_projection_group` / `gui_add_section_view` / `gui_add_detail_view` | Add projection, section, and detail views |
| `gui_add_cosmetic` | Add TechDraw cosmetic lines, circles, arcs, vertices, and centerlines |
| `gui_print_page` | Render a TechDraw page through the GUI print pipeline to PDF |
| `manufacturing_report` | Report dimensions, solids, materials, and manufacturing readiness |
| `prepare_simulation` | Prepare solver-neutral analysis metadata and loads |
| `fem_capabilities` | Report available headless FEM and solver components |
| `run_simulation` | Run a bounded static Gmsh/CalculiX analysis and write JSON results |
| `execute_python` | Run trusted host Python inside the worker (opt-in, not sandboxed) |
| `screenshot` | Flat-shaded PNG or dependency-free SVG without a GPU or display |
| `worker_status` / `restart_worker` | Health and recovery |

Full parameter documentation: `docs/TOOLS.md`.

## Safety

- **Path allow-list**: every path argument must resolve inside a directory passed with `--allow-path`.
  Symlinks are resolved first, so `../` and link escapes are rejected.
- **Extension allow-list** per operation.
- **Input file size guard** (`--max-file-size`, default 256 MiB); also checks existing write targets,
  but is not a generated-output quota.
- **Per-call timeout** (`--timeout`, default 120 s); a hung call restarts the worker.
- **`--read-only`** exposes inspection/measurement and open/close session bookkeeping only; removes
  save, export, screenshot (both write files), parameter changes, recompute, restart and arbitrary Python.
- **Python execution is disabled by default**; `--allow-execute` enables the trusted,
  unsandboxed `execute_python` tool. `--no-execute` remains a disabling alias.
- **Generated output limits** are reported by `worker_status` and enforced after file-producing tools.
- The worker never listens on a public interface: the TCP socket binds `127.0.0.1` on an ephemeral
  port and requires a random token in the handshake.
- **GUI TechDraw is opt-in**: pass `--gui`; it launches a separate FreeCAD GUI process and
  requires a usable desktop display (or an administrator-provided Xvfb/virtual display).
- GUI tools use FreeCAD's `FreeCADGui`/`TechDrawGui` APIs, not mouse or keyboard automation.

Read `SECURITY.md` before exposing the server to an untrusted client.

## Notes for MCP clients

A stdio MCP client keeps one server process alive for the whole session — that is the mode this
server is designed for, and documents stay open between calls.

One-shot CLI wrappers (`mcporter call` and friends) start a fresh process per call unless they run a
daemon, so the document list is empty on every invocation there. Call `open_document` and the
follow-up tool in the same session, or run the whole job through `execute_python` in a single call.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `worker_unavailable: FreeCAD did not connect back in time` | wrong binary, missing libs | run `freecadcmd --version`; check the log tail in the error |
| `rejected: file extension ...` | guard refused the format | see the allowed lists in `SECURITY.md` |
| `renderer_unavailable` | no matplotlib in FreeCAD's Python | write `.svg` instead, or install matplotlib for that interpreter |
| `unknown_document` | FreeCAD rewrites file stems (`fc-smoke` → `fc_smoke`) | pass the name from the `open_document` reply, or the label |
| STEP opens as an empty document | a mesh-only STL was opened as a solid | use `screenshot`/`measure` on meshes, not `export` to STEP |

## Requirements

- Python 3.10+
- FreeCAD 0.20+ with `freecadcmd` on `PATH`, or set `FREECADCMD=/path/to/freecadcmd`
- PNG screenshots need `matplotlib` importable by **FreeCAD's embedded Python**.
  `pip install -e ".[render]"` only installs it into the server environment, which the worker
  does **not** use. For a distro FreeCAD using system Python, install the matching distro package
  (for example `sudo apt install python3-matplotlib` on Debian/Ubuntu). Bundled/AppImage builds
  need a compatible package installed for their own embedded Python; system or server-venv
  packages may not be ABI-compatible. Check `freecad_info` for the worker Python version and
  validate by calling `screenshot` with a `.png` target. If unavailable, it returns
  `renderer_unavailable`: use a `.svg` target, whose built-in renderer needs no optional packages.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,render]"
pytest -m "not integration"     # unit tests, no FreeCAD needed
pytest -m integration           # needs freecadcmd
```

## License

MIT
