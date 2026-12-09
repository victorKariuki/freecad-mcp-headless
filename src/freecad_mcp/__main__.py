"""Command line entry point for the headless FreeCAD MCP server."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .bridge import FreeCADWorker, WorkerConfig
from .safety import PathGuard
from .server import FreeCADService, build_server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="freecad-mcp-headless",
        description="MCP server for headless FreeCAD (no GUI, no X server).",
    )
    parser.add_argument(
        "--allow-path",
        action="append",
        default=[],
        metavar="DIR",
        help="directory the server may read and write (repeatable, default: current directory)",
    )
    parser.add_argument(
        "--freecadcmd",
        default=None,
        metavar="PATH",
        help="path to freecadcmd (default: FREECADCMD, PATH, common install locations)",
    )
    parser.add_argument(
        "--freecad-gui",
        default=None,
        metavar="PATH",
        help="path to the GUI-capable FreeCAD executable (default: FREECAD_GUI, PATH)",
    )
    parser.add_argument(
        "--flatpak-app",
        default=None,
        metavar="APP_ID",
        help="run FreeCAD through Flatpak, for example org.freecad.FreeCAD",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="enable an isolated FreeCAD GUI worker for TechDraw controls and exports",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("FREECAD_MCP_TIMEOUT", "120")),
        help="seconds to wait for one FreeCAD call (default: 120)",
    )
    parser.add_argument(
        "--max-file-size",
        type=int,
        default=int(os.environ.get("FREECAD_MCP_MAX_FILE_SIZE", str(256 * 1024**2))),
        help="largest file the server will open, in bytes (default: 256 MiB)",
    )
    parser.add_argument(
        "--max-output-size",
        type=int,
        default=int(os.environ.get("FREECAD_MCP_MAX_OUTPUT_SIZE", str(512 * 1024**2))),
        help="maximum generated output size in bytes (default: 512 MiB)",
    )
    parser.add_argument(
        "--max-script-size",
        type=int,
        default=int(os.environ.get("FREECAD_MCP_MAX_SCRIPT_SIZE", str(1024**2))),
        help="maximum trusted Python script size in bytes (default: 1 MiB)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="expose only inspection and measurement tools (no model or output writes)",
    )
    parser.add_argument(
        "--no-execute",
        action="store_true",
        help="deprecated alias for disabling execute_python",
    )
    parser.add_argument(
        "--allow-execute",
        action="store_true",
        help="enable trusted arbitrary Python execution inside FreeCAD (unsafe)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("FREECAD_MCP_LOG_LEVEL", "WARNING"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.timeout <= 0 or args.max_file_size <= 0 or args.max_output_size <= 0 or args.max_script_size <= 0:
        raise SystemExit("timeout and size limits must be positive")
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # stdout belongs to the MCP transport; anything else must go to stderr.
    roots = args.allow_path or [os.getcwd()]
    guard = PathGuard(roots, max_bytes=args.max_file_size)
    worker = FreeCADWorker(
        WorkerConfig(
            freecadcmd=args.freecadcmd,
            flatpak_app=args.flatpak_app,
            timeout=args.timeout,
        )
    )
    gui_worker = None
    if args.gui:
        gui_worker = FreeCADWorker(
            WorkerConfig(
                freecad_gui=args.freecad_gui,
                flatpak_app=args.flatpak_app,
                gui=True,
                timeout=args.timeout,
            )
        )
    service = FreeCADService(
        guard,
        worker,
        gui_worker,
        allow_execute=args.allow_execute and not args.no_execute,
        read_only=args.read_only,
        max_script_bytes=args.max_script_size,
        max_output_bytes=args.max_output_size,
    )
    server = build_server(service)
    try:
        server.run("stdio")
    finally:
        if gui_worker:
            gui_worker.close()
        worker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
