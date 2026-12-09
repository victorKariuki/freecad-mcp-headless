"""Worker process that runs *inside* FreeCAD.

Started by :mod:`freecad_mcp.bridge` as ``freecadcmd worker.py``. It connects back to
the server over loopback TCP, authenticates with a one-time token and then serves
JSON lines until the server closes the connection.

This file must stay standalone: FreeCAD's embedded interpreter does not see the
virtualenv the MCP server runs in, so only the standard library and FreeCAD modules
may be imported at module level. ``matplotlib`` is imported lazily for PNG output.
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import traceback

import FreeCAD  # type: ignore  # provided by freecadcmd

try:  # Only available when this file is executed by the GUI executable.
    import FreeCADGui  # type: ignore
    import TechDrawGui  # type: ignore
    from pivy import coin  # type: ignore
    from PySide import QtCore, QtGui  # type: ignore
except ImportError:  # pragma: no cover - exercised by freecadcmd, not unit Python
    FreeCADGui = None
    TechDrawGui = None
    QtCore = None
    QtGui = None
    coin = None

PROTOCOL_VERSION = 1
MAX_TRACEBACK = 4000
GUI_ACTIVE_PAGE = None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _jsonable(value, depth: int = 0):
    """Convert FreeCAD values into plain JSON types."""
    if depth > 6:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 6)
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v, depth + 1) for k, v in value.items()}
    for attr in ("x", "y", "z"):
        if hasattr(value, attr) and not hasattr(value, "__len__"):
            try:
                return {axis: _jsonable(getattr(value, axis), depth + 1) for axis in ("x", "y", "z")}
            except Exception:
                break
    if hasattr(value, "Value"):
        try:
            return _jsonable(value.Value, depth + 1)
        except Exception:
            pass
    if hasattr(value, "Length"):
        try:
            return _jsonable(value.Length, depth + 1)
        except Exception:
            pass
    return str(value)


def _vec(v):
    return {"x": round(v.x, 6), "y": round(v.y, 6), "z": round(v.z, 6)}


class WorkerError(Exception):
    def __init__(self, message: str, kind: str = "worker_error") -> None:
        super().__init__(message)
        self.kind = kind


def _documents() -> dict:
    return FreeCAD.listDocuments()


def _doc(name: str | None = None):
    """Resolve a document by internal name, label or file stem."""
    if not name:
        doc = FreeCAD.ActiveDocument
        if doc is None:
            raise WorkerError("no document is open; pass a document name", "no_document")
        return doc
    docs = _documents()
    if name in docs:
        return docs[name]
    wanted = name.strip().lower()
    for doc in docs.values():
        if doc.Label.lower() == wanted or doc.Name.lower() == wanted:
            return doc
    # FreeCAD rewrites file stems into valid internal names (fc-smoke -> fc_smoke)
    normalised = "".join(c if c.isalnum() or c == "_" else "_" for c in name)
    for doc in docs.values():
        if doc.Name.lower() == normalised.lower():
            return doc
        try:
            if doc.FileName and os.path.splitext(os.path.basename(doc.FileName))[0].lower() == wanted:
                return doc
        except Exception:
            continue
    raise WorkerError(
        f"unknown document {name!r}; open documents: {', '.join(docs) or '(none)'}",
        "unknown_document",
    )


CONTAINER_TYPES = {
    "App::Part",
    "App::DocumentObjectGroup",
    "App::Origin",
    "App::Line",
    "App::Plane",
    "App::Point",
    "App::LinkGroup",
    # PartDesign reference geometry: datum planes/axes/lines have a face or edge with
    # infinite extents. They are construction geometry, not material, and they would
    # otherwise poison every volume sum and blow the bounding box up to ~1e100.
    "PartDesign::Plane",
    "PartDesign::Line",
    "PartDesign::Point",
    "PartDesign::CoordinateSystem",
    "Sketcher::SketchObject",
}

# A real part is measured in millimetres; anything beyond this is reference geometry
# or a corrupt shape, never a printable body.
MAX_EXTENT_MM = 1e7


def _is_meaningful(shape) -> bool:
    """True when a shape has finite, human-scale extents and actual geometry."""
    try:
        if shape.isNull():
            return False
        if not shape.Faces and not shape.Solids:
            return False
        box = shape.BoundBox
        for length in (box.XLength, box.YLength, box.ZLength):
            if length != length or length > MAX_EXTENT_MM:  # NaN or absurd
                return False
        return True
    except Exception:
        return False


def _shapes(doc, objects=None):
    """Yield (object, shape) for measurable shapes.

    Containers (App::Part) and reference geometry (axes, planes) are skipped: their
    shape duplicates the children and would double every volume and blow up the
    bounding box with infinite extents.

    PartDesign features (Pad, Pocket, Boolean, Pattern, …) each carry the *current*
    result of their whole body, so measuring every feature sums the same solid many
    times over. Unless the caller names them explicitly, only the Body is measured.
    """
    if objects:
        wanted = {o.strip() for o in objects}
        nested: set[str] = set()
    else:
        wanted = None
        nested = {
            child.Name
            for body in doc.Objects
            if body.TypeId == "PartDesign::Body"
            for child in getattr(body, "Group", []) or []
        }
    for obj in doc.Objects:
        if wanted is not None and obj.Name not in wanted and obj.Label not in wanted:
            continue
        if obj.TypeId in CONTAINER_TYPES:
            continue
        if obj.Name in nested:
            continue
        shape = getattr(obj, "Shape", None)
        if shape is None:
            continue
        if not _is_meaningful(shape):
            continue
        yield obj, shape


def _doc_summary(doc) -> dict:
    return {
        "name": doc.Name,
        "label": doc.Label,
        "file": doc.FileName or None,
        "objects": len(doc.Objects),
        "modified": bool(doc.isTouched()),
    }


def _bbox_of(shapes):
    from FreeCAD import BoundBox  # local import keeps module import cheap

    box = None
    for _, shape in shapes:
        try:
            b = shape.BoundBox
        except Exception:
            continue
        if b is None or b.isValid() is False:
            continue
        if box is None:
            box = BoundBox(b.XMin, b.YMin, b.ZMin, b.XMax, b.YMax, b.ZMax)
        else:
            box.add(b)
    return box


# --------------------------------------------------------------------------- #
# methods
# --------------------------------------------------------------------------- #
def m_ping(params):
    return {"pong": True, "documents": list(_documents())}


def m_create_document(params):
    requested = params.get("name")
    if requested is not None and not isinstance(requested, str):
        raise WorkerError("document name must be a string", "invalid_argument")
    doc = FreeCAD.newDocument(requested or "Untitled")
    return _doc_summary(doc)


def _xy(value, key):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise WorkerError(f"{key} must be a two-item coordinate", "invalid_argument")
    try:
        result = [float(value[0]), float(value[1])]
    except (TypeError, ValueError) as exc:
        raise WorkerError(f"{key} coordinates must be numeric", "invalid_argument") from exc
    if not all(math.isfinite(v) for v in result):
        raise WorkerError(f"{key} coordinates must be finite", "invalid_argument")
    return result


def m_create_sketch(params):
    import Part
    import Sketcher

    requested_document = params.get("document")
    if requested_document:
        doc = _doc(requested_document)
    elif FreeCAD.ActiveDocument is not None:
        doc = FreeCAD.ActiveDocument
    else:
        doc = FreeCAD.newDocument("Untitled")
    name = str(params.get("name") or "Sketch")
    geometry = params.get("geometry") or []
    if not isinstance(geometry, list):
        raise WorkerError("geometry must be a list", "invalid_argument")
    sketch = doc.addObject("Sketcher::SketchObject", name)
    created = []
    for index, item in enumerate(geometry):
        if not isinstance(item, dict):
            raise WorkerError(f"geometry item {index} must be an object", "invalid_argument")
        kind = str(item.get("type") or "").lower()
        if kind == "line":
            start = _xy(item.get("start"), f"geometry[{index}].start")
            end = _xy(item.get("end"), f"geometry[{index}].end")
            shape = Part.LineSegment(FreeCAD.Vector(*start, 0), FreeCAD.Vector(*end, 0))
        elif kind == "circle":
            center = _xy(item.get("center"), f"geometry[{index}].center")
            radius = float(item.get("radius"))
            if not math.isfinite(radius) or radius <= 0:
                raise WorkerError(f"geometry[{index}].radius must be positive", "invalid_argument")
            shape = Part.Circle(FreeCAD.Vector(*center, 0), FreeCAD.Vector(0, 0, 1), radius)
        elif kind == "arc":
            center = _xy(item.get("center"), f"geometry[{index}].center")
            radius = float(item.get("radius"))
            start = float(item.get("start_angle"))
            end = float(item.get("end_angle"))
            if not all(math.isfinite(v) for v in (radius, start, end)) or radius <= 0:
                raise WorkerError(f"geometry[{index}] has invalid arc values", "invalid_argument")
            shape = Part.ArcOfCircle(
                Part.Circle(FreeCAD.Vector(*center, 0), FreeCAD.Vector(0, 0, 1), radius),
                start,
                end,
            )
        else:
            raise WorkerError(
                f"unsupported sketch geometry {kind!r}; expected line, circle or arc",
                "unsupported_geometry",
            )
        created.append(sketch.addGeometry(shape, False))

    constraint_results = []
    for index, item in enumerate(params.get("constraints") or []):
        if not isinstance(item, dict):
            raise WorkerError(f"constraint {index} must be an object", "invalid_argument")
        kind = str(item.get("type") or "").lower()
        try:
            geometry_index = int(item.get("geometry"))
            if kind in {"horizontal", "vertical"}:
                constraint = Sketcher.Constraint(kind.title(), geometry_index)
            elif kind == "coincident":
                other = int(item.get("other_geometry"))
                point = int(item.get("point", 1))
                other_point = int(item.get("other_point", 1))
                constraint = Sketcher.Constraint(
                    "Coincident", geometry_index, point, other, other_point
                )
            elif kind in {"parallel", "perpendicular", "tangent", "equal"}:
                other = int(item.get("other_geometry"))
                constraint = Sketcher.Constraint(kind.title(), geometry_index, other)
            elif kind in {"distance", "distance_x", "distance_y", "radius", "diameter"}:
                value = float(item.get("value"))
                if not math.isfinite(value) or value <= 0:
                    raise ValueError("constraint value must be positive and finite")
                constraint_type = {
                    "distance": "Distance",
                    "distance_x": "DistanceX",
                    "distance_y": "DistanceY",
                    "radius": "Radius",
                    "diameter": "Diameter",
                }[kind]
                constraint = Sketcher.Constraint(constraint_type, geometry_index, value)
            else:
                raise WorkerError(
                    f"unsupported sketch constraint {kind!r}", "unsupported_constraint"
                )
            constraint_results.append(sketch.addConstraint(constraint))
        except WorkerError:
            raise
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise WorkerError(f"invalid constraint {index}: {exc}", "invalid_constraint") from exc
    doc.recompute()
    return {
        "document": doc.Name,
        "sketch": sketch.Name,
        "geometry_count": len(created),
        "constraint_count": len(constraint_results),
        "degrees_of_freedom": sketch.SolverMessages if hasattr(sketch, "SolverMessages") else None,
    }


def m_info(params):
    version = FreeCAD.Version()
    return {
        "worker": {
            "protocol": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "executable": sys.executable,
        },
        "freecad": {
            "version": ".".join(str(v) for v in version[:3]),
            "build": version[3] if len(version) > 3 else None,
            "revision": version[4] if len(version) > 4 else None,
        },
        "documents": [_doc_summary(d) for d in _documents().values()],
    }


def m_open(params):
    path = params["path"]
    name = params.get("name")
    lower = path.lower()
    if lower.endswith((".fcstd", ".fcstd1")):
        doc = FreeCAD.openDocument(path, name) if name else FreeCAD.openDocument(path)
    else:
        # In console mode FreeCAD's OpenHandler for foreign formats routes through the
        # GUI, so import explicitly into a fresh document instead.
        import Import
        import Mesh

        label = name or os.path.splitext(os.path.basename(path))[0]
        doc = FreeCAD.newDocument(label)
        if lower.endswith((".stl", ".obj", ".ply", ".amf", ".3mf")):
            Mesh.insert(path, doc.Name)
        else:
            Import.insert(path, doc.Name)
    doc.recompute()
    result = _doc_summary(doc)
    result["kinds"] = sorted({o.TypeId for o in doc.Objects})
    return result


def m_list_documents(params):
    return {"documents": [_doc_summary(d) for d in _documents().values()]}


def m_close(params):
    doc = _doc(params.get("document"))
    name = doc.Name
    FreeCAD.closeDocument(name)
    return {"closed": name, "documents": list(_documents())}


def m_save(params):
    doc = _doc(params.get("document"))
    path = params.get("path")
    if path:
        doc.saveAs(path)
    else:
        doc.save()
    return {"saved": doc.FileName, "document": doc.Name}


def m_snapshot(params):
    doc = _doc(params.get("document"))
    path = params.get("path")
    if not path:
        raise WorkerError("snapshot path is required", "invalid_argument")
    doc.saveCopy(path)
    if not os.path.exists(path):
        raise WorkerError("FreeCAD did not create the snapshot", "save_failed")
    return {"document": doc.Name, "path": path, "bytes": os.path.getsize(path)}


def m_transaction(params):
    doc = _doc(params.get("document"))
    operation = str(params.get("operation") or "").lower()
    if operation == "begin":
        doc.openTransaction(str(params.get("name") or "MCP transaction"))
    elif operation == "commit":
        doc.commitTransaction()
    elif operation in {"rollback", "abort"}:
        doc.abortTransaction()
    else:
        raise WorkerError("operation must be begin, commit, or rollback", "invalid_argument")
    return {
        "document": doc.Name,
        "operation": "rollback" if operation == "abort" else operation,
        "pending": bool(doc.HasPendingTransaction),
    }


def m_inspect(params):
    doc = _doc(params.get("document"))
    objects = []
    for obj in doc.Objects:
        entry = {
            "name": obj.Name,
            "label": obj.Label,
            "type": obj.TypeId,
            "visible": bool(getattr(obj, "Visibility", True)),
        }
        shape = getattr(obj, "Shape", None)
        if shape is not None:
            try:
                if not shape.isNull():
                    b = shape.BoundBox
                    entry["shape"] = {
                        "volume_mm3": round(shape.Volume, 4),
                        "area_mm2": round(shape.Area, 4),
                        "bbox_mm": [round(b.XLength, 4), round(b.YLength, 4), round(b.ZLength, 4)],
                        "solids": len(shape.Solids),
                        "faces": len(shape.Faces),
                        "edges": len(shape.Edges),
                    }
            except Exception:
                entry["shape"] = {"error": "shape could not be inspected"}
        expressions = []
        try:
            for prop, expr in obj.ExpressionEngine:
                expressions.append({"property": prop, "expression": expr})
        except Exception:
            pass
        if expressions:
            entry["expressions"] = expressions
        objects.append(entry)
    return {
        "document": _doc_summary(doc),
        "objects": objects,
        "timeline": [o.Name for o in doc.Objects],
    }


def m_measure(params):
    doc = _doc(params.get("document"))
    shapes = list(_shapes(doc, params.get("objects")))
    if not shapes:
        raise WorkerError("no solid geometry found in the requested scope", "empty_selection")
    total_volume = 0.0
    total_area = 0.0
    faces = edges = vertices = 0
    per_object = []
    for obj, shape in shapes:
        volume = float(shape.Volume)
        area = float(shape.Area)
        total_volume += volume
        total_area += area
        faces += len(shape.Faces)
        edges += len(shape.Edges)
        vertices += len(shape.Vertexes)
        try:
            com = _vec(shape.CenterOfMass)
        except Exception:
            com = None
        per_object.append(
            {
                "name": obj.Name,
                "label": obj.Label,
                "volume_mm3": round(volume, 4),
                "area_mm2": round(area, 4),
                "center_of_mass_mm": com,
                "faces": len(shape.Faces),
                "edges": len(shape.Edges),
                "vertices": len(shape.Vertexes),
            }
        )
    box = _bbox_of(shapes)
    bbox = None
    if box is not None:
        bbox = {
            "min_mm": [round(box.XMin, 4), round(box.YMin, 4), round(box.ZMin, 4)],
            "max_mm": [round(box.XMax, 4), round(box.YMax, 4), round(box.ZMax, 4)],
            "size_mm": [round(box.XLength, 4), round(box.YLength, 4), round(box.ZLength, 4)],
            "diagonal_mm": round(math.sqrt(box.XLength**2 + box.YLength**2 + box.ZLength**2), 4),
        }
    return {
        "document": doc.Name,
        "units": "mm",
        "objects": per_object,
        "total": {
            "volume_mm3": round(total_volume, 4),
            "area_mm2": round(total_area, 4),
            "faces": faces,
            "edges": edges,
            "vertices": vertices,
        },
        "bbox": bbox,
    }


def m_bounding_box(params):
    doc = _doc(params.get("document"))
    shapes = list(_shapes(doc, params.get("objects")))
    if not shapes:
        raise WorkerError("no solid geometry found in the requested scope", "empty_selection")
    box = _bbox_of(shapes)
    if box is None:
        raise WorkerError("could not compute a bounding box", "empty_selection")
    return {
        "size_mm": [round(box.XLength, 4), round(box.YLength, 4), round(box.ZLength, 4)],
        "min_mm": [round(box.XMin, 4), round(box.YMin, 4), round(box.ZMin, 4)],
        "max_mm": [round(box.XMax, 4), round(box.YMax, 4), round(box.ZMax, 4)],
        "center_mm": [
            round((box.XMin + box.XMax) / 2, 4),
            round((box.YMin + box.YMax) / 2, 4),
            round((box.ZMin + box.ZMax) / 2, 4),
        ],
    }


def m_export(params):
    import Import
    import Mesh

    doc = _doc(params.get("document"))
    path = params["path"]
    fmt = params.get("format") or os.path.splitext(path)[1].lstrip(".").lower()
    shapes = [obj for obj, _ in _shapes(doc, params.get("objects"))]
    if not shapes:
        shapes = [o for o in doc.Objects if hasattr(o, "Shape")]
    if not shapes:
        raise WorkerError("document has no exportable objects", "empty_selection")

    if fmt == "fcstd":
        doc.saveAs(path)
    elif fmt in {"step", "stp", "iges", "igs", "brep", "dxf", "svg", "amf"}:
        Import.export(shapes, path)
    elif fmt in {"stl", "obj", "ply", "3mf"}:
        Mesh.export(shapes, path)
    else:
        raise WorkerError(f"unsupported export format {fmt!r}", "unsupported_format")
    if not os.path.exists(path):
        raise WorkerError(f"FreeCAD did not write {path}", "export_failed")
    return {
        "path": path,
        "format": fmt,
        "bytes": os.path.getsize(path),
        "objects": [o.Name for o in shapes],
    }


def m_parameters(params):
    doc = _doc(params.get("document"))
    entries = []
    for obj in doc.Objects:
        try:
            pairs = list(obj.ExpressionEngine)
        except Exception:
            continue
        for prop, expr in pairs:
            value = None
            try:
                value = _jsonable(getattr(obj, prop))
            except Exception:
                pass
            entries.append(
                {
                    "object": obj.Name,
                    "property": prop,
                    "expression": expr,
                    "value": value,
                    "reference": f"{obj.Name}.{prop}",
                }
            )
    sheets = []
    for obj in doc.Objects:
        if obj.TypeId != "Spreadsheet::Sheet":
            continue
        cells = {}
        try:
            for alias in obj.aliases:
                cells[alias] = _jsonable(obj.get(alias))
        except Exception:
            pass
        sheets.append({"name": obj.Name, "aliases": cells})
    return {"document": doc.Name, "expressions": entries, "spreadsheets": sheets}


def m_set_parameter(params):
    doc = _doc(params.get("document"))
    reference = params["reference"]
    expression = str(params["value"])
    if "." in reference:
        obj_name, prop = reference.split(".", 1)
        obj = doc.getObject(obj_name)
        if obj is None:
            raise WorkerError(f"object {obj_name!r} not found", "unknown_object")
        if prop not in obj.PropertiesList:
            raise WorkerError(f"{obj_name} has no property {prop!r}", "unknown_property")
        obj.setExpression(prop, expression)
    else:
        target = None
        for obj in doc.Objects:
            if obj.TypeId == "Spreadsheet::Sheet":
                try:
                    if reference in obj.aliases:
                        target = obj
                        break
                except Exception:
                    continue
        if target is None:
            raise WorkerError(
                f"no expression reference {reference!r}; use 'Object.Property' or a spreadsheet alias",
                "unknown_parameter",
            )
        target.set(reference, expression)
    doc.recompute()
    return {"document": doc.Name, "reference": reference, "value": expression, "recomputed": True}


def m_recompute(params):
    doc = _doc(params.get("document"))
    doc.recompute()
    return {"document": doc.Name, "recomputed": True, "touched": bool(doc.isTouched())}


def m_create_primitive(params):
    import Part

    requested_document = params.get("document")
    if requested_document:
        doc = _doc(requested_document)
    elif FreeCAD.ActiveDocument is not None:
        doc = FreeCAD.ActiveDocument
    else:
        doc = FreeCAD.newDocument("Untitled")
    kind = str(params.get("kind") or "").strip().lower()
    name = params.get("name") or kind.title()
    values = params.get("parameters") or {}
    if not isinstance(values, dict):
        raise WorkerError("parameters must be an object", "invalid_argument")

    def number(key, default=None, minimum=0.0):
        value = values.get(key, default)
        if value is None:
            raise WorkerError(f"missing parameter {key!r}", "invalid_argument")
        try:
            value = float(value)
        except (TypeError, ValueError) as exc:
            raise WorkerError(f"parameter {key!r} must be numeric", "invalid_argument") from exc
        if not math.isfinite(value) or value <= minimum:
            raise WorkerError(f"parameter {key!r} must be greater than {minimum}", "invalid_argument")
        return value

    if kind == "box":
        shape = Part.makeBox(number("length"), number("width"), number("height"))
    elif kind == "cylinder":
        shape = Part.makeCylinder(number("radius"), number("height"))
    elif kind == "sphere":
        shape = Part.makeSphere(number("radius"))
    elif kind == "cone":
        shape = Part.makeCone(number("radius1"), number("radius2"), number("height"))
    elif kind == "torus":
        shape = Part.makeTorus(number("radius1"), number("radius2"))
    else:
        raise WorkerError(
            f"unsupported primitive {kind!r}; expected box, cylinder, sphere, cone or torus",
            "unsupported_primitive",
        )
    obj = doc.addObject("Part::Feature", name)
    obj.Label = str(name)
    obj.Shape = shape
    doc.recompute()
    return {"document": doc.Name, "object": obj.Name, "label": obj.Label, "kind": kind}


def _object_with_shape(doc, name):
    obj = doc.getObject(name)
    if obj is None:
        raise WorkerError(f"object {name!r} not found", "unknown_object")
    shape = getattr(obj, "Shape", None)
    if shape is None or not _is_meaningful(shape):
        raise WorkerError(f"object {name!r} has no usable solid geometry", "invalid_shape")
    return obj, shape


def m_boolean(params):
    doc = _doc(params.get("document"))
    operation = str(params.get("operation") or "").strip().lower()
    first_name = params.get("first")
    second_name = params.get("second")
    if not first_name or not second_name:
        raise WorkerError("first and second object names are required", "invalid_argument")
    first, first_shape = _object_with_shape(doc, first_name)
    second, second_shape = _object_with_shape(doc, second_name)
    if first.Name == second.Name:
        raise WorkerError("boolean operands must be different objects", "invalid_argument")
    try:
        shape = {
            "fuse": first_shape.fuse,
            "cut": first_shape.cut,
            "common": first_shape.common,
            "intersection": first_shape.common,
        }[operation](second_shape)
    except KeyError as exc:
        raise WorkerError(
            f"unsupported boolean operation {operation!r}; expected fuse, cut or common",
            "unsupported_operation",
        ) from exc
    if shape.isNull():
        raise WorkerError("boolean operation produced a null shape", "invalid_shape")
    name = params.get("name") or f"{first.Name}_{operation}_{second.Name}"
    result = doc.addObject("Part::Feature", str(name))
    result.Label = str(name)
    result.Shape = shape
    doc.recompute()
    return {
        "document": doc.Name,
        "object": result.Name,
        "operation": operation,
        "inputs": [first.Name, second.Name],
        "volume_mm3": round(float(shape.Volume), 4),
    }


def m_extrude_sketch(params):
    import Part

    doc = _doc(params.get("document"))
    sketch_name = params.get("sketch")
    if not sketch_name:
        raise WorkerError("sketch is required", "invalid_argument")
    sketch = doc.getObject(sketch_name)
    if sketch is None:
        raise WorkerError(f"sketch {sketch_name!r} not found", "unknown_object")
    wires = list(getattr(sketch.Shape, "Wires", []) or [])
    if not wires:
        raise WorkerError("sketch contains no wire geometry", "invalid_shape")
    if len(wires) != 1 or not wires[0].isClosed():
        raise WorkerError("extrusion requires exactly one closed sketch wire", "invalid_shape")
    try:
        face = Part.Face(wires[0])
    except Exception as exc:
        raise WorkerError(f"sketch wire cannot form a face: {exc}", "invalid_shape") from exc
    direction = params.get("direction")
    if direction is None:
        try:
            height = float(params.get("height"))
        except (TypeError, ValueError) as exc:
            raise WorkerError("height must be numeric when direction is omitted", "invalid_argument") from exc
        direction = [0.0, 0.0, height]
    if not isinstance(direction, (list, tuple)) or len(direction) != 3:
        raise WorkerError("direction must be a three-item vector", "invalid_argument")
    try:
        vector = FreeCAD.Vector(*(float(value) for value in direction))
    except (TypeError, ValueError) as exc:
        raise WorkerError("direction values must be numeric", "invalid_argument") from exc
    if vector.Length <= 0 or not math.isfinite(vector.Length):
        raise WorkerError("extrusion direction must have positive length", "invalid_argument")
    name = str(params.get("name") or f"{sketch.Name}_Extrusion")
    result = doc.addObject("Part::Feature", name)
    result.Label = name
    result.Shape = face.extrude(vector)
    doc.recompute()
    return {
        "document": doc.Name,
        "object": result.Name,
        "source_sketch": sketch.Name,
        "direction_mm": [vector.x, vector.y, vector.z],
        "volume_mm3": round(float(result.Shape.Volume), 4),
    }


def m_edge_feature(params):
    doc = _doc(params.get("document"))
    object_name = params.get("object")
    operation = str(params.get("operation") or "").lower()
    if operation not in {"fillet", "chamfer"}:
        raise WorkerError("operation must be fillet or chamfer", "unsupported_operation")
    obj, shape = _object_with_shape(doc, object_name)
    try:
        size = float(params.get("size"))
    except (TypeError, ValueError) as exc:
        raise WorkerError("size must be numeric", "invalid_argument") from exc
    if not math.isfinite(size) or size <= 0:
        raise WorkerError("size must be positive and finite", "invalid_argument")
    edge_numbers = params.get("edges")
    if edge_numbers is None:
        edges = list(shape.Edges)
    else:
        if not isinstance(edge_numbers, list) or not edge_numbers:
            raise WorkerError("edges must be a non-empty list", "invalid_argument")
        try:
            edges = [shape.Edges[int(index) - 1] for index in edge_numbers]
        except (TypeError, ValueError, IndexError) as exc:
            raise WorkerError("edges must contain valid one-based edge indices", "invalid_argument") from exc
    try:
        if operation == "fillet":
            result_shape = shape.makeFillet(size, edges)
        else:
            result_shape = shape.makeChamfer(size, edges)
    except Exception as exc:
        raise WorkerError(f"{operation} failed: {exc}", "feature_failed") from exc
    if result_shape.isNull():
        raise WorkerError(f"{operation} produced a null shape", "feature_failed")
    name = str(params.get("name") or f"{obj.Name}_{operation.title()}")
    result = doc.addObject("Part::Feature", name)
    result.Label = name
    result.Shape = result_shape
    doc.recompute()
    return {
        "document": doc.Name,
        "object": result.Name,
        "source": obj.Name,
        "operation": operation,
        "size_mm": size,
        "volume_mm3": round(float(result_shape.Volume), 4),
    }


def _sketch_face(doc, sketch_name):
    sketch = doc.getObject(sketch_name)
    if sketch is None:
        raise WorkerError(f"sketch {sketch_name!r} not found", "unknown_object")
    wires = list(getattr(sketch.Shape, "Wires", []) or [])
    if len(wires) != 1 or not wires[0].isClosed():
        raise WorkerError("operation requires one closed sketch wire", "invalid_shape")
    try:
        import Part

        return sketch, Part.Face(wires[0])
    except Exception as exc:
        raise WorkerError(f"sketch cannot form a face: {exc}", "invalid_shape") from exc


def m_revolve_sketch(params):
    doc = _doc(params.get("document"))
    sketch, face = _sketch_face(doc, params.get("sketch"))
    try:
        angle = float(params.get("angle", 360.0))
        axis = FreeCAD.Vector(*(float(v) for v in params.get("axis", [0, 0, 1])))
    except (TypeError, ValueError) as exc:
        raise WorkerError("angle and axis must be numeric", "invalid_argument") from exc
    if not math.isfinite(angle) or angle == 0 or axis.Length == 0:
        raise WorkerError("angle must be non-zero and axis must be non-zero", "invalid_argument")
    result_shape = face.revolve(FreeCAD.Vector(0, 0, 0), axis, angle)
    name = str(params.get("name") or f"{sketch.Name}_Revolution")
    result = doc.addObject("Part::Feature", name)
    result.Label = name
    result.Shape = result_shape
    doc.recompute()
    return {"document": doc.Name, "object": result.Name, "source_sketch": sketch.Name, "angle_deg": angle}


def m_loft_sketches(params):
    import Part

    doc = _doc(params.get("document"))
    sketches = params.get("sketches") or []
    if not isinstance(sketches, list) or len(sketches) < 2:
        raise WorkerError("at least two sketches are required", "invalid_argument")
    wires = []
    for name in sketches:
        sketch = doc.getObject(name)
        if sketch is None:
            raise WorkerError(f"sketch {name!r} not found", "unknown_object")
        sketch_wires = list(getattr(sketch.Shape, "Wires", []) or [])
        if len(sketch_wires) != 1 or not sketch_wires[0].isClosed():
            raise WorkerError(f"sketch {name!r} must contain one closed wire", "invalid_shape")
        wires.append(sketch_wires[0])
    ruled = bool(params.get("ruled", False))
    try:
        shape = Part.makeLoft(wires, True, ruled)
    except Exception as exc:
        raise WorkerError(f"loft failed: {exc}", "feature_failed") from exc
    name = str(params.get("name") or "Loft")
    result = doc.addObject("Part::Feature", name)
    result.Label = name
    result.Shape = shape
    doc.recompute()
    return {
        "document": doc.Name,
        "object": result.Name,
        "sketches": sketches,
        "volume_mm3": round(float(shape.Volume), 4),
    }


def m_linear_pattern(params):
    import Part

    doc = _doc(params.get("document"))
    source_name = params.get("object")
    source, shape = _object_with_shape(doc, source_name)
    try:
        count = int(params.get("count"))
        vector = FreeCAD.Vector(*(float(v) for v in params.get("direction", [10, 0, 0])))
    except (TypeError, ValueError) as exc:
        raise WorkerError("count and direction must be numeric", "invalid_argument") from exc
    if count < 2 or count > 1000 or vector.Length == 0:
        raise WorkerError("count must be 2..1000 and direction must be non-zero", "invalid_argument")
    copies = []
    for index in range(count):
        copy = shape.copy()
        copy.translate(vector * index)
        copies.append(copy)
    result_shape = Part.makeCompound(copies)
    name = str(params.get("name") or f"{source.Name}_Pattern")
    result = doc.addObject("Part::Feature", name)
    result.Label = name
    result.Shape = result_shape
    doc.recompute()
    return {"document": doc.Name, "object": result.Name, "source": source.Name, "count": count}


def m_transform(params):
    doc = _doc(params.get("document"))
    object_name = params.get("object")
    if not object_name:
        raise WorkerError("object is required", "invalid_argument")
    obj = doc.getObject(object_name)
    if obj is None:
        raise WorkerError(f"object {object_name!r} not found", "unknown_object")
    values = params.get("translation") or {}
    rotation = params.get("rotation") or {}

    def finite_number(container, key, default=0.0):
        try:
            value = float(container.get(key, default))
        except (TypeError, ValueError) as exc:
            raise WorkerError(
                f"rotation/translation value {key!r} must be numeric", "invalid_argument"
            ) from exc
        if not math.isfinite(value):
            raise WorkerError(f"rotation/translation value {key!r} must be finite", "invalid_argument")
        return value

    base = FreeCAD.Vector(
        finite_number(values, "x"), finite_number(values, "y"), finite_number(values, "z")
    )
    axis = FreeCAD.Vector(
        finite_number(rotation, "axis_x"),
        finite_number(rotation, "axis_y"),
        finite_number(rotation, "axis_z", 1.0),
    )
    angle = finite_number(rotation, "angle")
    if axis.Length == 0 and angle != 0:
        raise WorkerError("rotation axis cannot be zero when angle is non-zero", "invalid_argument")
    if axis.Length == 0:
        axis = FreeCAD.Vector(0, 0, 1)
    obj.Placement = FreeCAD.Placement(base, FreeCAD.Rotation(axis, angle))
    doc.recompute()
    return {
        "document": doc.Name,
        "object": obj.Name,
        "translation_mm": {"x": base.x, "y": base.y, "z": base.z},
        "rotation": {"axis": _vec(axis), "angle_deg": angle},
    }


def m_interference(params):
    doc = _doc(params.get("document"))
    first_name = params.get("first")
    second_name = params.get("second")
    if not first_name or not second_name:
        raise WorkerError("first and second object names are required", "invalid_argument")
    first, first_shape = _object_with_shape(doc, first_name)
    second, second_shape = _object_with_shape(doc, second_name)
    common = first_shape.common(second_shape)
    overlap = float(common.Volume) if not common.isNull() else 0.0
    try:
        distance = float(first_shape.distToShape(second_shape)[0])
    except Exception:
        distance = None
    return {
        "document": doc.Name,
        "first": first.Name,
        "second": second.Name,
        "intersects": overlap > 1e-9,
        "overlap_volume_mm3": round(overlap, 6),
        "minimum_distance_mm": round(distance, 6) if distance is not None else None,
    }


def m_create_assembly(params):
    doc = _doc(params.get("document"))
    name = str(params.get("name") or "Assembly")
    assembly = doc.addObject("App::Part", name)
    assembly.Label = name
    doc.recompute()
    return {"document": doc.Name, "assembly": assembly.Name, "label": assembly.Label}


def m_add_component(params):
    doc = _doc(params.get("document"))
    assembly_name = params.get("assembly")
    component_name = params.get("component")
    if not assembly_name or not component_name:
        raise WorkerError("assembly and component are required", "invalid_argument")
    assembly = doc.getObject(assembly_name)
    component = doc.getObject(component_name)
    if assembly is None:
        raise WorkerError(f"assembly {assembly_name!r} not found", "unknown_object")
    if component is None:
        raise WorkerError(f"component {component_name!r} not found", "unknown_object")
    if assembly.TypeId != "App::Part":
        raise WorkerError(f"object {assembly_name!r} is not an assembly App::Part", "invalid_object")
    link_name = str(params.get("name") or f"{component.Name}_Link")
    link = doc.addObject("App::Link", link_name)
    link.Label = str(params.get("label") or link_name)
    link.LinkedObject = component
    assembly.addObject(link)
    doc.recompute()
    return {
        "document": doc.Name,
        "assembly": assembly.Name,
        "component": component.Name,
        "link": link.Name,
    }


def m_list_components(params):
    doc = _doc(params.get("document"))
    assembly_name = params.get("assembly")
    assembly = doc.getObject(assembly_name) if assembly_name else None
    if assembly is None:
        raise WorkerError(f"assembly {assembly_name!r} not found", "unknown_object")
    if assembly.TypeId != "App::Part":
        raise WorkerError(f"object {assembly_name!r} is not an assembly App::Part", "invalid_object")
    components = []
    for child in assembly.Group:
        components.append({
            "link": child.Name,
            "label": child.Label,
            "linked_object": getattr(getattr(child, "LinkedObject", None), "Name", None),
            "placement": {
                "base_mm": _vec(child.Placement.Base),
                "angle_deg": float(child.Placement.Rotation.Angle),
            },
        })
    return {"document": doc.Name, "assembly": assembly.Name, "components": components}


def m_assign_material(params):
    doc = _doc(params.get("document"))
    object_name = params.get("object")
    material = str(params.get("material") or "").strip()
    if not object_name or not material:
        raise WorkerError("object and material are required", "invalid_argument")
    obj = doc.getObject(object_name)
    if obj is None:
        raise WorkerError(f"object {object_name!r} not found", "unknown_object")
    try:
        density = float(params.get("density_kg_m3"))
    except (TypeError, ValueError) as exc:
        raise WorkerError("density_kg_m3 must be numeric", "invalid_argument") from exc
    if not math.isfinite(density) or density <= 0:
        raise WorkerError("density_kg_m3 must be positive and finite", "invalid_argument")
    if "MaterialName" not in obj.PropertiesList:
        obj.addProperty("App::PropertyString", "MaterialName", "Material")
    if "DensityKgM3" not in obj.PropertiesList:
        obj.addProperty("App::PropertyFloat", "DensityKgM3", "Material")
    obj.MaterialName = material
    obj.DensityKgM3 = density
    doc.recompute()
    return {"document": doc.Name, "object": obj.Name, "material": material, "density_kg_m3": density}


def m_physical_properties(params):
    doc = _doc(params.get("document"))
    shapes = list(_shapes(doc, params.get("objects")))
    if not shapes:
        raise WorkerError("no solid geometry found in the requested scope", "empty_selection")
    entries = []
    total_mass = 0.0
    for obj, shape in shapes:
        density = getattr(obj, "DensityKgM3", None)
        density = float(density) if density is not None else None
        mass = float(shape.Volume) * density / 1_000_000 if density else None
        if mass is not None:
            total_mass += mass
        entries.append({
            "object": obj.Name,
            "volume_mm3": round(float(shape.Volume), 4),
            "density_kg_m3": density,
            "mass_g": round(mass, 6) if mass is not None else None,
            "center_of_mass_mm": _vec(shape.CenterOfMass),
        })
    return {"document": doc.Name, "objects": entries, "total_mass_g": round(total_mass, 6)}


def m_bom(params):
    doc = _doc(params.get("document"))
    counts = {}
    for obj, shape in _shapes(doc, params.get("objects")):
        key = (obj.Label, obj.TypeId)
        entry = counts.setdefault(
            key, {"part": obj.Label, "type": obj.TypeId, "quantity": 0, "volume_mm3": 0.0}
        )
        entry["quantity"] += 1
        entry["volume_mm3"] += float(shape.Volume)
    parts = list(counts.values())
    for entry in parts:
        entry["volume_mm3"] = round(entry["volume_mm3"], 4)
    return {"document": doc.Name, "parts": parts, "unique_parts": len(parts)}


def m_create_drawing_page(params):
    doc = _doc(params.get("document"))
    page_name = str(params.get("name") or "DrawingPage")
    template_name = str(params.get("template") or "A4_Landscape_TD.svg")
    allowed_templates = {
        "A4_Landscape_TD.svg": "ISO/A4_Landscape_TD.svg",
        "A4_Landscape_blank.svg": "ISO/A4_Landscape_blank.svg",
        "A3_Landscape_ISO5457_advanced.svg": "ISO/A3_Landscape_ISO5457_advanced.svg",
        "Default_Template_A4_Landscape.svg": "Default_Template_A4_Landscape.svg",
    }
    relative_template = allowed_templates.get(template_name)
    if relative_template is None:
        raise WorkerError(f"unsupported drawing template {template_name!r}", "unsupported_template")
    sources = params.get("objects") or []
    if not isinstance(sources, list) or not sources:
        raise WorkerError("objects must be a non-empty list", "invalid_argument")
    page = doc.addObject("TechDraw::DrawPage", page_name)
    template = doc.addObject("TechDraw::DrawSVGTemplate", f"{page_name}_Template")
    template.Template = FreeCAD.getResourceDir() + "Mod/TechDraw/Templates/" + relative_template
    page.Template = template
    directions = params.get("directions") or [[0, 0, 1]] * len(sources)
    if len(directions) != len(sources):
        raise WorkerError("directions must match the number of objects", "invalid_argument")
    scale = float(params.get("scale") or 1.0)
    if not math.isfinite(scale) or scale <= 0:
        raise WorkerError("scale must be positive and finite", "invalid_argument")
    views = []
    for index, source_name in enumerate(sources):
        source = doc.getObject(source_name)
        if source is None:
            raise WorkerError(f"object {source_name!r} not found", "unknown_object")
        direction = directions[index]
        if not isinstance(direction, (list, tuple)) or len(direction) != 3:
            raise WorkerError(f"direction {index} must be a three-item vector", "invalid_argument")
        view = doc.addObject("TechDraw::DrawViewPart", f"{page_name}_View{index + 1}")
        view.Source = [source]
        view.Direction = FreeCAD.Vector(*(float(value) for value in direction))
        view.Scale = scale
        view.X = 100.0 + index * 100.0
        view.Y = 100.0
        page.addView(view)
        views.append(view.Name)
    doc.recompute()
    return {
        "document": doc.Name,
        "page": page.Name,
        "template": template.Template,
        "views": views,
        "rendering": "requires FreeCAD GUI; page object is headless-compatible",
    }


def _gui_required():
    if FreeCADGui is None or TechDrawGui is None:
        raise WorkerError("this operation requires the FreeCAD GUI worker", "gui_unavailable")


def m_gui_open(params):
    _gui_required()
    path = str(params.get("path") or "")
    if not path:
        raise WorkerError("path is required", "invalid_argument")
    doc = FreeCAD.openDocument(path)
    if params.get("name"):
        doc.Label = str(params["name"])
    FreeCADGui.activeDocument().activeView()
    FreeCADGui.updateGui()
    return {"document": doc.Name, "label": doc.Label, "gui": True}


def m_gui_activate_page(params):
    global GUI_ACTIVE_PAGE
    _gui_required()
    doc = _doc(params.get("document"))
    page_name = str(params.get("page") or "")
    page = doc.getObject(page_name)
    if page is None or page.TypeId != "TechDraw::DrawPage":
        raise WorkerError(f"TechDraw page {page_name!r} not found", "unknown_object")
    gui_doc = FreeCADGui.getDocument(doc.Name)
    if gui_doc is None:
        raise WorkerError(f"GUI document {doc.Name!r} is not open", "gui_unavailable")
    page.ViewObject.show()
    gui_doc.getObject(page.Name).show()
    FreeCADGui.activeDocument().activeView()
    FreeCADGui.updateGui()
    GUI_ACTIVE_PAGE = (doc.Name, page.Name)
    return {"document": doc.Name, "page": page.Name, "active": True}


def m_gui_update_view(params):
    _gui_required()
    doc = _doc(params.get("document"))
    view_name = str(params.get("view") or "")
    view = doc.getObject(view_name)
    if view is None or view.TypeId != "TechDraw::DrawViewPart":
        raise WorkerError(f"TechDraw view {view_name!r} not found", "unknown_object")
    if "scale" in params:
        scale = float(params["scale"])
        if not math.isfinite(scale) or scale <= 0:
            raise WorkerError("scale must be positive and finite", "invalid_argument")
        view.Scale = scale
    for key in ("x", "y"):
        if key in params:
            value = float(params[key])
            if not math.isfinite(value):
                raise WorkerError(f"{key} must be finite", "invalid_argument")
            setattr(view, key.upper(), value)
    if "direction" in params:
        direction = params["direction"]
        if not isinstance(direction, (list, tuple)) or len(direction) != 3:
            raise WorkerError("direction must be a three-item vector", "invalid_argument")
        view.Direction = FreeCAD.Vector(*(float(value) for value in direction))
    doc.recompute()
    FreeCADGui.updateGui()
    return {"document": doc.Name, "view": view.Name, "scale": float(view.Scale),
            "x": float(view.X), "y": float(view.Y)}


def m_gui_export_page(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page_name = str(params.get("page") or "")
    path = str(params.get("path") or "")
    page = doc.getObject(page_name)
    if page is None or page.TypeId != "TechDraw::DrawPage":
        raise WorkerError(f"TechDraw page {page_name!r} not found", "unknown_object")
    if not path:
        raise WorkerError("path is required", "invalid_argument")
    doc.recompute()
    page.ViewObject.show()
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".svg":
        TechDrawGui.exportPageAsSvg(page, path)
    elif suffix == ".pdf":
        TechDrawGui.exportPageAsPdf(page, path)
    elif suffix == ".dxf":
        exporter = getattr(TechDrawGui, "exportPageAsDXF", None)
        if exporter is not None:
            exporter(page, path)
        else:
            TechDrawGui.export([page], path)
    else:
        raise WorkerError("TechDraw GUI export supports .svg, .pdf, or .dxf", "invalid_argument")
    FreeCADGui.updateGui()
    if not os.path.isfile(path):
        raise WorkerError(f"TechDraw export did not create {path}", "export_failed")
    return {"document": doc.Name, "page": page.Name, "path": path,
            "bytes": os.path.getsize(path), "format": os.path.splitext(path)[1].lower().lstrip(".")}


def m_gui_print_page(params):
    """Render the page using the GUI print pipeline to a PDF file."""
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    path = str(params.get("path") or "")
    if not path.lower().endswith(".pdf"):
        raise WorkerError("GUI print output requires a .pdf path", "invalid_argument")
    doc.recompute()
    page.ViewObject.show()
    TechDrawGui.exportPageAsPdf(page, path)
    FreeCADGui.updateGui()
    if not os.path.isfile(path):
        raise WorkerError(f"GUI print did not create {path}", "export_failed")
    return {"document": doc.Name, "page": page.Name, "path": path,
            "bytes": os.path.getsize(path), "printed": True, "format": "pdf"}


def m_gui_capture_page(params):
    """Rasterise the actual TechDraw scene through Qt, not the 3D viewport."""
    _gui_required()
    if QtCore is None or QtGui is None:
        raise WorkerError("PySide Qt bindings are unavailable in the GUI worker", "gui_unavailable")
    doc = _doc(params.get("document"))
    page_name = str(params.get("page") or "")
    path = str(params.get("path") or "")
    page = doc.getObject(page_name)
    if page is None or page.TypeId != "TechDraw::DrawPage":
        raise WorkerError(f"TechDraw page {page_name!r} not found", "unknown_object")
    if not path.lower().endswith(".png"):
        raise WorkerError("TechDraw page preview requires a .png path", "invalid_argument")
    width = int(params.get("width") or 1600)
    height = int(params.get("height") or 1100)
    if width < 200 or height < 200 or width > 4096 or height > 4096:
        raise WorkerError("preview dimensions must be between 200 and 4096 pixels", "invalid_argument")
    doc.recompute()
    page.ViewObject.show()
    scene = TechDrawGui.getSceneForPage(page)
    if scene is None:
        raise WorkerError("TechDraw page scene is unavailable", "gui_unavailable")
    image = QtGui.QImage(width, height, QtGui.QImage.Format_ARGB32)
    image.fill(QtGui.QColor("white"))
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
        scene_rect = scene.sceneRect()
        if scene_rect.isEmpty():
            raise WorkerError("TechDraw page scene is empty", "export_failed")
        scene.render(painter, QtCore.QRectF(0, 0, width, height), scene_rect,
                    QtCore.Qt.KeepAspectRatio)
    finally:
        painter.end()
    if not image.save(path, "PNG"):
        raise WorkerError(f"could not save TechDraw preview {path}", "export_failed")
    FreeCADGui.updateGui()
    return {"document": doc.Name, "page": page.Name, "path": path,
            "bytes": os.path.getsize(path), "width": width, "height": height, "format": "png"}


def m_gui_close(params):
    global GUI_ACTIVE_PAGE
    _gui_required()
    doc = _doc(params.get("document"))
    name = doc.Name
    FreeCAD.closeDocument(name)
    FreeCADGui.updateGui()
    if GUI_ACTIVE_PAGE and GUI_ACTIVE_PAGE[0] == name:
        GUI_ACTIVE_PAGE = None
    return {"document": name, "closed": True}


def m_gui_status(params):
    _gui_required()
    view_methods = []
    if FreeCADGui.activeDocument() is not None:
        view_methods = [name for name in dir(FreeCADGui.activeDocument().activeView())
                        if not name.startswith("_")]
    return {"gui": True, "documents": list(FreeCAD.listDocuments()),
            "active_document": FreeCAD.ActiveDocument.Name if FreeCAD.ActiveDocument else None,
            "techdraw_gui_exports": [name for name in dir(TechDrawGui) if "export" in name.lower()],
            "techdraw_gui_pages": [name for name in dir(TechDrawGui) if "page" in name.lower()],
            "gui_methods": [name for name in dir(FreeCADGui) if not name.startswith("_")],
            "view_methods": view_methods}


def _gui_view(doc, three_d=False):
    _gui_required()
    gui_doc = FreeCADGui.getDocument(doc.Name)
    if gui_doc is None:
        raise WorkerError(f"GUI document {doc.Name!r} is not open", "gui_unavailable")
    view = gui_doc.activeView()
    if three_d:
        # Opening an FCStd with a saved TechDraw page can leave the page MDI view
        # active. Hide page MDI views and show a model object to switch back.
        for page in doc.Objects:
            if page.TypeId == "TechDraw::DrawPage":
                gui_doc.getObject(page.Name).hide()
        for obj in doc.Objects:
            if not obj.TypeId.startswith("TechDraw::") and hasattr(obj, "ViewObject"):
                gui_doc.getObject(obj.Name).show()
                break
        FreeCADGui.updateGui()
        view = gui_doc.activeView()
    return view


def _vector(value, name):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise WorkerError(f"{name} must be a three-item vector", "invalid_argument")
    try:
        vector = FreeCAD.Vector(*(float(item) for item in value))
    except (TypeError, ValueError) as exc:
        raise WorkerError(f"{name} must contain numbers", "invalid_argument") from exc
    if any(not math.isfinite(item) for item in (vector.x, vector.y, vector.z)):
        raise WorkerError(f"{name} must contain finite numbers", "invalid_argument")
    return vector


def _gui_result(doc, view):
    size = view.getSize()
    try:
        orientation = str(view.getCameraOrientation())
    except Exception:
        orientation = None
    return {
        "document": doc.Name,
        "type_id": view.getTypeId(),
        "camera_type": view.getCameraType(),
        "size": [int(size[0]), int(size[1])],
        "direction": _vec(view.getViewDirection()),
        "up": _vec(view.getUpDirection()),
        "orientation": orientation,
        "clipping": bool(view.hasClippingPlane()),
    }


def m_gui_capture_viewport(params):
    _gui_required()
    doc = _doc(params.get("document"))
    path = str(params.get("path") or "")
    if not path.lower().endswith(".png"):
        raise WorkerError("viewport capture requires a .png path", "invalid_argument")
    width = int(params.get("width") or 1600)
    height = int(params.get("height") or 1100)
    if not 200 <= width <= 4096 or not 200 <= height <= 4096:
        raise WorkerError("viewport dimensions must be between 200 and 4096 pixels", "invalid_argument")
    view = _gui_view(doc, three_d=True)
    standard = str(params.get("standard") or "").lower()
    actions = {
        "front": view.viewFront, "back": view.viewRear, "rear": view.viewRear,
        "left": view.viewLeft, "right": view.viewRight, "top": view.viewTop,
        "bottom": view.viewBottom, "isometric": view.viewAxonometric,
        "axonometric": view.viewAxonometric, "dimetric": view.viewDimetric,
        "trimetric": view.viewTrimetric,
    }
    if standard:
        action = actions.get(standard)
        if action is None:
            raise WorkerError(f"unsupported standard view {standard!r}", "invalid_argument")
        action()
    if params.get("fit", True):
        view.fitAll()
    view.redraw()
    FreeCADGui.updateGui()
    try:
        view.saveImage(path, width, height, "Current")
    except Exception as exc:
        raise WorkerError(f"viewport capture failed: {exc}", "export_failed") from exc
    if not os.path.isfile(path):
        raise WorkerError(f"viewport capture did not create {path}", "export_failed")
    return {"path": path, "bytes": os.path.getsize(path), "width": width, "height": height,
            "render": "OpenGL", **_gui_result(doc, view)}


def m_gui_camera(params):
    _gui_required()
    doc = _doc(params.get("document"))
    view = _gui_view(doc, three_d=True)
    standard = str(params.get("standard") or "").lower()
    actions = {
        "front": view.viewFront, "back": view.viewRear, "rear": view.viewRear,
        "left": view.viewLeft, "right": view.viewRight, "top": view.viewTop,
        "bottom": view.viewBottom, "isometric": view.viewAxonometric,
        "axonometric": view.viewAxonometric, "dimetric": view.viewDimetric,
        "trimetric": view.viewTrimetric, "default": view.viewDefaultOrientation,
    }
    if standard:
        action = actions.get(standard)
        if action is None:
            raise WorkerError(f"unsupported standard view {standard!r}", "invalid_argument")
        action()
    if "camera_type" in params:
        camera_type = str(params["camera_type"])
        if camera_type.lower() not in {"perspective", "orthographic"}:
            raise WorkerError("camera_type must be perspective or orthographic", "invalid_argument")
        view.setCameraType(camera_type.capitalize())
    if params.get("fit"):
        view.fitAll()
    for key, action in (("zoom_in", view.zoomIn), ("zoom_out", view.zoomOut)):
        count = int(params.get(key) or 0)
        if count < 0 or count > 20:
            raise WorkerError(f"{key} must be between 0 and 20", "invalid_argument")
        for _ in range(count):
            action()
    for key, action in (("rotate_left", view.viewRotateLeft), ("rotate_right", view.viewRotateRight)):
        count = int(params.get(key) or 0)
        if count < 0 or count > 36:
            raise WorkerError(f"{key} must be between 0 and 36", "invalid_argument")
        for _ in range(count):
            action()
    if params.get("pan") is not None:
        pan = _vector(params["pan"], "pan")
        camera = view.getCameraNode()
        raw_position = camera.position.getValue()
        try:
            coordinates = (float(raw_position[0]), float(raw_position[1]), float(raw_position[2]))
        except Exception:
            coordinates = tuple(float(value) for value in raw_position.getValue())
        camera.position.setValue(coordinates[0] + pan.x, coordinates[1] + pan.y, coordinates[2] + pan.z)
    if params.get("orientation") is not None:
        orientation = params["orientation"]
        if not isinstance(orientation, dict):
            raise WorkerError("orientation must be an axis-angle object", "invalid_argument")
        axis = _vector(orientation.get("axis"), "orientation.axis")
        angle = float(orientation.get("angle", 0.0))
        if not math.isfinite(angle):
            raise WorkerError("orientation.angle must be finite", "invalid_argument")
        view.setCameraOrientation(FreeCAD.Rotation(axis, angle))
    view.redraw()
    FreeCADGui.updateGui()
    return _gui_result(doc, view)


def m_gui_set_display(params):
    _gui_required()
    doc = _doc(params.get("document"))
    object_name = str(params.get("object") or "")
    obj = doc.getObject(object_name)
    if obj is None or not hasattr(obj, "ViewObject"):
        raise WorkerError(f"object {object_name!r} has no GUI view", "unknown_object")
    view = obj.ViewObject
    if "visible" in params:
        view.Visibility = bool(params["visible"])
    if "display_mode" in params:
        view.DisplayMode = str(params["display_mode"])
    if "transparency" in params:
        transparency = int(params["transparency"])
        if not 0 <= transparency <= 100:
            raise WorkerError("transparency must be between 0 and 100", "invalid_argument")
        view.Transparency = transparency
    for field in ("ShapeColor", "LineColor"):
        key = field[0].lower() + field[1:]
        if key in params:
            color = params[key]
            if not isinstance(color, (list, tuple)) or len(color) not in {3, 4}:
                raise WorkerError(f"{key} must be an RGB or RGBA vector", "invalid_argument")
            values = tuple(float(item) for item in color)
            if any(not 0 <= item <= 1 for item in values):
                raise WorkerError(f"{key} values must be between 0 and 1", "invalid_argument")
            setattr(view, field, values)
    if "line_width" in params:
        line_width = float(params["line_width"])
        if not 0 < line_width <= 20:
            raise WorkerError("line_width must be between 0 and 20", "invalid_argument")
        view.LineWidth = line_width
    if "selection_style" in params:
        view.SelectionStyle = str(params["selection_style"])
    FreeCADGui.updateGui()
    return {"document": doc.Name, "object": obj.Name, "visible": bool(view.Visibility),
            "display_mode": view.DisplayMode, "transparency": int(view.Transparency)}


def m_gui_selection(params):
    _gui_required()
    doc = _doc(params.get("document"))
    names = params.get("objects") or []
    if not isinstance(names, list):
        raise WorkerError("objects must be a list", "invalid_argument")
    selection = FreeCADGui.Selection
    if params.get("clear", True):
        selection.clearSelection()
    for name in names:
        obj = doc.getObject(str(name))
        if obj is None:
            raise WorkerError(f"object {name!r} not found", "unknown_object")
        selection.addSelection(doc.Name, obj.Name)
    FreeCADGui.updateGui()
    selected = [{"document": item.Object.Document.Name, "object": item.Object.Name,
                 "subelements": list(item.SubElementNames)} for item in selection.getSelectionEx()]
    return {"selected": selected, "highlighted": bool(params.get("highlight", False))}


def m_gui_clipping(params):
    _gui_required()
    doc = _doc(params.get("document"))
    view = _gui_view(doc)
    if "enabled" not in params:
        enabled = not view.hasClippingPlane()
    else:
        enabled = bool(params["enabled"])
    if enabled:
        origin = _vector(params.get("origin", [0, 0, 0]), "origin")
        normal = _vector(params.get("normal", [0, 0, 1]), "normal")
        if normal.Length == 0:
            raise WorkerError("normal cannot be zero", "invalid_argument")
        placement = FreeCAD.Placement(origin, FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), normal))
        view.toggleClippingPlane(1, False, True, placement)
    else:
        view.toggleClippingPlane(0)
    FreeCADGui.updateGui()
    return {"document": doc.Name, "enabled": bool(view.hasClippingPlane())}


def m_gui_workbench(params):
    _gui_required()
    name = params.get("name")
    if name:
        available = FreeCADGui.listWorkbenches()
        if name not in available:
            raise WorkerError(f"unknown workbench {name!r}", "unknown_workbench")
        FreeCADGui.activateWorkbench(str(name))
        FreeCADGui.updateGui()
    active = FreeCADGui.activeWorkbench()
    active_name = getattr(active, "name", None)
    if callable(active_name):
        active_name = active_name()
    return {"active": str(active_name or getattr(active, "__class__", type(active)).__name__),
            "available": sorted(FreeCADGui.listWorkbenches())}


def m_gui_diagnostics(params):
    _gui_required()
    doc = FreeCAD.ActiveDocument
    view = _gui_view(doc, three_d=True) if doc else None
    pages = []
    if doc:
        pages = [obj.Name for obj in doc.Objects if obj.TypeId == "TechDraw::DrawPage"]
    return {"gui": True, "active_document": doc.Name if doc else None,
            "active_page": {"document": GUI_ACTIVE_PAGE[0], "page": GUI_ACTIVE_PAGE[1]}
            if GUI_ACTIVE_PAGE else None,
            "active_page_candidates": pages,
            "active_workbench": m_gui_workbench({})["active"],
            "selection_count": len(FreeCADGui.Selection.getSelection()),
            "view": _gui_result(doc, view) if doc and view else None,
            "clipping": bool(view.hasClippingPlane()) if view else False,
            "qt": QtCore.qVersion() if QtCore else None}


def _techdraw_page(doc, name):
    page = doc.getObject(str(name or ""))
    if page is None or page.TypeId != "TechDraw::DrawPage":
        raise WorkerError(f"TechDraw page {name!r} not found", "unknown_object")
    return page


def _techdraw_position(obj, params):
    if "x" in params:
        obj.X = float(params["x"])
    if "y" in params:
        obj.Y = float(params["y"])
    if "scale" in params:
        scale = float(params["scale"])
        if not math.isfinite(scale) or scale <= 0:
            raise WorkerError("scale must be positive and finite", "invalid_argument")
        obj.Scale = scale
    if "rotation" in params:
        obj.Rotation = float(params["rotation"])


def m_gui_update_page(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    if "label" in params:
        page.Label = str(params["label"])
    if "scale" in params:
        scale = float(params["scale"])
        if not math.isfinite(scale) or scale <= 0:
            raise WorkerError("page scale must be positive and finite", "invalid_argument")
        page.Scale = scale
    if "keep_updated" in params:
        page.KeepUpdated = bool(params["keep_updated"])
    if "projection_type" in params:
        page.ProjectionType = str(params["projection_type"])
    template = page.Template
    if template is not None and params.get("editable_texts") is not None:
        texts = params["editable_texts"]
        if not isinstance(texts, dict):
            raise WorkerError("editable_texts must be an object", "invalid_argument")
        current = dict(template.EditableTexts)
        current.update({str(key): str(value) for key, value in texts.items()})
        template.EditableTexts = current
    doc.recompute()
    FreeCADGui.updateGui()
    return {"document": doc.Name, "page": page.Name, "label": page.Label,
            "scale": float(page.Scale), "template": template.Name if template else None,
            "editable_texts": dict(template.EditableTexts) if template else {}}


def m_gui_set_template(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    path = str(params.get("path") or "")
    if not path.lower().endswith(".svg"):
        raise WorkerError("TechDraw templates must be SVG files", "invalid_argument")
    template = page.Template
    if template is None:
        template = doc.addObject("TechDraw::DrawSVGTemplate", f"{page.Name}_Template")
        page.Template = template
    template.Template = path
    if params.get("editable_texts") is not None:
        texts = params["editable_texts"]
        if not isinstance(texts, dict):
            raise WorkerError("editable_texts must be an object", "invalid_argument")
        current = dict(template.EditableTexts)
        current.update({str(key): str(value) for key, value in texts.items()})
        template.EditableTexts = current
    doc.recompute()
    FreeCADGui.updateGui()
    return {"document": doc.Name, "page": page.Name, "template": template.Name,
            "path": template.Template, "editable_texts": dict(template.EditableTexts)}


def m_gui_add_annotation(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    name = str(params.get("name") or f"{page.Name}_Annotation")
    annotation = doc.addObject("TechDraw::DrawViewAnnotation", name)
    text = params.get("text", [])
    annotation.Text = [str(text)] if isinstance(text, str) else [str(item) for item in text]
    _techdraw_position(annotation, params)
    if params.get("text_size") is not None:
        annotation.TextSize = float(params["text_size"])
    if params.get("font") is not None:
        annotation.Font = str(params["font"])
    page.addView(annotation)
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": annotation.Name,
            "type": annotation.TypeId}


def m_gui_add_dimension(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    name = str(params.get("name") or f"{page.Name}_Dimension")
    dimension = doc.addObject("TechDraw::DrawViewDimension", name)
    refs = params.get("references2d") or []
    if not isinstance(refs, list) or not refs:
        raise WorkerError(
            "references2d must be a non-empty list of [view, subelement] pairs", "invalid_argument"
        )
    references = []
    for ref in refs:
        if not isinstance(ref, (list, tuple)) or len(ref) != 2:
            raise WorkerError("each references2d item must contain a view and subelement", "invalid_argument")
        source = doc.getObject(str(ref[0]))
        if source is None:
            raise WorkerError(f"view {ref[0]!r} not found", "unknown_object")
        references.append((source, str(ref[1])))
    dimension.References2D = references
    if params.get("format_spec") is not None:
        dimension.FormatSpec = str(params["format_spec"])
    if params.get("show_units") is not None:
        dimension.ShowUnits = bool(params["show_units"])
    _techdraw_position(dimension, params)
    page.addView(dimension)
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": dimension.Name,
            "type": dimension.TypeId, "references": len(references)}


def m_gui_add_balloon(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    source = doc.getObject(str(params.get("source_view") or ""))
    if source is None:
        raise WorkerError("source_view was not found", "unknown_object")
    name = str(params.get("name") or f"{page.Name}_Balloon")
    balloon = doc.addObject("TechDraw::DrawViewBalloon", name)
    balloon.SourceView = source
    if "text" in params:
        balloon.Text = str(params["text"])
    if params.get("bubble_shape") is not None:
        balloon.BubbleShape = str(params["bubble_shape"])
    _techdraw_position(balloon, params)
    page.addView(balloon)
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": balloon.Name,
            "type": balloon.TypeId}


def _techdraw_source(doc, name):
    source = doc.getObject(str(name or ""))
    if source is None or source.TypeId not in {"TechDraw::DrawViewPart", "TechDraw::DrawViewSection",
                                               "TechDraw::DrawViewDetail", "TechDraw::DrawProjGroupItem"}:
        raise WorkerError(f"TechDraw source view {name!r} not found", "unknown_object")
    return source


def m_gui_add_projection_group(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    source = doc.getObject(str(params.get("source_view") or ""))
    if source is None:
        raise WorkerError("source_view was not found", "unknown_object")
    name = str(params.get("name") or f"{page.Name}_ProjectionGroup")
    group = doc.addObject("TechDraw::DrawProjGroup", name)
    if hasattr(source, "Source") and source.TypeId.startswith("TechDraw::"):
        group.Source = [item[0] if isinstance(item, (tuple, list)) else item for item in source.Source]
    else:
        group.Source = [source]
    if params.get("projection_type") is not None:
        projection_type = str(params["projection_type"]).lower()
        projection_type = {"first angle": "First angle", "third angle": "Third angle",
                           "default": "Default"}.get(projection_type, str(params["projection_type"]))
        group.ProjectionType = projection_type
    else:
        group.ProjectionType = "Third angle"
    if params.get("scale") is not None:
        group.Scale = float(params["scale"])
    if params.get("spacing_x") is not None:
        group.spacingX = float(params["spacing_x"])
    if params.get("spacing_y") is not None:
        group.spacingY = float(params["spacing_y"])
    page.addView(group)
    projections = params.get("projections") or ["Front", "Left", "Top"]
    if not isinstance(projections, list) or not projections:
        raise WorkerError("projections must be a non-empty list", "invalid_argument")
    for projection in projections:
        group.addProjection(str(projection))
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": group.Name,
            "type": group.TypeId, "views": [view.Name for view in group.Views]}


def m_gui_add_section_view(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    base = _techdraw_source(doc, params.get("base_view"))
    name = str(params.get("name") or f"{page.Name}_Section")
    section = doc.addObject("TechDraw::DrawViewSection", name)
    section.Source = base.Source
    section.BaseView = base
    section.Direction = _vector(params.get("direction", [0, 1, 0]), "direction")
    section.SectionNormal = _vector(params.get("normal", [-1, 0, 0]), "normal")
    section.SectionOrigin = _vector(params.get("origin", [0, 0, 0]), "origin")
    if params.get("section_symbol") is not None:
        section.SectionSymbol = str(params["section_symbol"])
    if params.get("cut_surface_display") is not None:
        section.CutSurfaceDisplay = str(params["cut_surface_display"])
    _techdraw_position(section, params)
    page.addView(section)
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": section.Name,
            "type": section.TypeId}


def m_gui_add_detail_view(params):
    _gui_required()
    doc = _doc(params.get("document"))
    page = _techdraw_page(doc, params.get("page"))
    base = _techdraw_source(doc, params.get("base_view"))
    name = str(params.get("name") or f"{page.Name}_Detail")
    detail = doc.addObject("TechDraw::DrawViewDetail", name)
    detail.Source = base.Source
    detail.BaseView = base
    detail.AnchorPoint = _vector(params.get("anchor", [0, 0, 0]), "anchor")
    detail.Radius = float(params.get("radius", 10.0))
    if detail.Radius <= 0:
        raise WorkerError("radius must be positive", "invalid_argument")
    _techdraw_position(detail, params)
    page.addView(detail)
    doc.recompute()
    return {"document": doc.Name, "page": page.Name, "object": detail.Name,
            "type": detail.TypeId}


def m_gui_add_cosmetic(params):
    _gui_required()
    doc = _doc(params.get("document"))
    view = _techdraw_source(doc, params.get("view"))
    geometry = str(params.get("geometry") or "line").lower()
    points = params.get("points") or []
    if geometry in {"line", "vertex"} and len(points) != (2 if geometry == "line" else 1):
        raise WorkerError(f"{geometry} requires {2 if geometry == 'line' else 1} points", "invalid_argument")
    if geometry in {"circle", "arc"} and len(points) != 1:
        raise WorkerError(f"{geometry} requires one center point", "invalid_argument")
    vectors = [_vector(point, "points") for point in points]
    if geometry == "line":
        tag = view.makeCosmeticLine(vectors[0], vectors[1])
    elif geometry == "vertex":
        tag = view.makeCosmeticVertex(vectors[0])
    elif geometry == "circle":
        tag = view.makeCosmeticCircle(vectors[0], float(params.get("radius", 1.0)))
    elif geometry == "arc":
        tag = view.makeCosmeticCircleArc(vectors[0], float(params.get("radius", 1.0)),
                                         float(params.get("start_angle", 0.0)),
                                         float(params.get("end_angle", 360.0)))
    elif geometry == "centerline":
        subobjects = params.get("subobjects") or []
        mode = {"vertical": 0, "horizontal": 1, "aligned": 2}.get(
            str(params.get("mode", "vertical")).lower(), params.get("mode", 0))
        tag = view.makeCenterLine([str(item) for item in subobjects], int(mode))
    else:
        raise WorkerError("geometry must be line, vertex, circle, arc, or centerline", "invalid_argument")
    doc.recompute()
    return {"document": doc.Name, "view": view.Name, "geometry": geometry, "tag": str(tag)}


def m_manufacturing_report(params):
    doc = _doc(params.get("document"))
    shapes = list(_shapes(doc, params.get("objects")))
    if not shapes:
        raise WorkerError("no solid geometry found in the requested scope", "empty_selection")
    parts = []
    for obj, shape in shapes:
        box = shape.BoundBox
        parts.append({
            "object": obj.Name,
            "label": obj.Label,
            "type": obj.TypeId,
            "bbox_mm": [round(box.XLength, 4), round(box.YLength, 4), round(box.ZLength, 4)],
            "volume_mm3": round(float(shape.Volume), 4),
            "solids": len(shape.Solids),
            "material": getattr(obj, "MaterialName", None),
            "watertight_candidate": bool(shape.Solids) and not shape.isNull(),
        })
    return {
        "document": doc.Name,
        "parts": parts,
        "manufacturing_ready": all(p["watertight_candidate"] for p in parts),
    }


def m_prepare_simulation(params):
    doc = _doc(params.get("document"))
    loads = params.get("loads") or []
    if not isinstance(loads, list):
        raise WorkerError("loads must be a list", "invalid_argument")
    normalized = []
    for index, load in enumerate(loads):
        if not isinstance(load, dict) or not load.get("type"):
            raise WorkerError(f"load {index} must contain a type", "invalid_argument")
        entry = dict(load)
        for key in ("magnitude", "x", "y", "z"):
            if key in entry:
                try:
                    entry[key] = float(entry[key])
                except (TypeError, ValueError) as exc:
                    raise WorkerError(
                        f"load {index} value {key!r} must be numeric", "invalid_argument"
                    ) from exc
        normalized.append(entry)
    return {
        "document": doc.Name,
        "analysis_type": str(params.get("analysis_type") or "static_structural"),
        "bodies": [obj.Name for obj, _ in _shapes(doc, params.get("objects"))],
        "loads": normalized,
        "solver": "not_run",
        "note": "This prepares a solver-neutral analysis description; no FEM solver was run.",
    }


def m_fem_capabilities(params):
    import importlib.util
    import shutil

    return {
        "freecad_fem_module": importlib.util.find_spec("Fem") is not None,
        "objects_fem_module": importlib.util.find_spec("ObjectsFem") is not None,
        "calculix_tools": importlib.util.find_spec("femtools.ccxtools") is not None,
        "calculix_binary": shutil.which("ccx"),
        "gmsh_binary": shutil.which("gmsh"),
        "headless_solver_execution": bool(
            importlib.util.find_spec("femtools.ccxtools") and shutil.which("ccx")
        ),
    }


def m_run_simulation(params):
    """Run a guarded, solver-neutral static analysis using Gmsh and CalculiX."""
    doc = _doc(params.get("document"))
    _, shape = _object_with_shape(doc, params.get("object"))
    output = params.get("output")
    if not output:
        raise WorkerError("output JSON path is required", "invalid_argument")
    try:
        mesh_size = float(params.get("mesh_size", 5.0))
        force = float(params.get("force", 1000.0))
        youngs = float(params.get("youngs_modulus", 210000.0))
        poisson = float(params.get("poisson_ratio", 0.3))
        density = float(params.get("density_g_mm3", 7.8e-9))
    except (TypeError, ValueError) as exc:
        raise WorkerError("simulation numeric parameters must be valid", "invalid_argument") from exc
    if not all(math.isfinite(v) for v in (mesh_size, force, youngs, poisson, density)):
        raise WorkerError("simulation numeric parameters must be finite", "invalid_argument")
    if mesh_size <= 0 or youngs <= 0 or density <= 0 or not 0 <= poisson < 0.5:
        raise WorkerError("invalid mesh, material, or Poisson parameters", "invalid_argument")
    axis = str(params.get("axis") or "x").lower()
    axis_index = {"x": 0, "y": 1, "z": 2}.get(axis)
    if axis_index is None:
        raise WorkerError("axis must be x, y, or z", "invalid_argument")
    gmsh = shutil.which("gmsh")
    ccx = shutil.which("ccx")
    if not gmsh or not ccx:
        raise WorkerError("Gmsh and CalculiX are required for headless simulation", "solver_unavailable")

    parent = os.path.dirname(os.path.abspath(output)) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="freecad-fem-", dir=parent)
    brep = os.path.join(workdir, "geometry.brep")
    geo = os.path.join(workdir, "geometry.geo")
    raw_inp = os.path.join(workdir, "mesh_raw.inp")
    job_inp = os.path.join(workdir, "analysis.inp")
    shape.exportBrep(brep)
    with open(geo, "w", encoding="utf-8") as handle:
        handle.write(
            f'Merge "{brep}";\n'
            f"Mesh.CharacteristicLengthMax = {mesh_size:g};\n"
            "Mesh.SaveAll = 0;\n"
        )
    mesh_run = subprocess.run(
        [gmsh, geo, "-3", "-format", "inp", "-o", raw_inp],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if mesh_run.returncode != 0 or not os.path.exists(raw_inp):
        raise WorkerError(
            f"Gmsh failed with exit code {mesh_run.returncode}: {mesh_run.stderr[-2000:]}",
            "mesh_failed",
        )
    lines = open(raw_inp, encoding="utf-8").read().splitlines()
    nodes = []
    elements = []
    mode = None
    for line in lines:
        stripped = line.strip()
        if stripped.upper() == "*NODE":
            mode = "nodes"
            continue
        if stripped.upper().startswith("*ELEMENT, TYPE=C3D4"):
            mode = "elements"
            continue
        if stripped.startswith("*"):
            mode = None
            continue
        if mode == "nodes" and stripped:
            nodes.append(stripped)
        elif mode == "elements" and stripped:
            elements.append(stripped)
    if not nodes or not elements:
        raise WorkerError("Gmsh produced no usable tetrahedral volume mesh", "mesh_failed")
    coordinates = {}
    for line in nodes:
        fields = [field.strip() for field in line.split(",")]
        coordinates[int(fields[0])] = tuple(float(value) for value in fields[1:4])
    values = [point[axis_index] for point in coordinates.values()]
    lower, upper = min(values), max(values)
    fixed = [node for node, point in coordinates.items() if abs(point[axis_index] - lower) < 1e-7]
    loaded = [node for node, point in coordinates.items() if abs(point[axis_index] - upper) < 1e-7]
    if not fixed or not loaded:
        raise WorkerError("could not derive fixed and loaded node sets", "mesh_failed")

    def write_set(handle, name, values_to_write):
        handle.write(f"*NSET,NSET={name}\n")
        for start in range(0, len(values_to_write), 16):
            handle.write(",".join(str(value) for value in values_to_write[start : start + 16]) + "\n")

    with open(job_inp, "w", encoding="utf-8") as handle:
        handle.write(
            "*HEADING\nheadless FreeCAD MCP static analysis\n*NODE\n"
            + "\n".join(nodes)
            + "\n*ELEMENT,TYPE=C3D4,ELSET=Volume1\n"
            + "\n".join(elements)
            + "\n"
        )
        write_set(handle, "FIXED", fixed)
        write_set(handle, "LOAD", loaded)
        handle.write(
            "*MATERIAL,NAME=MAT\n*ELASTIC\n"
            f"{youngs:g},{poisson:g}\n*DENSITY\n{density:g}\n"
            "*SOLID SECTION,ELSET=Volume1,MATERIAL=MAT\n\n"
            "*STEP\n*STATIC\n*BOUNDARY\nFIXED,1,3\n*CLOAD\n"
            f"LOAD,{axis_index + 1},{force:g}\n*NODE FILE\nU\n*EL FILE\nS\n*END STEP\n"
        )
    run = subprocess.run(
        [ccx, "analysis"], cwd=workdir, capture_output=True, text=True, timeout=180, check=False
    )
    if run.returncode != 0:
        raise WorkerError(
            f"CalculiX failed with exit code {run.returncode}: {run.stdout[-3000:]}",
            "solver_failed",
        )
    frd_path = os.path.join(workdir, "analysis.frd")
    max_displacement = 0.0
    max_von_mises = 0.0
    if os.path.exists(frd_path):
        section = None
        for line in open(frd_path, encoding="utf-8", errors="replace"):
            if "-4  DISP" in line:
                section = "disp"
                continue
            if "-4  STRESS" in line:
                section = "stress"
                continue
            if line.strip().startswith("-3"):
                section = None
                continue
            if section not in {"disp", "stress"} or not line.strip().startswith("-1"):
                continue
            values = [float(value) for value in re.findall(r"[-+]?\d+\.\d+E[-+]?\d+", line)]
            if section == "disp" and len(values) >= 3:
                displacement = math.sqrt(sum(value * value for value in values[-3:]))
                max_displacement = max(max_displacement, displacement)
            elif section == "stress" and len(values) >= 6:
                sxx, syy, szz, sxy, syz, szx = values[-6:]
                mises = math.sqrt(
                    0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
                    + 3.0 * (sxy**2 + syz**2 + szx**2)
                )
                max_von_mises = max(max_von_mises, mises)
    artifacts = {
        "input": job_inp,
        "mesh_input": raw_inp,
        "frd": os.path.join(workdir, "analysis.frd"),
        "dat": os.path.join(workdir, "analysis.dat"),
        "sta": os.path.join(workdir, "analysis.sta"),
    }
    result = {
        "document": doc.Name,
        "object": params.get("object"),
        "solver": "CalculiX",
        "status": "completed",
        "mesh_nodes": len(nodes),
        "mesh_tetrahedra": len(elements),
        "fixed_nodes": len(fixed),
        "loaded_nodes": len(loaded),
        "max_displacement_mm": round(max_displacement, 9),
        "max_von_mises": round(max_von_mises, 6),
        "force": force,
        "axis": axis,
        "artifacts": {key: path for key, path in artifacts.items() if os.path.exists(path)},
        "solver_output": run.stdout[-3000:],
    }
    with open(output, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
    return result


def m_validate(params):
    doc = _doc(params.get("document"))
    doc.recompute()
    issues = []
    checked = 0
    for obj in doc.Objects:
        shape = getattr(obj, "Shape", None)
        if shape is None or obj.TypeId in CONTAINER_TYPES:
            continue
        if shape.isNull():
            continue
        checked += 1
        entry = {"object": obj.Name, "label": obj.Label, "type": obj.TypeId, "valid": True}
        try:
            if not _is_meaningful(shape):
                entry["valid"] = False
                entry["issues"] = ["shape has no finite solid or face geometry"]
            else:
                errors = shape.check()
                if errors:
                    entry["valid"] = False
                    entry["issues"] = [str(error) for error in errors]
        except Exception as exc:
            entry["valid"] = False
            entry["issues"] = [f"validation failed: {exc}"]
        if not entry["valid"]:
            issues.append(entry)
    return {
        "document": doc.Name,
        "valid": not issues,
        "checked_objects": checked,
        "issues": issues,
    }


def m_execute(params):
    # A snippet may create its own document, so no document is required here.
    try:
        doc = _doc(params.get("document"))
    except WorkerError:
        doc = None
    code = params["code"]
    buffer = io.StringIO()
    namespace = {
        "__name__": "__freecad_mcp__",
        "FreeCAD": FreeCAD,
        "App": FreeCAD,
        "doc": doc,
        "Gui": None,
    }
    old_stdout = sys.stdout
    result = None
    try:
        sys.stdout = buffer
        exec(compile(code, "<freecad-mcp>", "exec"), namespace)
        result = namespace.get("result")
    finally:
        sys.stdout = old_stdout
    output = buffer.getvalue()
    active = namespace.get("doc") or FreeCAD.ActiveDocument
    return {
        "document": active.Name if active is not None else None,
        "stdout": output[-8000:],
        "result": _jsonable(result) if result is not None else None,
        "names": sorted(
            k for k in namespace
            if not k.startswith("__") and k not in {"FreeCAD", "App", "doc", "Gui"}
        ),
    }


def m_undo(params):
    doc = _doc(params.get("document"))
    if not doc.UndoMode:
        raise WorkerError("undo is disabled for this document", "undo_disabled")
    doc.undo()
    return {"document": doc.Name, "undone": True}


def m_redo(params):
    doc = _doc(params.get("document"))
    doc.redo()
    return {"document": doc.Name, "redone": True}


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
VIEWS = {
    "iso": (26.0, -55.0),
    "front": (0.0, -90.0),
    "back": (0.0, 90.0),
    "left": (0.0, 180.0),
    "right": (0.0, 0.0),
    "top": (89.9, -90.0),
    "bottom": (-89.9, -90.0),
}


def _tessellate(shapes, deviation):
    verts = []
    tris = []
    for _, shape in shapes:
        try:
            points, facets = shape.tessellate(deviation)
        except Exception:
            continue
        offset = len(verts)
        verts.extend((p.x, p.y, p.z) for p in points)
        tris.extend([offset + i for i in facet] for facet in facets)
    return verts, tris


def _project(verts, elev_deg, azim_deg):
    ce = math.cos(math.radians(elev_deg))
    se = math.sin(math.radians(elev_deg))
    ca = math.cos(math.radians(azim_deg))
    sa = math.sin(math.radians(azim_deg))
    out = []
    for x, y, z in verts:
        rx = x * ca - y * sa
        ry = x * sa + y * ca
        sy = ry * ce - z * se
        depth = ry * se + z * ce
        out.append((rx, sy, depth))
    return out


def _shade(normal, light=(0.35, -0.55, 0.75)):
    nx, ny, nz = normal
    ln = math.sqrt(sum(c * c for c in light)) or 1.0
    nn = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    dot = (nx * light[0] + ny * light[1] + nz * light[2]) / (ln * nn)
    # Two-sided lighting: inward-facing triangles stay readable instead of black.
    factor = 0.58 + 0.42 * abs(dot)
    base = (0.55, 0.68, 0.82)
    return tuple(min(1.0, c * factor) for c in base)


def _scene(shapes, elev, azim, max_triangles):
    verts, tris = _tessellate(shapes, _deviation_for(shapes))
    if not tris:
        raise WorkerError("nothing to render", "empty_selection")
    if len(tris) > max_triangles:
        step = max(1, len(tris) // max_triangles)
        tris = tris[::step]
    projected = _project(verts, elev, azim)

    # Average adjacent face normals into vertex normals: the surface is smooth even
    # though every triangle is still filled flat, which removes the faceted look.
    acc = [[0.0, 0.0, 0.0] for _ in projected]
    for tri in tris:
        pa, pb, pc = projected[tri[0]], projected[tri[1]], projected[tri[2]]
        ux, uy, uz = pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]
        vx, vy, vz = pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        for index in tri:
            acc[index][0] += nx
            acc[index][1] += ny
            acc[index][2] += nz
    vertex_normals = [tuple(slot) for slot in acc]

    def build(cull: bool):
        out = []
        for tri in tris:
            a, b, c = projected[tri[0]], projected[tri[1]], projected[tri[2]]
            ux, uy = b[0] - a[0], b[1] - a[1]
            vx, vy = c[0] - a[0], c[1] - a[1]
            if cull and (ux * vy - uy * vx) <= 0:
                # faces away from the camera
                continue
            na, nb, nc = vertex_normals[tri[0]], vertex_normals[tri[1]], vertex_normals[tri[2]]
            normal = (na[0] + nb[0] + nc[0], na[1] + nb[1] + nc[1], na[2] + nb[2] + nc[2])
            # Farthest vertex, not the centroid: long tessellation slivers would
            # otherwise be drawn in front of surfaces they belong to.
            depth = max(a[2], b[2], c[2])
            out.append((depth, [(p[0], p[1]) for p in (a, b, c)], _shade(normal)))
        return out

    polys = build(cull=True)
    if len(polys) < max(8, len(tris) // 20):
        # Winding is reversed (common for imported mesh data); render both sides.
        polys = build(cull=False)
    polys.sort(key=lambda item: item[0])
    return polys


def _deviation_for(shapes):
    """Chord tolerance for tessellation.

    size/220 produced visibly faceted curved faces. A part of a few hundred
    millimetres needs about size/400, never below 20 µm.
    """
    box = _bbox_of(shapes)
    if box is None:
        return 0.2
    size = max(box.XLength, box.YLength, box.ZLength, 1.0)
    # ~0.01 mm chord on a 250 mm part is what makes 30 mm radii look round; coarser
    # values stay visibly polygonal at print size.
    return min(max(size / 20000.0, 0.005), 0.05)


def _rasterize_png(verts, tris, elev, azim, path, width, height, note, background=(0.96, 0.97, 0.98)):
    """Z-buffered software rasteriser with Gouraud shading.

    Matplotlib's painter algorithm fills whole triangles in one flat colour and sorts
    them back to front. On real assemblies that produces z-fighting slivers and a
    faceted look. A per-pixel depth buffer plus interpolated vertex intensity is the
    only way to get a clean image without a GPU or an OpenGL context.
    """
    try:
        import matplotlib
        import numpy as np

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:  # pragma: no cover
        raise WorkerError(
            "PNG rendering needs numpy and matplotlib inside FreeCAD's Python. "
            f"Use a .svg target instead. ({exc})",
            "renderer_unavailable",
        ) from exc

    projected = np.array(_project(verts, elev, azim), dtype=float)
    tri = np.array(tris, dtype=int)
    if len(tri) == 0:
        raise WorkerError("nothing to render", "empty_selection")

    # Face normals for culling, vertex normals for smooth shading.
    pa = projected[tri[:, 0]]
    pb = projected[tri[:, 1]]
    pc = projected[tri[:, 2]]
    u = pb - pa
    v = pc - pa
    area = u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]
    keep = area > 0
    if keep.sum() < max(8, len(tri) // 20):
        keep = np.ones(len(tri), dtype=bool)  # reversed winding
    tri = tri[keep]

    vertex_normal = np.zeros_like(projected)
    fn = np.cross(pb - pa, pc - pa)
    for k in range(3):
        np.add.at(vertex_normal, tri[:, k], fn[keep] if len(fn) == len(keep) else fn)
    lengths = np.linalg.norm(vertex_normal, axis=1)
    lengths[lengths == 0] = 1.0
    vertex_normal /= lengths[:, None]

    light = np.array([0.35, -0.55, 0.75])
    light = light / np.linalg.norm(light)
    intensity = 0.55 + 0.45 * np.abs(vertex_normal @ light)

    scale = 2  # supersampling; without it the silhouettes alias into visible stair steps
    w, h = width * scale, height * scale
    xs, ys = projected[:, 0], projected[:, 1]
    minx, maxx, miny, maxy = xs.min(), xs.max(), ys.min(), ys.max()
    span = max(maxx - minx, maxy - miny, 1e-6)
    pad = 0.06 * span
    sx = (w - 1) / (span + 2 * pad)
    sy = (h - 1) / (span + 2 * pad)

    def to_px(idx):
        x = (projected[idx, 0] - (minx - pad)) * sx
        y = (maxy + pad - projected[idx, 1]) * sy
        z = projected[idx, 2]
        return x, y, z

    zbuf = np.full((h, w), -np.inf)
    img = np.empty((h, w, 3), dtype=float)
    img[:] = background
    base = np.array([0.55, 0.68, 0.82])

    order = np.argsort(projected[tri].mean(axis=1)[:, 2])  # far to near
    for k in order:
        t = tri[k]
        x0, x1, x2 = to_px(t[0])[0], to_px(t[1])[0], to_px(t[2])[0]
        y0, y1, y2 = to_px(t[0])[1], to_px(t[1])[1], to_px(t[2])[1]
        z0, z1, z2 = to_px(t[0])[2], to_px(t[1])[2], to_px(t[2])[2]
        xmin, xmax = int(max(0, np.floor(min(x0, x1, x2)))), int(min(w - 1, np.ceil(max(x0, x1, x2))))
        ymin, ymax = int(max(0, np.floor(min(y0, y1, y2)))), int(min(h - 1, np.ceil(max(y0, y1, y2))))
        if xmax < xmin or ymax < ymin:
            continue
        denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(denom) < 1e-12:
            continue
        gx, gy = np.meshgrid(np.arange(xmin, xmax + 1) + 0.5, np.arange(ymin, ymax + 1) + 0.5)
        l0 = ((y1 - y2) * (gx - x2) + (x2 - x1) * (gy - y2)) / denom
        l1 = ((y2 - y0) * (gx - x2) + (x0 - x2) * (gy - y2)) / denom
        l2 = 1.0 - l0 - l1
        inside = (l0 >= -1e-9) & (l1 >= -1e-9) & (l2 >= -1e-9)
        if not inside.any():
            continue
        z = l0 * z0 + l1 * z1 + l2 * z2
        sub_z = zbuf[ymin:ymax + 1, xmin:xmax + 1]
        mask = inside & (z > sub_z)
        if not mask.any():
            continue
        shade = l0 * intensity[t[0]] + l1 * intensity[t[1]] + l2 * intensity[t[2]]
        colour = np.clip(base[None, None, :] * shade[:, :, None], 0, 1)
        sub = img[ymin:ymax + 1, xmin:xmax + 1]
        sub[mask] = colour[mask]
        sub_z[mask] = z[mask]

    if scale > 1:
        img = img.reshape(h // scale, scale, w // scale, scale, 3).mean(axis=(1, 3))

    fig = plt.figure(figsize=(width / 100.0, height / 100.0), dpi=100)
    ax = fig.add_axes((0, 0, 1, 1))
    ax.imshow(img, interpolation="bilinear")
    ax.axis("off")
    fig.patch.set_facecolor(tuple(background))
    if note:
        ax.text(0.5, 0.02, note, transform=ax.transAxes, ha="center", va="bottom",
                fontsize=7, color="#5a6672")
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def _write_png(polys, path, width, height, note):
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.collections import PolyCollection
    except Exception as exc:  # pragma: no cover - depends on the FreeCAD build
        raise WorkerError(
            "PNG rendering needs matplotlib inside FreeCAD's Python. "
            "Use a .svg target instead, or install matplotlib for the FreeCAD interpreter. "
            f"({exc})",
            "renderer_unavailable",
        ) from exc

    xs = [p[0] for _, poly, _ in polys for p in poly]
    ys = [p[1] for _, poly, _ in polys for p in poly]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    spanx = max(maxx - minx, 1e-6)
    spany = max(maxy - miny, 1e-6)
    pad = 0.06 * max(spanx, spany)

    fig = plt.figure(figsize=(width / 100.0, height / 100.0), dpi=100)
    ax = fig.add_axes((0, 0, 1, 1))
    collection = PolyCollection(
        [poly for _, poly, _ in polys],
        facecolors=[colour for _, _, colour in polys],
        edgecolors="none",
        linewidths=0,
        antialiaseds=True,
    )
    ax.add_collection(collection)
    ax.set_xlim(minx - pad, maxx + pad)
    ax.set_ylim(miny - pad, maxy + pad)
    ax.set_aspect("equal")
    ax.axis("off")
    fig.patch.set_facecolor("#f4f6f8")
    if note:
        fig.text(0.5, 0.02, note, ha="center", va="bottom", fontsize=7, color="#5a6672")
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def _write_svg(polys, path, width, height, note):
    xs = [p[0] for _, poly, _ in polys for p in poly]
    ys = [p[1] for _, poly, _ in polys for p in poly]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    span = max(maxx - minx, maxy - miny, 1e-6)
    pad = 0.05 * span
    scale = min((width - 2 * pad) / span, (height - 2 * pad) / span)

    def tx(x):
        return (x - minx) * scale + (width - (maxx - minx) * scale) / 2

    def ty(y):
        return height - ((y - miny) * scale + (height - (maxy - miny) * scale) / 2)

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#f4f6f8"/>',
    ]
    for _, poly, colour in polys:
        points = " ".join(f"{tx(x):.2f},{ty(y):.2f}" for x, y in poly)
        fill = "#{:02x}{:02x}{:02x}".format(*(int(c * 255) for c in colour))
        lines.append(
            f'<polygon points="{points}" fill="{fill}" stroke="#1f2b36" '
            'stroke-opacity="0.25" stroke-width="0.25"/>'
        )
    if note:
        lines.append(
            f'<text x="{width/2:.0f}" y="{height-6}" font-family="sans-serif" font-size="8" '
            f'fill="#5a6672" text-anchor="middle">{note}</text>'
        )
    lines.append("</svg>")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def m_screenshot(params):
    doc = _doc(params.get("document"))
    path = params["path"]
    width = int(params.get("width") or 1200)
    height = int(params.get("height") or 800)
    view = (params.get("view") or "iso").lower()
    if view not in VIEWS:
        raise WorkerError(
            f"unknown view {view!r}; expected one of: {', '.join(sorted(VIEWS))}", "unknown_view"
        )
    shapes = list(_shapes(doc, params.get("objects")))
    if not shapes:
        raise WorkerError("no geometry to render", "empty_selection")
    elev, azim = VIEWS[view]
    if params.get("elevation") is not None:
        elev = float(params["elevation"])
    if params.get("azimuth") is not None:
        azim = float(params["azimuth"])
    max_tris = int(params.get("max_triangles") or 400000)
    box = _bbox_of(shapes)
    note = ""
    if box is not None:
        note = (
            f"{box.XLength:.1f} x {box.YLength:.1f} x {box.ZLength:.1f} mm  |  "
            f"view {view}  |  FreeCAD {'.'.join(str(v) for v in FreeCAD.Version()[:3])}"
        )
    if path.lower().endswith(".svg"):
        polys = _scene(shapes, elev, azim, max_tris)
        _write_svg(polys, path, width, height, note)
        tri_count = len(polys)
    else:
        deviation = _deviation_for(shapes)
        verts, tris = _tessellate(shapes, deviation)
        # Coarsen step by step until the triangle budget fits; subsampling would
        # punch holes into the mesh, so the tolerance is what gets relaxed.
        for _ in range(8):
            if len(tris) <= max_tris:
                break
            deviation *= 1.5
            verts, tris = _tessellate(shapes, deviation)
        _rasterize_png(verts, tris, elev, azim, path, width, height, note)
        tri_count = len(tris)
    return {
        "path": path,
        "bytes": os.path.getsize(path),
        "triangles": tri_count,
        "view": view,
        "size": [width, height],
        "note": note,
    }


# --------------------------------------------------------------------------- #
# dispatch + main loop
# --------------------------------------------------------------------------- #
METHODS = {
    "ping": m_ping,
    "info": m_info,
    "create_document": m_create_document,
    "create_sketch": m_create_sketch,
    "open": m_open,
    "list_documents": m_list_documents,
    "close": m_close,
    "save": m_save,
    "snapshot": m_snapshot,
    "transaction": m_transaction,
    "inspect": m_inspect,
    "measure": m_measure,
    "bounding_box": m_bounding_box,
    "export": m_export,
    "parameters": m_parameters,
    "set_parameter": m_set_parameter,
    "recompute": m_recompute,
    "create_primitive": m_create_primitive,
    "boolean": m_boolean,
    "extrude_sketch": m_extrude_sketch,
    "edge_feature": m_edge_feature,
    "revolve_sketch": m_revolve_sketch,
    "loft_sketches": m_loft_sketches,
    "linear_pattern": m_linear_pattern,
    "transform": m_transform,
    "interference": m_interference,
    "create_assembly": m_create_assembly,
    "add_component": m_add_component,
    "list_components": m_list_components,
    "assign_material": m_assign_material,
    "physical_properties": m_physical_properties,
    "bom": m_bom,
    "create_drawing_page": m_create_drawing_page,
    "gui_open": m_gui_open,
    "gui_activate_page": m_gui_activate_page,
    "gui_update_view": m_gui_update_view,
    "gui_export_page": m_gui_export_page,
    "gui_print_page": m_gui_print_page,
    "gui_capture_page": m_gui_capture_page,
    "gui_capture_viewport": m_gui_capture_viewport,
    "gui_camera": m_gui_camera,
    "gui_set_display": m_gui_set_display,
    "gui_selection": m_gui_selection,
    "gui_clipping": m_gui_clipping,
    "gui_workbench": m_gui_workbench,
    "gui_diagnostics": m_gui_diagnostics,
    "gui_update_page": m_gui_update_page,
    "gui_set_template": m_gui_set_template,
    "gui_add_annotation": m_gui_add_annotation,
    "gui_add_dimension": m_gui_add_dimension,
    "gui_add_balloon": m_gui_add_balloon,
    "gui_add_projection_group": m_gui_add_projection_group,
    "gui_add_section_view": m_gui_add_section_view,
    "gui_add_detail_view": m_gui_add_detail_view,
    "gui_add_cosmetic": m_gui_add_cosmetic,
    "gui_close": m_gui_close,
    "gui_status": m_gui_status,
    "manufacturing_report": m_manufacturing_report,
    "prepare_simulation": m_prepare_simulation,
    "fem_capabilities": m_fem_capabilities,
    "run_simulation": m_run_simulation,
    "validate": m_validate,
    "execute": m_execute,
    "undo": m_undo,
    "redo": m_redo,
    "screenshot": m_screenshot,
}


def serve(port: int, token: str) -> None:
    sock = socket.create_connection(("127.0.0.1", port), timeout=60)
    sock.settimeout(None)
    stream = sock.makefile("rwb")

    def send(payload: dict) -> None:
        stream.write((json.dumps(payload, allow_nan=False) + "\n").encode("utf-8"))
        stream.flush()

    send(
        {
            "event": "ready",
            "token": token,
            "protocol": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "freecad": ".".join(str(v) for v in FreeCAD.Version()[:3]),
            "python": sys.version.split()[0],
        }
    )
    while True:
        line = stream.readline()
        if not line:
            break
        try:
            request = json.loads(line.decode("utf-8"))
        except Exception:
            continue
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}
        if method == "shutdown":
            send({"id": request_id, "ok": True, "result": {"bye": True}})
            break
        handler = METHODS.get(method)
        try:
            if handler is None:
                raise WorkerError(f"unknown method {method!r}", "unknown_method")
            result = handler(params)
            send({"id": request_id, "ok": True, "result": _jsonable(result)})
        except WorkerError as exc:
            send(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"kind": exc.kind, "type": type(exc).__name__, "message": str(exc)},
                }
            )
        except Exception as exc:  # noqa: BLE001 - the worker must survive any failure
            send(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "kind": "freecad_error",
                        "type": type(exc).__name__,
                        "message": str(exc),
                        "traceback": traceback.format_exc()[-MAX_TRACEBACK:],
                    },
                }
            )
    try:
        sock.close()
    except Exception:
        pass


def main() -> int:
    port = int(os.environ["FREECAD_MCP_PORT"])
    token = os.environ["FREECAD_MCP_TOKEN"]
    serve(port, token)
    return 0


# FreeCAD executes a script file without necessarily setting __name__ to
# "__main__", so the entry point is guarded by the environment instead.
if os.environ.get("FREECAD_MCP_PORT"):
    sys.exit(main())
