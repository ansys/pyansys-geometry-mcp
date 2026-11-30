# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""MCP session tools for PyAnsys Geometry-MCP.

Each function decorated with ``@app.tool()`` is exposed as an MCP tool.
The ``ctx`` parameter provides access to the app context (and thus
to the live product instance and command history).

How to add a tool
-----------------
1. Define a Python function with type-annotated parameters.
2. Move the summary and high-level instructions into ``@app.tool(description=...)``.
3. Keep the NumPy-style docstring focused on developer-facing documentation.
4. Access the product instance::

       app_context = ctx.fastmcp._lifespan_result
       instance = app_context.product_instance

Notes
-----
Import this module in ``__main__.py`` (already done) to register all tools
with the server before it starts.

"""

import inspect
import json
from typing import Literal

from ansys.common.mcp.logging_config import get_logger
import ansys.common.mcp.tools as shared_tools
from fastmcp.server import Context

from ansys.geometry.mcp import app
from ansys.geometry.mcp.misc.auxiliary import get_geometry_ctx, walk_components
from ansys.geometry.mcp.misc.helpers import (
    connect_to_modeler_in_persistent_python,
    refresh_design_in_persistent_python,
)

logger = get_logger(__name__)


@app.tool(
    name="get_session_script",
    description=inspect.cleandoc(
        """
        Get recorded session commands as a reusable PyAnsys Geometry Python script.

        The tool returns a formatted Python script containing the recorded backend connection setup
        and commands in execution order, not a command list or Markdown. To replay the script,
        install PyAnsys Geometry (``ansys-geometry-core``) and ensure access to the recorded backend
        and any referenced files. Replaying repeats the recorded geometry changes.
        The script includes only operations stored in command history. It excludes
        backend script-file operations
        """
    ),
)
def get_session_script(ctx: Context) -> str:
    """Format the recorded command history as Python source.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).

    Returns
    -------
    str
        Formatted Python source, or an empty string if no commands were recorded.

    Raises
    ------
    ValueError
        If recorded commands cannot be formatted as valid Python.

    """
    app_context = get_geometry_ctx(ctx)
    commands = "\n".join(app_context.command_history)

    import black
    import isort

    try:
        sorted_commands = isort.code(commands)
        formatted_commands = black.format_str(sorted_commands, mode=black.Mode())
        return formatted_commands if formatted_commands else "No commands executed yet."
    except black.InvalidInput as error:
        raise ValueError("Recorded session commands are not valid Python.") from error


@app.tool(
    name="get_backend_status",
    description=inspect.cleandoc(
        """
        Get the current status of the product backend.
        """
    ),
)
def get_backend_status(ctx: Context) -> str:
    """Read the current backend connection state.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).

    Returns
    -------
    str
        Status message describing whether the product is connected.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Check server logs for startup errors."

    return f"Product backend is connected: {app_context.product_instance}"


@app.tool(
    name="run_python",
    description=inspect.cleandoc(
        """
        Perform any geometry/CAD operation that has no dedicated MCP tool.

        Run PyAnsys Geometry API code to perform the operation.

        This is the general-purpose fallback tool. When the user asks for a modeling,
        query, or modification action (such as fillet, chamfer, shell, measure, pattern) and
        no other tool matches it, do NOT answer that it is unsupported. Write the
        equivalent ``ansys.geometry.core`` code and run it here. Choose a dedicated tool
        whenever one exists. Use ``run_iron_python`` for Discovery/SpaceClaim scripting API
        code or an existing script file. Never write a temporary file to run a few statements.

        The session is persistent, so variables defined by one call stay available to the
        next. ``instance`` (the ``Modeler``) and ``design`` are predefined. Import anything
        else explicitly. Bodies, faces, and edges are reached
        through the design tree (``design.bodies[0].faces[0].edges``) and edits are methods
        on those objects. Only stdout is returned, so ``print()`` the values you need. Look
        up the API with ``suggest_api`` and ``get_api_details`` before writing the code, and
        use the documented signatures and imports as given without re-checking them.
        Introspect with ``dir()`` or ``help()`` only for something the documentation does
        not cover, or after a documented call raises an error.

        The code runs in a separate process that is connected to the same geometry
        service the other tools use, so bodies they created are immediately available
        here, and bodies created here are immediately visible to them.
        After successful execution, the server-side design cache is synchronized.
        """
    ),
)
async def run_python(
    ctx: Context, code: str, timeout: int = 300, no_output_timeout: int = 300
) -> str:
    """Execute code in the persistent Python session connected to the geometry service.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    code : str
        PyAnsys Geometry Python code to execute in the persistent session.
    timeout : int, default: 300
        Maximum time in seconds the code may run before it is abandoned.
    no_output_timeout : int, default: 300
        Maximum time in seconds the code may run without producing output before it
        is abandoned.

    Returns
    -------
    str
        JSON string with ``success``, ``stdout``, ``stderr``, and ``error`` keys.
        On failure, read ``error``/``stderr``, correct the code, and retry rather than
        reporting the operation as impossible.
        If execution succeeds but synchronizing the server-side design fails,
        ``success`` remains true and ``refresh_error`` describes the synchronization
        failure. Do not rerun successful geometry operations because of ``refresh_error``.

    """
    app_context = get_geometry_ctx(ctx)
    instance = app_context.product_instance
    if instance is None:
        return json.dumps(
            {
                "success": False,
                "stdout": "",
                "stderr": "",
                "error": "The product backend is not connected.",
            },
            ensure_ascii=False,
        )

    # Make sure the persistent Python session holds a Modeler before executing the code.
    session = ctx.request_context.lifespan_context.python_session
    if session.metadata.get("instance", None) is None:
        error = None
        try:
            modeler_instance = connect_to_modeler_in_persistent_python(ctx)
            # The helper returns a message instead of a Modeler when it cannot connect.
            if modeler_instance is None:
                error = "Failed to connect to the modeler in the persistent Python session."
            elif isinstance(modeler_instance, str):
                error = modeler_instance
        except Exception as e:
            error = f"Failed to connect to the modeler in the persistent Python session: {e}"

        if error is not None:
            logger.error(error)
            return json.dumps(
                {"success": False, "stdout": "", "stderr": "", "error": error},
                ensure_ascii=False,
            )

    result = await shared_tools.execute_python_code(
        ctx, code, timeout=timeout, no_output_timeout=no_output_timeout
    )
    try:
        parsed = json.loads(result)
        if parsed.get("success"):
            app_context.command_history.append(code)
    except (json.JSONDecodeError, AttributeError):
        pass
    else:
        if parsed.get("success"):
            try:
                instance.get_active_design()
            except Exception as e:
                refresh_error = f"Python execution succeeded, but refreshing the design failed: {e}"
                logger.error(refresh_error)
                parsed["refresh_error"] = refresh_error
                return json.dumps(parsed, ensure_ascii=False)

    return result


@app.tool(
    name="create_design",
    description=inspect.cleandoc(
        """
        Create a new design in the product backend.
        """
    ),
)
def create_design(ctx: Context, design_name: str) -> str:
    """Create a backend design and refresh the persistent session.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    design_name : str
        Name of the design to create.

    Returns
    -------
    str
        Result message indicating success or failure.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot create design."

    try:
        app_context.product_instance.create_design(design_name)
        refresh_design_in_persistent_python(ctx)

        # Perform transcript
        app_context.command_history.append(f"design=instance.create_design({design_name!r})")

        logger.info(f"create_design called with design_name={design_name!r}")
        return f"Design '{design_name}' created successfully."
    except Exception as e:
        logger.error(f"create_design failed: {e}")
        return f"Error creating design '{design_name}': {e}"


@app.tool(
    name="get_design_info",
    description=inspect.cleandoc(
        """
        Get an inventory of the active design, including objects inside components.

        Report counts of components, bodies, named selections, materials, coordinate
        systems, datum points, planes and lines, beams, beam profiles, design points,
        and design curves (including construction lines created as side effects of
        patterns, revolves, and similar operations). Component-owned objects are
        counted throughout the hierarchy, not just at the design root. Deleted
        components and objects with an ``is_alive`` flag set to false are excluded.
        Named selections, materials, and beam profiles are design-level collections.

        Use this to check what exists in the design, find leftover construction
        geometry, and as a final inventory check before exporting or saving.
        Use ``list_entities`` to discover object IDs and component paths.
        """
    ),
)
def get_design_info(ctx: Context) -> str:
    """Count live design entities throughout the component hierarchy.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).

    Returns
    -------
    str
        Information about the design, or an error message if retrieval fails.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot retrieve design info."

    try:
        design = app_context.product_instance.get_active_design()
        logger.info("get_design_info called")
        components = [component for component, _ in walk_components(design)]
        counts = {
            "Bodies": sum(body.is_alive for component in components for body in component.bodies),
            "Components": len(components) - 1,
            "Coordinate Systems": sum(
                entity.is_alive
                for component in components
                for entity in component.coordinate_systems
            ),
            "Named Selections": len(design.named_selections),
            "Materials": len(design.materials),
            "Beams": sum(beam.is_alive for component in components for beam in component.beams),
            "Beam Profiles": len(design.beam_profiles),
            "Datum Points": sum(
                entity.is_alive for component in components for entity in component.datum_points
            ),
            "Datum Planes": sum(
                entity.is_alive for component in components for entity in component.datum_planes
            ),
            "Datum Lines": sum(
                entity.is_alive for component in components for entity in component.datum_lines
            ),
            "Design Points": sum(len(component.design_points) for component in components),
            "Design Curves": sum(
                entity.is_alive for component in components for entity in component.design_curves
            ),
        }
        lines = [
            f"ansys.geometry.core.designer.Design {hex(id(design))}",
            f"  {'Name':<21}: {design.name}",
            f"  {'Is active?':<21}: {design.is_active}",
        ]
        lines.extend(f"  {'N ' + label:<21}: {count}" for label, count in counts.items())
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"get_design_info failed: {e}")
        return f"Error retrieving info for design: {e}"


@app.tool(
    name="file_operation",
    description=inspect.cleandoc(
        """
        Import a geometry file or export the active design.

        Use ``operation="import"`` to open a geometry file as a new design or insert it
        into the active design. Supported extensions include ``scdocx``, ``dsco``,
        ``pmdb``, ``step``, ``iges``, ``x_t``, ``xmt_txt``, ``stride``, and reader formats
        such as ``CATIA``, ``Creo``, ``NX``, ``JT``, ``SOLIDWORKS``, ``Solid Edge``,
        ``Inventor``, ``Rhino``, and ``AutoCAD``.

        Use ``operation="export"`` to save the active design in ``fmd``, ``step``,
        ``iges``, ``scdocx``, ``dsco``, ``parasolid_text``, or ``parasolid_bin`` format.
        Use ``file_path`` to specify the exact export filename, or ``folder`` to use the
        design name as the filename. Do not pass both.
        """
    ),
)
def file_operation(
    ctx: Context,
    operation: Literal["import", "export"],
    file_path: str | None = None,
    file_format: str | None = None,
    folder: str | None = None,
    mode: str = "open",
    import_names: bool = False,
    import_curves: bool = False,
    import_coordinate_systems: bool = False,
    import_named_selections: bool = True,
    cleanup_bodies: bool = False,
) -> str:
    """Dispatch an import or export request to the geometry backend.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    operation : Literal["import", "export"]
        Whether to import a file or export the active design.
    file_path : str, default: None
        Path of the file to import or the exact output path for export, including its
        extension. For a shattered assembly import, give the path of the assembly file.
        Referenced files in the same folder are included automatically. Required for
        import; mutually exclusive with ``folder`` for export.
    file_format : str, default: None
        Export format. Options are ``"fmd"``, ``"step"``, ``"iges"``, ``"scdocx"``,
        ``"dsco"``, ``"parasolid_text"``, and ``"parasolid_bin"``. This parameter is
        required for export.
    folder : str, default: None
        Export directory. The design name and format-specific extension form the filename.
        If omitted along with ``file_path``, use the current working directory.
    mode : str, default: ``"open"``
        How to import the file. When ``"open"`` is used, the active design is closed
        and the file is opened as a new design.
        Use ``"insert"`` to add the file into the current active design as a new design.
        Use ``"insert"`` to add the file into the current active design as a new component.
    import_names : bool, default: False
        Whether to import the names of bodies and curves.
    import_curves : bool, default: False
        Whether to import curves.
    import_coordinate_systems : bool, default: False
        Whether to import coordinate systems.
    import_named_selections : bool, default: True
        Whether to import named selections.
    cleanup_bodies : bool, default: False
        Whether to simplify geometry and clean up topology on import.

    Returns
    -------
    str
        Result message describing the imported or exported file, or an error message.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot perform file operation."

    if operation == "export":
        if file_format is None:
            return "file_format is required when operation is 'export'."
        if file_path is not None and folder is not None:
            return "Provide either file_path or folder for export, not both."
        if file_path is not None and not file_path:
            return "file_path must not be empty for export."

        try:
            from pathlib import Path

            from ansys.geometry.core.designer import DesignFileFormat

            export_methods = {
                "fmd": "export_to_fmd",
                "step": "export_to_step",
                "iges": "export_to_iges",
                "scdocx": "export_to_scdocx",
                "dsco": "export_to_dsco",
                "parasolid_text": "export_to_parasolid_text",
                "parasolid_bin": "export_to_parasolid_bin",
            }
            if file_format.lower() not in export_methods:
                return (
                    f"Unsupported format '{file_format}'. Supported formats are: "
                    f"{', '.join(export_methods)}."
                )
            design = app_context.product_instance.get_active_design()
            if file_path is not None:
                saved_path = Path(file_path).resolve()
                export_format = DesignFileFormat[file_format.upper()]
                design.download(saved_path, export_format)
                app_context.command_history.append(
                    "from ansys.geometry.core.designer import DesignFileFormat"
                )
                command = (
                    f"design.download({str(saved_path)!r}, DesignFileFormat.{export_format.name})"
                )
            else:
                method_name = export_methods[file_format.lower()]
                saved_path = getattr(design, method_name)(folder)
                command = f"design.{method_name}({folder!r})"

            app_context.command_history.append(command)
            if file_path is not None and not saved_path.is_file():
                message = (
                    f"Backend did not create the requested export file: {saved_path}. "
                    "The backend may have written a different filename in the destination folder."
                )
                logger.error(message)
                return message
            logger.info(f"file_operation export called, saved to {saved_path}")
            return f"Design exported to {file_format.upper()} file: {saved_path}"
        except Exception as e:
            logger.error(f"file_operation export failed: {e}")
            return f"Error exporting design to {file_format.upper()}: {e}"

    if operation != "import":
        return (
            f"Unsupported file operation '{operation}'. Supported operations are: import, export."
        )
    if file_path is None:
        return "file_path is required when operation is 'import'."

    from pathlib import Path

    from ansys.geometry.core.misc import ImportOptions

    mode = mode.lower()
    if mode not in ("open", "insert"):
        return f"Unsupported mode '{mode}'. Supported modes are: open, insert."

    resolved = Path(file_path).resolve()
    if not resolved.exists():
        return f"File not found: {resolved}"
    if resolved.is_dir():
        return (
            f"Path is a directory, not a file: {resolved}. For a shattered assembly, point at "
            "the assembly file itself; its referenced files in the same folder are included "
            "automatically."
        )

    try:
        import_options = ImportOptions(
            cleanup_bodies=cleanup_bodies,
            import_coordinate_systems=import_coordinate_systems,
            import_curves=import_curves,
            import_names=import_names,
            import_named_selections=import_named_selections,
        )
        options_repr = (
            f"ImportOptions(cleanup_bodies={cleanup_bodies}, "
            f"import_coordinate_systems={import_coordinate_systems}, "
            f"import_curves={import_curves}, import_names={import_names}, "
            f"import_named_selections={import_named_selections})"
        )
        app_context.command_history.append("from ansys.geometry.core.misc import ImportOptions")
        app_context.command_history.append(f"import_options = {options_repr}")

        if mode == "open":
            design = app_context.product_instance.open_file(resolved, import_options=import_options)
            app_context.command_history.append(
                f"design = instance.open_file({str(resolved)!r}, import_options=import_options)"
            )
            body_count = len(design.get_all_bodies())
            logger.info(f"file_operation import opened {resolved}")
            return (
                f"Imported '{resolved.name}' into new design '{design.name}' ({body_count} bodies)."
            )

        design = app_context.product_instance.get_active_design()
        component = design.insert_file(resolved, import_options=import_options)
        app_context.command_history.append(
            f"component = design.insert_file({str(resolved)!r}, import_options=import_options)"
        )
        body_count = len(component.get_all_bodies())
        logger.info(f"file_operation import inserted {resolved}")
        return (
            f"Inserted '{resolved.name}' into design '{design.name}' as component "
            f"'{component.name}' ({body_count} bodies)."
        )
    except Exception as e:
        logger.error(f"file_operation import failed: {e}")
        return f"Error importing '{file_path}': {e}"


@app.tool(
    name="run_iron_python",
    description=inspect.cleandoc(
        """
        Run Discovery/SpaceClaim scripting API code on the geometry backend.

        Use this tool to execute Discovery/SpaceClaim script text or an existing script
        file (for example "run C:/scripts/make_flange.py" or "replay this .scscript").
        Provide exactly one of ``script`` and ``file_path``.

        When NOT to use this tool: to execute PyAnsys Geometry API code. Use
        ``run_python`` instead. That tool runs the PyAnsys Geometry API
        (``instance``, ``design``, ...) in a persistent session, while this tool runs a
        different language surface entirely. To load a CAD/geometry file (``.scdocx``,
        ``.step``, ``.iges``, ``.x_t``, ...), use ``file_operation`` with ``operation="import"``.
        Do not write a temporary script file: pass Discovery/SpaceClaim code as ``script``.

        **Script language**

        The script must be written against the Discovery/SpaceClaim scripting
        API, not the PyAnsys Geometry API. PyAnsys Geometry objects (``Modeler``, ``Sketch``,
        ``instance``, ``design``) are NOT available inside the script, and script variables do not leak
        into the ``run_python`` session (or vice versa).

        **Passing arguments**

        ``args`` values must all be strings. The script receives them as a
        dictionary of strings named ``argsDict`` and is responsible for converting them, for
        example ``radius = MM(int(argsDict["radius"]))``. Pass ``{"radius": "1"}``, never
        ``{"radius": 1}``. Omit ``args`` when the script takes no arguments.

        **Returning values**

        To get values back, the script must assign a dictionary named
        ``result``, for example ``result = {"numBodies": numBodies}``. A script that does not
        define ``result`` returns an empty dictionary even though it ran successfully.

        **Side effects**

        The script might create or modify the active design on the backend. Those
        changes are not mirrored into this server's in-process design state or command
        history, so after a script that edits geometry, refresh your view with
        ``get_design_info``, ``list_entities``, or ``visualize`` before relying on
        previously reported names, IDs, or counts.
        """
    ),
)
def run_iron_python(
    ctx: Context,
    file_path: str | None = None,
    args: dict[str, str] | None = None,
    script: str | None = None,
) -> str | dict[str, str]:
    """Execute a script on the backend's Discovery/SpaceClaim scripting surface.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    file_path : str, default: None
        Path to the script file, including its extension. The path must be readable
        by the machine running this MCP server. Use an absolute path when possible,
        since relative paths are resolved against the server's working directory. Mutually
        exclusive with ``script``.
    args : dict[str, str], default: None
        String-valued arguments exposed to the script as ``argsDict``.
    script : str, default: None
        Discovery/SpaceClaim script source. Mutually exclusive with ``file_path``.

    Returns
    -------
    str | dict[str, str]
        On success, the script's ``result`` dictionary with string values (empty if the
        script defined no ``result``) is returned. On failure, a plain string message is returned.

        Check the returned type. A ``str`` always means the script did not run, and the
        message should be reported to the user rather than retried unchanged.

    """
    from pathlib import Path

    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot run script file."

    if (file_path is None) == (script is None):
        return "Provide exactly one of file_path or script."
    if script is not None:
        if not script.strip():
            return "Script must not be empty."
        try:
            return app_context.product_instance.run_script(script, args)[0]
        except Exception as e:
            logger.error(f"run_iron_python failed: {e}")
            return f"Error running script: {e}"

    if not file_path:
        return "Script file path must not be empty."
    resolved = Path(file_path).resolve()
    if not resolved.exists():
        return f"File not found: {resolved}"

    try:
        return app_context.product_instance.run_script_file(resolved, args)[0]

    except Exception as e:
        logger.error(f"run_iron_python failed: {e}")
        return f"Error running script file '{file_path}': {e}"
