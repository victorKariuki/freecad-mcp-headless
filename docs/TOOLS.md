# Tool reference

With `--read-only`, only inspection/session tools are exposed: `freecad_info`, `open_document`,
`close_document`, `list_documents`, `inspect_document`, `measure`, `bounding_box`, `parameters`,
`validate_document`, `list_components`, `physical_properties`, `bill_of_materials`,
`manufacturing_report`, `prepare_simulation`, `fem_capabilities`, and `worker_status`.
Opening/closing changes only the worker session; all model edits, undo/redo, GUI controls, and
file-producing tools are disabled.

Every tool returns JSON. Lengths are millimetres, areas mm², volumes mm³.
Document arguments accept the internal name (`fc_smoke`), the label, or the file stem.

## freecad_info

```json
{
  "worker": {"protocol": 1, "pid": 744261, "python": "3.11.14", "executable": "..."},
  "freecad": {"version": "1.1.4", "build": "20260928", "revision": "..."},
  "documents": [{"name": "Block", "label": "Block", "file": "/cad/block.FCStd", "objects": 2, "modified": false}]
}
```

Starts the worker on first use. A failed start returns `worker_unavailable` with the tail of the
worker log — usually a wrong `freecadcmd` path or a missing system library.

## open_document

| Parameter | Type | Meaning |
| --- | --- | --- |
| `path` | string | File inside an allowed directory |
| `name` | string, optional | Internal document name |

Reads `.FCStd`, STEP, IGES, BREP, STL, OBJ, 3MF, DXF, SVG, AMF. Returns the document summary plus the
FreeCAD type ids found (`Part::Box`, `PartDesign::Pad`, …).

## create_document

Creates an empty document. The optional `name` is used as its label.

## create_sketch

Creates a planar `Sketcher::SketchObject`. Geometry items support `line`, `circle`,
and `arc`. Common constraints include `horizontal`, `vertical`, `coincident`,
`parallel`, `perpendicular`, `tangent`, `equal`, `distance`, `distance_x`,
`distance_y`, `radius`, and `diameter`.

Example line geometry:

```json
{"type":"line", "start":[0,0], "end":[40,0]}
```

## create_primitive

Creates a typed `Part::Feature` from one of these primitive kinds:

| Kind | Required parameters |
| --- | --- |
| `box` | `length`, `width`, `height` |
| `cylinder` | `radius`, `height` |
| `sphere` | `radius` |
| `cone` | `radius1`, `radius2`, `height` |
| `torus` | `radius1`, `radius2` |

All dimensions are positive millimetres.

## validate_document

Recomputes the document and checks each non-container shape for finite geometry and
FreeCAD shape errors. It returns `valid`, `checked_objects`, and an `issues` list.

## backup_document / restore_document

Back up or restore `.FCStd` files within the allowed workspace. If no destination is
provided, the backup uses `<file>.bak`. Restoring a file does not automatically replace
an already-open in-memory document; close and reopen it after restoration.

## snapshot_document / transaction

`snapshot_document` saves a copy without changing the active document path.
`transaction` supports `begin`, `commit`, and `rollback` using FreeCAD's native
document transaction system.

## boolean_operation

Creates a new `Part::Feature` from two solid objects. `operation` is `fuse`, `cut`,
or `common`; `first` and `second` are object names. Inputs are preserved.

## extrude_sketch

Creates a solid from exactly one closed sketch wire. Supply a positive `height`
for a Z extrusion or a three-item `direction` vector in millimetres.

## edge_feature

Applies a `fillet` or `chamfer` of the requested size in millimetres. Omit `edges`
to process all edges, or pass one-based edge indices to select specific edges.

## revolve_sketch / loft_sketches / linear_pattern

These tools provide headless feature generation for revolutions, solid lofts through
closed sketches, and linear compound patterns. Pattern direction is in millimetres.

## transform_object

Sets an object's placement. `translation` uses `x`, `y`, and `z` in millimetres.
`rotation` uses `axis_x`, `axis_y`, `axis_z`, and `angle` in degrees.

## check_interference

Checks two solid objects and reports `intersects`, overlap volume in mm³, and
minimum distance in millimetres.

## create_assembly / add_component / list_components

Creates an `App::Part` assembly, adds linked component instances, and lists the
assembly component tree with placements. Components remain reusable source objects.

## assign_material / physical_properties

Materials are stored as object metadata with density in kg/m³. Physical properties
return volume, density, mass in grams, and centre of mass.

## bill_of_materials

Groups measurable solids by label and FreeCAD type, returning quantities and total
volume per grouped part.

## package_project

Creates a ZIP containing allowed input files. Paths are checked by the same workspace
and size guards as CAD files.

## create_drawing_page

Creates a native `TechDraw::DrawPage` with `DrawViewPart` views. Templates are selected
from a bundled safe template list. The page can be rendered/exported later by a GUI
TechDraw session; `freecadcmd` can create and save the page but does not provide the
GUI page renderer.

## manufacturing_report / prepare_simulation

`manufacturing_report` returns per-part bounding dimensions, volume, solids, material,
and a basic watertight-solid readiness flag. `prepare_simulation` validates and returns
solver-neutral analysis metadata and loads; it does not run FEM.
`fem_capabilities` reports whether the FreeCAD FEM modules, Gmsh, and CalculiX are available.
`run_simulation` runs a bounded static tetrahedral analysis on one solid, deriving fixed and
loaded node sets from the selected axis and returning mesh/solver artifacts plus JSON results.

## GUI TechDraw tools

The GUI tools are available only when the server is started with `--gui`. They use a separate
FreeCAD GUI process and require a desktop display or a configured virtual X display:

- `gui_open_document` opens a guarded `.FCStd` file in the GUI worker.
- `gui_activate_page` shows a `TechDraw::DrawPage`.
- `gui_update_view` changes a view's scale, position, or projection direction.
- `gui_export_page` exports SVG, PDF, or DXF through `TechDrawGui`.
- `gui_capture_page` rasterises the TechDraw page scene to a guarded PNG preview.
- `gui_status` and `gui_close_document` inspect and close the GUI session.
- `gui_capture_viewport` captures a real OpenGL viewport; `gui_camera` controls standard views,
  camera type, fit, zoom, rotation, pan, and axis-angle orientation.
- `gui_set_display` controls visibility, display mode, colors, transparency, line width, and
  selection style. `gui_selection` controls highlighted selections.
- `gui_clipping`, `gui_workbench`, and `gui_diagnostics` control clipping planes, switch workbenches,
  and report active page/document, camera, selection, clipping, and Qt health.
- `gui_update_page` and `gui_set_template` edit page metadata and SVG title-block fields.
- `gui_add_annotation`, `gui_add_dimension`, and `gui_add_balloon` add typed drawing callouts.
- `gui_add_projection_group`, `gui_add_section_view`, and `gui_add_detail_view` add derived views.
- `gui_add_cosmetic` adds lines, circles, arcs, vertices, and centerlines to a TechDraw view.
- `gui_print_page` renders a page through the GUI print pipeline to PDF.

The GUI worker is isolated from the headless worker. It does not expose arbitrary desktop input
or shell execution; all output paths still pass through the workspace guard and output limit.

## list_documents / close_document

Bookkeeping only. `close_document` without an argument closes the active document.

## inspect_document

Returns objects with type, visibility, shape metrics and parametric expressions:

```json
{
  "objects": [{
    "name": "Box", "type": "Part::Box", "visible": true,
    "shape": {"volume_mm3": 6000.0, "area_mm2": 2200.0,
              "bbox_mm": [10.0, 20.0, 30.0], "solids": 1, "faces": 6, "edges": 12},
    "expressions": [{"property": "Length", "expression": "Spreadsheet.Width * 2"}]
  }],
  "timeline": ["Box", "Pin"]
}
```

## measure

```json
{
  "objects": [{"name": "Box", "volume_mm3": 6000.0, "area_mm2": 2200.0,
               "center_of_mass_mm": {"x": 5.0, "y": 10.0, "z": 15.0},
               "faces": 6, "edges": 12, "vertices": 8}],
  "total": {"volume_mm3": 6000.0, "area_mm2": 2200.0, "faces": 6, "edges": 12, "vertices": 8},
  "bbox": {"min_mm": [0, 0, 0], "max_mm": [10, 20, 30], "size_mm": [10, 20, 30], "diagonal_mm": 37.4}
}
```

`objects` restricts the measurement to those object names. Overlapping solids are summed as-is;
use a boolean union in FreeCAD first if you need a true union volume.

## bounding_box

Compact form of the bbox block: `size_mm`, `min_mm`, `max_mm`, `center_mm`.

## export_document

| Parameter | Type | Meaning |
| --- | --- | --- |
| `path` | string | Target file, extension decides the format |
| `format` | string, optional | `step`, `iges`, `brep`, `stl`, `obj`, `3mf`, `dxf`, `svg`, `amf`, `fcstd` |
| `document` | string, optional | Source document |

The written file is verified to exist; the response carries its size.

## save_document

Saves to the current path, or to a new `.FCStd` path.

## parameters / set_parameter

`parameters` lists every expression (`Object.Property` → expression) and every spreadsheet alias.

`set_parameter` writes an expression and rebuilds:

```json
{"reference": "Box.Length", "value": "40"}
{"reference": "Width", "value": "Box.Length * 2"}
```

The second form requires `Width` to be a spreadsheet alias.

## recompute

Re-evaluates the document timeline. Useful after `execute_python` touched properties directly.

## undo / redo

Navigate the native FreeCAD document undo stack. `undo` returns `undo_disabled` when the
document has disabled undo recording; `redo` reapplies the latest undone edit.

## execute_python

```json
{"code": "result = [o.Name for o in doc.Objects]"}
```

`doc`, `FreeCAD`/`App` and `result` are in scope. Standard output is captured (last 8 kB).
Errors do not kill the worker; they come back as `freecad_error` with a traceback.
Disabled by default. Enable with `--allow-execute`; `--no-execute` or `--read-only`
disables it. This is trusted host-code execution, not sandboxed.

## screenshot

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `path` | string | — | `.png` or `.svg` target |
| `view` | string | `iso` | `iso`, `front`, `back`, `left`, `right`, `top`, `bottom` |
| `width`, `height` | int | 1200×800 | Pixels, clamped to 200…4096 |
| `document` | string | active | Source document |

Orthographic, flat-shaded projection of the tessellated geometry. No GPU, no X server, no OpenGL.
PNG needs `matplotlib` in FreeCAD's Python; SVG needs nothing and is always available.

## worker_status / restart_worker

`worker_status` reports liveness, PID, versions and the last lines of the worker log.
`restart_worker` replaces the process — unsaved documents are lost.

## Error kinds

| Kind | Meaning |
| --- | --- |
| `worker_unavailable` | freecadcmd missing, crashed or did not connect |
| `timeout` | call exceeded `--timeout`; worker was restarted |
| `unknown_document` / `unknown_object` / `unknown_property` | bad reference |
| `empty_selection` | nothing to measure or render |
| `unsupported_format` | export format not available in this FreeCAD build |
| `freecad_error` | FreeCAD raised; message plus traceback |
| `renderer_unavailable` | PNG dependency missing in FreeCAD embedded Python; use SVG |
| `rejected` | the safety layer refused the request before FreeCAD saw it |
