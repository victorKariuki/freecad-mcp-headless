"""MCP surface: thin, typed tools over the FreeCAD worker."""

from __future__ import annotations

import shutil
import zipfile

from mcp.server.fastmcp import FastMCP

from .bridge import FreeCADError, FreeCADWorker
from .safety import PathGuard, SafetyError, format_for

try:  # older and newer SDKs expose the error class in different places
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore
except Exception:  # pragma: no cover
    class ToolError(RuntimeError):  # type: ignore
        pass


class FreeCADService:
    """Holds the guard, the worker and the execution policy."""

    def __init__(
        self,
        guard: PathGuard,
        worker: FreeCADWorker | None = None,
        gui_worker: FreeCADWorker | None = None,
        *,
        allow_execute: bool = False,
        read_only: bool = False,
        max_script_bytes: int = 1 * 1024 * 1024,
        max_output_bytes: int = 512 * 1024 * 1024,
    ) -> None:
        self.guard = guard
        self.worker = worker or FreeCADWorker()
        self.gui_worker = gui_worker
        self.read_only = read_only
        self.allow_execute = allow_execute and not read_only
        if max_script_bytes <= 0 or max_output_bytes <= 0:
            raise ValueError("resource limits must be positive")
        self.max_script_bytes = max_script_bytes
        self.max_output_bytes = max_output_bytes

    # -- helpers ---------------------------------------------------------
    def call(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> dict:
        if self.read_only and method not in {
            "info", "open", "close", "list_documents", "inspect", "measure",
            "bounding_box", "parameters", "validate", "list_components",
            "physical_properties", "bom", "manufacturing_report", "prepare_simulation",
            "fem_capabilities",
        }:
            raise ToolError("rejected: tool is disabled in read-only mode")
        try:
            return self.worker.call(method, params or {}, timeout=timeout)
        except SafetyError as exc:
            raise ToolError(f"rejected: {exc}") from exc
        except FreeCADError as exc:
            message = f"{exc.kind}: {exc}"
            if exc.detail:
                message += f"\n\n{exc.detail}"
            raise ToolError(message) from exc

    def check_output(self, path) -> None:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ToolError(f"output could not be checked: {exc}") from exc
        if size > self.max_output_bytes:
            raise ToolError(
                f"output is {size} bytes, larger than the limit of {self.max_output_bytes} bytes"
            )

    def gui_call(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> dict:
        if self.gui_worker is None:
            raise ToolError("GUI worker is disabled; start the server with --gui")
        try:
            return self.gui_worker.call(method, params or {}, timeout=timeout)
        except FreeCADError as exc:
            message = f"{exc.kind}: {exc}"
            if exc.detail:
                message += f"\n\n{exc.detail}"
            raise ToolError(message) from exc


def build_server(service: FreeCADService, *, name: str = "freecad-headless") -> FastMCP:
    server = FastMCP(name)

    @server.tool()
    def freecad_info() -> dict:
        """Report the FreeCAD build, worker process and open documents.

        Starts the worker on the first call. Use this to verify a working install.
        """
        return service.call("info")

    @server.tool()
    def create_document(name: str | None = None) -> dict:
        """Create a new empty FreeCAD document."""
        return service.call("create_document", {"name": name})

    @server.tool()
    def create_sketch(
        geometry: list[dict],
        constraints: list[dict] | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Create a planar sketch from typed geometry and common constraints."""
        return service.call(
            "create_sketch",
            {
                "geometry": geometry,
                "constraints": constraints or [],
                "name": name,
                "document": document,
            },
        )

    @server.tool()
    def open_document(path: str, name: str | None = None) -> dict:
        """Open a CAD file and make it the active document.

        Supports .FCStd, .step/.stp, .iges/.igs, .brep, .stl, .obj, .3mf, .dxf, .svg, .amf.
        The file must live inside an allowed directory. Returns the document name,
        object count and the FreeCAD types it contains.
        """
        allowed = service.guard.read_path(path)
        params = {"path": str(allowed)}
        if name:
            params["name"] = name
        return service.call("open", params)

    @server.tool()
    def list_documents() -> dict:
        """List every document in the worker with its file path and modification state."""
        return service.call("list_documents")

    @server.tool()
    def close_document(document: str | None = None) -> dict:
        """Close a document; without an argument the active document is closed."""
        return service.call("close", {"document": document})

    @server.tool()
    def inspect_document(document: str | None = None) -> dict:
        """Describe a document: objects, types, key properties, expressions and timeline order.

        Each object reports volume, area, bounding box, solid/face/edge counts and
        any parametric expressions that drive it.
        """
        return service.call("inspect", {"document": document})

    @server.tool()
    def measure(document: str | None = None, objects: list[str] | None = None) -> dict:
        """Measure geometry in millimetres.

        Returns volume (mm3), surface area (mm2), centre of mass, bounding box,
        diagonal and face/edge/vertex counts — per object and summed. Pass
        ``objects`` to restrict the measurement to selected object names.
        """
        return service.call("measure", {"document": document, "objects": objects})

    @server.tool()
    def bounding_box(document: str | None = None) -> dict:
        """Return the bounding box size, minimum, maximum and centre in millimetres."""
        return service.call("bounding_box", {"document": document})

    @server.tool()
    def create_primitive(
        kind: str,
        name: str | None = None,
        document: str | None = None,
        parameters: dict | None = None,
    ) -> dict:
        """Create a typed Part primitive.

        Supported kinds are box, cylinder, sphere, cone and torus. Dimensions are
        in millimetres and are passed as numeric values in ``parameters``.
        """
        return service.call(
            "create_primitive",
            {"kind": kind, "name": name, "document": document, "parameters": parameters or {}},
        )

    @server.tool()
    def validate_document(document: str | None = None) -> dict:
        """Validate document geometry and report invalid or empty shapes."""
        return service.call("validate", {"document": document})

    @server.tool()
    def backup_document(path: str, destination: str | None = None) -> dict:
        """Create a guarded backup of an existing FCStd document."""
        source = service.guard.read_path(path, extensions={".fcstd", ".fcstd1"})
        target_value = destination or f"{source}.bak"
        target = service.guard.backup_path(target_value)
        shutil.copy2(source, target)
        service.check_output(target)
        return {"source": str(source), "backup": str(target), "bytes": target.stat().st_size}

    @server.tool()
    def restore_document(path: str, backup: str | None = None) -> dict:
        """Restore an FCStd document from a guarded backup; reopen it explicitly afterward."""
        target = service.guard.write_path(path, extensions={".fcstd", ".fcstd1"})
        source = service.guard.backup_path(backup or f"{target}.bak")
        if not source.exists():
            raise ToolError(f"backup does not exist: {source}")
        shutil.copy2(source, target)
        service.check_output(target)
        return {"restored": str(target), "backup": str(source), "bytes": target.stat().st_size}

    @server.tool()
    def snapshot_document(path: str, document: str | None = None) -> dict:
        """Save a document copy without changing its active file path."""
        target = service.guard.write_path(path, extensions={".fcstd", ".fcstd1"})
        result = service.call("snapshot", {"document": document, "path": str(target)})
        service.check_output(target)
        return result

    @server.tool()
    def transaction(operation: str, name: str | None = None, document: str | None = None) -> dict:
        """Begin, commit, or roll back a native FreeCAD document transaction."""
        return service.call(
            "transaction", {"operation": operation, "name": name, "document": document}
        )

    @server.tool()
    def boolean_operation(
        operation: str,
        first: str,
        second: str,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Create a fuse, cut, or common boolean result from two solid objects."""
        return service.call(
            "boolean",
            {
                "operation": operation,
                "first": first,
                "second": second,
                "name": name,
                "document": document,
            },
        )

    @server.tool()
    def extrude_sketch(
        sketch: str,
        height: float | None = None,
        direction: list[float] | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Create a solid by extruding one closed planar sketch wire."""
        return service.call(
            "extrude_sketch",
            {
                "sketch": sketch,
                "height": height,
                "direction": direction,
                "name": name,
                "document": document,
            },
        )

    @server.tool()
    def edge_feature(
        operation: str,
        object: str,
        size: float,
        edges: list[int] | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Apply a fillet or chamfer to all or selected one-based edge indices."""
        return service.call(
            "edge_feature",
            {
                "operation": operation,
                "object": object,
                "size": size,
                "edges": edges,
                "name": name,
                "document": document,
            },
        )

    @server.tool()
    def revolve_sketch(
        sketch: str,
        angle: float = 360.0,
        axis: list[float] | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Revolve one closed sketch wire around an axis."""
        return service.call(
            "revolve_sketch",
            {"sketch": sketch, "angle": angle, "axis": axis or [0, 0, 1], "name": name, "document": document},
        )

    @server.tool()
    def loft_sketches(
        sketches: list[str],
        ruled: bool = False,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Create a solid loft through at least two closed sketch wires."""
        return service.call(
            "loft_sketches",
            {"sketches": sketches, "ruled": ruled, "name": name, "document": document},
        )

    @server.tool()
    def linear_pattern(
        object: str,
        count: int,
        direction: list[float] | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Create a linear compound pattern of a solid object."""
        return service.call(
            "linear_pattern",
            {
                "object": object,
                "count": count,
                "direction": direction or [10, 0, 0],
                "name": name,
                "document": document,
            },
        )

    @server.tool()
    def transform_object(
        object: str,
        translation: dict | None = None,
        rotation: dict | None = None,
        document: str | None = None,
    ) -> dict:
        """Set an object's placement using millimetre translation and axis-angle rotation."""
        return service.call(
            "transform",
            {
                "object": object,
                "translation": translation or {},
                "rotation": rotation or {},
                "document": document,
            },
        )

    @server.tool()
    def check_interference(
        first: str,
        second: str,
        document: str | None = None,
    ) -> dict:
        """Check two solid objects for collision and report overlap and clearance."""
        return service.call(
            "interference",
            {"first": first, "second": second, "document": document},
        )

    @server.tool()
    def create_assembly(name: str = "Assembly", document: str | None = None) -> dict:
        """Create a named assembly container."""
        return service.call("create_assembly", {"name": name, "document": document})

    @server.tool()
    def add_component(
        assembly: str,
        component: str,
        name: str | None = None,
        label: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a linked component instance to an assembly."""
        return service.call(
            "add_component",
            {
                "assembly": assembly,
                "component": component,
                "name": name,
                "label": label,
                "document": document,
            },
        )

    @server.tool()
    def list_components(assembly: str, document: str | None = None) -> dict:
        """List linked component instances and their placements."""
        return service.call("list_components", {"assembly": assembly, "document": document})

    @server.tool()
    def assign_material(
        object: str,
        material: str,
        density_kg_m3: float,
        document: str | None = None,
    ) -> dict:
        """Assign material metadata and density in kg/m³ to a solid object."""
        return service.call(
            "assign_material",
            {
                "object": object,
                "material": material,
                "density_kg_m3": density_kg_m3,
                "document": document,
            },
        )

    @server.tool()
    def physical_properties(
        objects: list[str] | None = None,
        document: str | None = None,
    ) -> dict:
        """Calculate volume, density, mass, and centre of mass."""
        return service.call("physical_properties", {"objects": objects, "document": document})

    @server.tool()
    def bill_of_materials(objects: list[str] | None = None, document: str | None = None) -> dict:
        """Generate a grouped bill of materials from document solids."""
        return service.call("bom", {"objects": objects, "document": document})

    @server.tool()
    def package_project(paths: list[str], output: str) -> dict:
        """Create a ZIP manufacturing/project package from allowed files."""
        if not paths:
            raise ToolError("at least one input path is required")
        target = service.guard.package_path(output)
        files = [service.guard.read_path(path) for path in paths]
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(path, arcname=path.name)
        service.check_output(target)
        return {"path": str(target), "files": [path.name for path in files], "bytes": target.stat().st_size}

    @server.tool()
    def create_drawing_page(
        objects: list[str],
        name: str = "DrawingPage",
        template: str = "A4_Landscape_TD.svg",
        directions: list[list[float]] | None = None,
        scale: float = 1.0,
        document: str | None = None,
    ) -> dict:
        """Create a native TechDraw page and views without requiring the GUI."""
        return service.call(
            "create_drawing_page",
            {
                "objects": objects,
                "name": name,
                "template": template,
                "directions": directions,
                "scale": scale,
                "document": document,
            },
        )

    @server.tool()
    def gui_open_document(path: str, name: str | None = None) -> dict:
        """Open an FCStd document in the optional FreeCAD GUI worker."""
        allowed = service.guard.read_path(path, extensions={".fcstd", ".fcstd1"})
        return service.gui_call("gui_open", {"path": str(allowed), "name": name})

    @server.tool()
    def gui_activate_page(page: str, document: str | None = None) -> dict:
        """Show a TechDraw page in the FreeCAD GUI worker."""
        return service.gui_call("gui_activate_page", {"page": page, "document": document})

    @server.tool()
    def gui_update_view(
        view: str,
        scale: float | None = None,
        x: float | None = None,
        y: float | None = None,
        direction: list[float] | None = None,
        document: str | None = None,
    ) -> dict:
        """Update a TechDraw view's scale, position, or projection direction."""
        return service.gui_call(
            "gui_update_view",
            {key: value for key, value in {
                "view": view, "scale": scale, "x": x, "y": y,
                "direction": direction, "document": document,
            }.items() if value is not None},
        )

    @server.tool()
    def gui_export_page(
        page: str,
        path: str,
        document: str | None = None,
    ) -> dict:
        """Export a rendered TechDraw page through the FreeCAD GUI worker.

        Supported formats depend on the FreeCAD build; SVG and PDF are the usual
        options. The output remains inside the configured allow-list.
        """
        target = service.guard.write_path(path, extensions={".svg", ".pdf", ".dxf"})
        result = service.gui_call(
            "gui_export_page", {"page": page, "path": str(target), "document": document}
        )
        service.check_output(target)
        return result

    @server.tool()
    def gui_print_page(page: str, path: str, document: str | None = None) -> dict:
        """Render a TechDraw page through the GUI print pipeline to a guarded PDF."""
        target = service.guard.write_path(path, extensions={".pdf"})
        result = service.gui_call(
            "gui_print_page", {"page": page, "path": str(target), "document": document}
        )
        service.check_output(target)
        return result

    @server.tool()
    def gui_capture_page(
        page: str,
        path: str,
        width: int = 1600,
        height: int = 1100,
        document: str | None = None,
    ) -> dict:
        """Capture a PNG preview of the rendered TechDraw page scene."""
        target = service.guard.png_path(path)
        result = service.gui_call(
            "gui_capture_page",
            {"page": page, "path": str(target), "width": width, "height": height, "document": document},
        )
        service.check_output(target)
        return result

    @server.tool()
    def gui_close_document(document: str | None = None) -> dict:
        """Close a document in the optional FreeCAD GUI worker."""
        return service.gui_call("gui_close", {"document": document})

    @server.tool()
    def gui_status() -> dict:
        """Report documents and active document in the optional GUI worker."""
        return service.gui_call("gui_status")

    @server.tool()
    def gui_diagnostics() -> dict:
        """Report GUI health, active workbench, selection, camera, and clipping state."""
        return service.gui_call("gui_diagnostics")

    @server.tool()
    def gui_capture_viewport(
        path: str,
        standard: str | None = None,
        width: int = 1600,
        height: int = 1100,
        fit: bool = True,
        document: str | None = None,
    ) -> dict:
        """Capture a real OpenGL 3D viewport PNG."""
        target = service.guard.png_path(path)
        result = service.gui_call(
            "gui_capture_viewport",
            {"path": str(target), "standard": standard, "width": width, "height": height,
             "fit": fit, "document": document},
        )
        service.check_output(target)
        return result

    @server.tool()
    def gui_camera(
        standard: str | None = None,
        camera_type: str | None = None,
        fit: bool = False,
        zoom_in: int = 0,
        zoom_out: int = 0,
        rotate_left: int = 0,
        rotate_right: int = 0,
        pan: list[float] | None = None,
        orientation: dict | None = None,
        document: str | None = None,
    ) -> dict:
        """Control the GUI camera with standard views, zoom, rotation, pan, and orientation."""
        return service.gui_call(
            "gui_camera",
            {key: value for key, value in {
                "standard": standard, "camera_type": camera_type, "fit": fit,
                "zoom_in": zoom_in, "zoom_out": zoom_out, "rotate_left": rotate_left,
                "rotate_right": rotate_right, "pan": pan, "orientation": orientation,
                "document": document,
            }.items() if value is not None},
        )

    @server.tool()
    def gui_set_display(
        object: str,
        visible: bool | None = None,
        display_mode: str | None = None,
        transparency: int | None = None,
        shape_color: list[float] | None = None,
        line_color: list[float] | None = None,
        line_width: float | None = None,
        selection_style: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Set object visibility, display mode, transparency, colors, and line style."""
        return service.gui_call(
            "gui_set_display",
            {key: value for key, value in {
                "object": object, "visible": visible, "display_mode": display_mode,
                "transparency": transparency, "shapeColor": shape_color, "lineColor": line_color,
                "line_width": line_width, "selection_style": selection_style,
                "document": document,
            }.items() if value is not None},
        )

    @server.tool()
    def gui_selection(
        objects: list[str] | None = None,
        clear: bool = True,
        highlight: bool = True,
        document: str | None = None,
    ) -> dict:
        """Select and highlight model objects in the GUI."""
        return service.gui_call(
            "gui_selection", {"objects": objects or [], "clear": clear,
                               "highlight": highlight, "document": document}
        )

    @server.tool()
    def gui_clipping(
        enabled: bool | None = None,
        origin: list[float] | None = None,
        normal: list[float] | None = None,
        document: str | None = None,
    ) -> dict:
        """Enable or disable a 3D clipping plane with an origin and normal."""
        return service.gui_call(
            "gui_clipping", {"enabled": enabled, "origin": origin, "normal": normal,
                              "document": document}
        )

    @server.tool()
    def gui_workbench(name: str | None = None) -> dict:
        """List workbenches or activate a named workbench."""
        return service.gui_call("gui_workbench", {"name": name})

    @server.tool()
    def gui_update_page(
        page: str,
        label: str | None = None,
        scale: float | None = None,
        keep_updated: bool | None = None,
        projection_type: str | None = None,
        editable_texts: dict | None = None,
        document: str | None = None,
    ) -> dict:
        """Update TechDraw page metadata, scale, projection, and title-block text."""
        return service.gui_call(
            "gui_update_page",
            {key: value for key, value in {
                "page": page, "label": label, "scale": scale, "keep_updated": keep_updated,
                "projection_type": projection_type, "editable_texts": editable_texts,
                "document": document,
            }.items() if value is not None},
        )

    @server.tool()
    def gui_set_template(
        page: str,
        path: str,
        editable_texts: dict | None = None,
        document: str | None = None,
    ) -> dict:
        """Set a guarded SVG TechDraw template and optionally edit title-block fields."""
        target = service.guard.read_path(path, extensions={".svg"})
        return service.gui_call(
            "gui_set_template", {"page": page, "path": str(target),
                                  "editable_texts": editable_texts, "document": document}
        )

    @server.tool()
    def gui_add_annotation(
        page: str,
        text: str | list[str],
        x: float = 100.0,
        y: float = 100.0,
        name: str | None = None,
        rotation: float = 0.0,
        scale: float = 1.0,
        text_size: float | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a TechDraw annotation to a page."""
        return service.gui_call("gui_add_annotation", {
            "page": page, "text": text, "x": x, "y": y, "name": name,
            "rotation": rotation, "scale": scale, "text_size": text_size, "document": document,
        })

    @server.tool()
    def gui_add_dimension(
        page: str,
        references2d: list[list[str]],
        x: float = 100.0,
        y: float = 100.0,
        name: str | None = None,
        format_spec: str | None = None,
        show_units: bool | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a TechDraw dimension using view/subelement references such as [view, Edge1]."""
        return service.gui_call("gui_add_dimension", {
            "page": page, "references2d": references2d, "x": x, "y": y, "name": name,
            "format_spec": format_spec, "show_units": show_units, "document": document,
        })

    @server.tool()
    def gui_add_balloon(
        page: str,
        source_view: str,
        text: str,
        x: float = 100.0,
        y: float = 100.0,
        name: str | None = None,
        bubble_shape: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a TechDraw balloon tied to a source view."""
        return service.gui_call("gui_add_balloon", {
            "page": page, "source_view": source_view, "text": text, "x": x, "y": y,
            "name": name, "bubble_shape": bubble_shape, "document": document,
        })

    @server.tool()
    def gui_add_projection_group(
        page: str,
        source_view: str,
        projections: list[str] | None = None,
        projection_type: str | None = None,
        scale: float | None = None,
        spacing_x: float | None = None,
        spacing_y: float | None = None,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a TechDraw projection group from an existing part view."""
        return service.gui_call("gui_add_projection_group", {
            "page": page, "source_view": source_view, "projections": projections,
            "projection_type": projection_type, "scale": scale, "spacing_x": spacing_x,
            "spacing_y": spacing_y, "name": name, "document": document,
        })

    @server.tool()
    def gui_add_section_view(
        page: str,
        base_view: str,
        direction: list[float] | None = None,
        normal: list[float] | None = None,
        origin: list[float] | None = None,
        x: float = 100.0,
        y: float = 100.0,
        name: str | None = None,
        section_symbol: str | None = None,
        cut_surface_display: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a TechDraw section view based on an existing part view."""
        direction = direction or [0.0, 1.0, 0.0]
        normal = normal or [-1.0, 0.0, 0.0]
        origin = origin or [0.0, 0.0, 0.0]
        return service.gui_call("gui_add_section_view", {
            "page": page, "base_view": base_view, "direction": direction, "normal": normal,
            "origin": origin, "x": x, "y": y, "name": name, "section_symbol": section_symbol,
            "cut_surface_display": cut_surface_display, "document": document,
        })

    @server.tool()
    def gui_add_detail_view(
        page: str,
        base_view: str,
        anchor: list[float],
        radius: float,
        x: float = 100.0,
        y: float = 100.0,
        name: str | None = None,
        document: str | None = None,
    ) -> dict:
        """Add a circular TechDraw detail view."""
        return service.gui_call("gui_add_detail_view", {
            "page": page, "base_view": base_view, "anchor": anchor, "radius": radius,
            "x": x, "y": y, "name": name, "document": document,
        })

    @server.tool()
    def gui_add_cosmetic(
        view: str,
        geometry: str,
        points: list[list[float]] | None = None,
        radius: float = 1.0,
        start_angle: float = 0.0,
        end_angle: float = 360.0,
        subobjects: list[str] | None = None,
        mode: str = "vertical",
        document: str | None = None,
    ) -> dict:
        """Add TechDraw cosmetic line/circle/arc/vertex/centerline geometry."""
        return service.gui_call("gui_add_cosmetic", {
            "view": view, "geometry": geometry, "points": points, "radius": radius,
            "start_angle": start_angle, "end_angle": end_angle, "subobjects": subobjects,
            "mode": mode, "document": document,
        })

    @server.tool()
    def manufacturing_report(objects: list[str] | None = None, document: str | None = None) -> dict:
        """Report dimensions, solids, materials, and basic manufacturing readiness."""
        return service.call("manufacturing_report", {"objects": objects, "document": document})

    @server.tool()
    def prepare_simulation(
        loads: list[dict] | None = None,
        analysis_type: str = "static_structural",
        objects: list[str] | None = None,
        document: str | None = None,
    ) -> dict:
        """Prepare a solver-neutral analysis description without running a solver."""
        return service.call(
            "prepare_simulation",
            {"loads": loads or [], "analysis_type": analysis_type, "objects": objects, "document": document},
        )

    @server.tool()
    def fem_capabilities() -> dict:
        """Report installed headless FEM modules, mesher, and CalculiX availability."""
        return service.call("fem_capabilities")

    @server.tool()
    def run_simulation(
        object: str,
        output: str,
        force: float = 1000.0,
        axis: str = "x",
        mesh_size: float = 5.0,
        youngs_modulus: float = 210000.0,
        poisson_ratio: float = 0.3,
        density_g_mm3: float = 7.8e-9,
        document: str | None = None,
    ) -> dict:
        """Run a bounded static tetrahedral analysis with Gmsh and CalculiX."""
        target = service.guard.write_path(output, extensions={".json"})
        result = service.call(
            "run_simulation",
            {
                "object": object,
                "output": str(target),
                "force": force,
                "axis": axis,
                "mesh_size": mesh_size,
                "youngs_modulus": youngs_modulus,
                "poisson_ratio": poisson_ratio,
                "density_g_mm3": density_g_mm3,
                "document": document,
            },
            timeout=service.worker.config.timeout,
        )
        service.check_output(target)
        return result

    @server.tool()
    def export_document(path: str, document: str | None = None, format: str | None = None) -> dict:
        """Export the document geometry to STEP, IGES, BREP, STL, OBJ, 3MF, DXF, SVG, AMF or FCStd.

        The format is inferred from the file extension unless ``format`` is given.
        Returns the written path, format and byte size.
        """
        target = service.guard.write_path(path)
        fmt, target = format_for(target, format)
        target = service.guard.write_path(str(target))
        result = service.call(
            "export", {"document": document, "path": str(target), "format": fmt}
        )
        service.check_output(target)
        return result

    @server.tool()
    def save_document(path: str | None = None, document: str | None = None) -> dict:
        """Save the document to disk, optionally to a new .FCStd path."""
        target = None
        if path:
            target = str(service.guard.write_path(path, extensions={".fcstd", ".fcstd1"}))
        result = service.call("save", {"document": document, "path": target})
        if target:
            service.check_output(service.guard.read_path(target, extensions={".fcstd", ".fcstd1"}))
        return result

    @server.tool()
    def parameters(document: str | None = None) -> dict:
        """List every parametric expression and spreadsheet alias in the document."""
        return service.call("parameters", {"document": document})

    @server.tool()
    def set_parameter(reference: str, value: str, document: str | None = None) -> dict:
        """Set a parameter and rebuild the model.

        ``reference`` is either ``Object.Property`` (for example ``Box.Length``) or a
        spreadsheet alias. ``value`` is a number or a FreeCAD expression such as
        ``40 mm`` or ``Box.Length * 2``.
        """
        return service.call(
            "set_parameter", {"document": document, "reference": reference, "value": value}
        )

    @server.tool()
    def recompute(document: str | None = None) -> dict:
        """Re-evaluate the document timeline after external changes."""
        return service.call("recompute", {"document": document})

    @server.tool()
    def undo(document: str | None = None) -> dict:
        """Undo the latest document transaction or edit."""
        return service.call("undo", {"document": document})

    @server.tool()
    def redo(document: str | None = None) -> dict:
        """Redo the latest undone document edit."""
        return service.call("redo", {"document": document})

    if service.allow_execute:

        @server.tool()
        def execute_python(code: str, document: str | None = None) -> dict:
            """Run Python inside the FreeCAD worker and return stdout plus ``result``.

            The document is available as ``doc``, the FreeCAD module as ``FreeCAD``
            (alias ``App``). Assign to a variable named ``result`` to return data.
            This tool is the escape hatch for anything the other tools do not cover;
            it can be disabled on the server with ``--no-execute``.
            """
            if len(code.encode("utf-8")) > service.max_script_bytes:
                raise ToolError(f"script exceeds the {service.max_script_bytes}-byte limit")
            return service.call("execute", {"document": document, "code": code})

    @server.tool()
    def screenshot(
        path: str,
        document: str | None = None,
        view: str = "iso",
        width: int = 1200,
        height: int = 800,
    ) -> dict:
        """Render the model to a PNG (or SVG) without a display or GPU.

        Views: iso, front, back, left, right, top, bottom. The image is an orthographic,
        flat-shaded projection of the tessellated geometry, annotated with the
        bounding-box size in millimetres.
        """
        if path.lower().endswith(".png"):
            target = service.guard.png_path(path)
        else:
            target = service.guard.write_path(path)
        result = service.call(
            "screenshot",
            {
                "document": document,
                "path": str(target),
                "view": view,
                "width": max(200, min(4096, int(width))),
                "height": max(200, min(4096, int(height))),
            },
        )
        service.check_output(target)
        return result

    @server.tool()
    def worker_status() -> dict:
        """Report worker health, PID, FreeCAD version and the tail of its log."""
        return {
            "worker": service.worker.describe(),
            "allowed_directories": service.guard.describe_roots(),
            "execute_enabled": service.allow_execute,
            "read_only": service.read_only,
            "max_script_bytes": service.max_script_bytes,
            "max_output_bytes": service.max_output_bytes,
            "log_tail": service.worker.last_log(15),
            "gui_worker": service.gui_worker.describe() if service.gui_worker else None,
        }

    @server.tool()
    def restart_worker() -> dict:
        """Restart the FreeCAD process. Open documents are lost unless saved."""
        hello = service.worker.restart()
        return {"restarted": True, "hello": hello}

    if service.read_only:
        for tool in (
            "export_document", "save_document", "set_parameter", "recompute",
            "screenshot", "restart_worker", "undo", "redo", "create_document", "create_primitive",
            "boolean_operation", "transform_object",
            "create_sketch",
            "extrude_sketch",
            "edge_feature",
            "revolve_sketch", "loft_sketches", "linear_pattern",
            "backup_document", "restore_document",
            "snapshot_document", "transaction",
            "check_interference",
            "create_assembly", "add_component",
            "assign_material", "package_project",
            "create_drawing_page",
            "run_simulation",
            "gui_open_document", "gui_activate_page", "gui_update_view",
            "gui_export_page", "gui_print_page", "gui_capture_page", "gui_capture_viewport", "gui_camera",
            "gui_set_display", "gui_selection", "gui_clipping", "gui_workbench",
            "gui_update_page", "gui_set_template", "gui_add_annotation", "gui_add_dimension",
            "gui_add_balloon", "gui_add_projection_group", "gui_add_section_view",
            "gui_add_detail_view", "gui_add_cosmetic", "gui_close_document", "gui_status",
            "gui_diagnostics",
        ):
            server.remove_tool(tool)

    return server
