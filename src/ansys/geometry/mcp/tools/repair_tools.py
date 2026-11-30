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

"""MCP repair tools for PyAnsys Geometry-MCP.

Tools that survey and clean up imported or otherwise defective geometry.

- ``inspect_geometry`` reports issues without touching the model.
- ``repair_geometry`` applies one repair operation to a scope of bodies.

Each function decorated with ``@app.tool()`` is exposed as an MCP tool.
The ``ctx`` parameter provides access to the app context (and thus
to the live product instance and command history).

Notes
-----
Import this module in ``tools/__init__.py`` (already done) to register these
tools with the server before it starts.

"""

import inspect
from types import SimpleNamespace
from typing import Literal

from ansys.common.mcp.logging_config import get_logger
from fastmcp.server import Context

from ansys.geometry.mcp import app
from ansys.geometry.mcp.misc.auxiliary import get_geometry_ctx, resolve_bodies

logger = get_logger(__name__)

RepairOperation = Literal[
    "all",
    "short_edges",
    "extra_edges",
    "split_edges",
    "simplify",
    "stitch_faces",
    "missing_faces",
    "small_faces",
    "logos",
]

# Operation -> (RepairTools method, tuning parameters that method accepts).
_REPAIR_OPERATIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "all": ("repair_geometry", ()),
    "short_edges": ("find_and_fix_short_edges", ("length",)),
    "extra_edges": ("find_and_fix_extra_edges", ()),
    "split_edges": ("find_and_fix_split_edges", ("angle", "length")),
    "simplify": ("find_and_fix_simplify", ()),
    "stitch_faces": (
        "find_and_fix_stitch_faces",
        (
            "max_distance",
            "allow_multiple_bodies",
            "maintain_components",
            "check_for_coincidence",
        ),
    ),
    "missing_faces": ("find_missing_faces", ("angle", "distance")),
    "small_faces": ("find_small_faces", ("area", "width")),
    "logos": ("find_and_remove_logos", ("min_height", "max_height")),
}

_PROBLEM_AREA_OPERATIONS = {"missing_faces", "small_faces"}


def _summarize(operation: str, message, body_count: int) -> str:
    """Render a ``RepairToolMessage`` as a single human-readable line."""
    parts = [
        f"Repair '{operation}' ran on {body_count} bodies. Success: {message.success}.",
    ]
    if message.found >= 0 or message.repaired >= 0:
        parts.append(
            f"Problem areas found: {message.found}, repaired: {message.repaired} "
            "(counts are for this call only, not totals for the design)."
        )
    for label, monikers in (
        ("Created", message.created_bodies),
        ("Modified", message.modified_bodies),
        ("Deleted", message.deleted_bodies),
    ):
        if monikers:
            parts.append(f"{label} bodies: {len(monikers)}.")
    return " ".join(parts)


@app.tool(
    name="inspect_geometry",
    description=inspect.cleandoc(
        """
        Report geometry issues (defects) found in the design, without modifying it.

        This is the read-only diagnosis step for when the defect is not yet known.
        Run it to find out what is wrong with an imported or defective geometry. Because it
        does not change the model, it is always safe to call. It is also the way
        to confirm what a repair actually changed.

        If the user has already said what is wrong ("fix the short edges under
        0.5 mm"), skip this tool and call ``repair_geometry`` directly.

        By default every body in the active design is inspected. Narrow the scope
        with exactly one of ``body_ids``, ``named_selection``, or
        ``selection_handle``.
        """
    ),
)
def inspect_geometry(
    ctx: Context,
    body_ids: list[str] | None = None,
    named_selection: str | None = None,
    selection_handle: str | None = None,
) -> str:
    """Resolve the requested body scope and format inspection results.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    body_ids : list of str, default: None
        IDs of the bodies to inspect. Look up a body named by the user with
        ``list_entities(entity_type="body", name=...)``.
    named_selection : str, default: None
        Label of a named selection whose bodies should be inspected.
    selection_handle : str, default: None
        Handle of a selection builder (from ``create_selection_builder``) whose
        selected bodies should be inspected.

    Returns
    -------
    str
        Issues grouped by body, or an error message.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot inspect geometry."

    try:
        design = app_context.product_instance.get_active_design()
        bodies, error = resolve_bodies(
            app_context, design, body_ids, named_selection, selection_handle
        )
        if error is not None:
            return error

        results = app_context.product_instance.repair_tools.inspect_geometry(bodies)
        app_context.command_history.append("instance.repair_tools.inspect_geometry(bodies)")
        logger.info(f"inspect_geometry: {len(bodies)} bodies, {len(results)} with issues.")

        if not results:
            return f"Inspected {len(bodies)} bodies. No geometry issues found."

        lines = [f"Inspected {len(bodies)} bodies. Issues found on {len(results)}:"]
        for result in results:
            lines.append(f"{result.body.name} (id={result.body.id}): {len(result.issues)} issues")
            for issue in result.issues:
                scope = []
                if issue.faces:
                    scope.append(f"{len(issue.faces)} faces")
                if issue.edges:
                    scope.append(f"{len(issue.edges)} edges")
                suffix = f" ({', '.join(scope)})" if scope else ""
                lines.append(f"  [{issue.message_type}] {issue.message}{suffix}")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"inspect_geometry failed: {e}")
        return f"Error inspecting geometry: {e}"


@app.tool(
    name="repair_geometry",
    description=inspect.cleandoc(
        """
        Repair defective geometry by finding and fixing one class of problem area.

        Use this to clean up imported or faulty CAD. Remove slivers and small
        faces, fill missing faces, merge fragmented edges, simplify over-complex
        faces, stitch surfaces into solids, or find and remove logos.

        When the user has already named the defect ("fix the short edges under
        0.5 mm", "stitch these surfaces"), call this tool directly. Running
        ``inspect_geometry`` first is unnecessary. Reach for ``inspect_geometry``
        only when the defect is unknown and needs diagnosing first.

        ``operation`` selects what to repair:

        - ``"all"``
            Run the backend's blanket repair, letting it inspect and fix everything
            it can across the scope. Use it when the user explicitly asks for an
            automatic whole-design repair. An undiagnosed problem should go to
            ``inspect_geometry`` first. Accepts no tuning parameters. If one
            is supplied, including ``comprehensive_result``, it is rejected.
        - ``"short_edges"``
            Remove edges shorter than ``length``. Accepts ``length``.
        - ``"extra_edges"``
            Remove redundant edges that do not bound a real feature.
        - ``"split_edges"``
            Merge edges that were needlessly split. Accepts ``angle`` and ``length``.
        - ``"simplify"``
            Replace over-complex (spline) faces with analytic ones where possible.
        - ``"stitch_faces"``
            Join adjacent surface bodies into solids. Accepts ``max_distance``,
            ``allow_multiple_bodies``, ``maintain_components``, and
            ``check_for_coincidence``.
        - ``"missing_faces"``
            Find gaps where faces are missing and fix each detected region.
            This can help solidify open surface bodies by closing missing-face gaps.
            Accepts ``angle`` and ``distance`` thresholds.
        - ``"small_faces"``
            Find and fix small face regions. Accepts ``area`` and ``width``
            thresholds.
        - ``"logos"``
            Find and remove logos. Accepts ``min_height`` and ``max_height``.
            ``max_height`` is required and has no default: if the user has not
            given one, ask them for it before calling. Do not choose a value
            yourself, because a height that is too large also removes real
            features such as bolt heads.
            Requires Ansys 25R2 or later (26R1 or later on Linux).
            Reports only the backend success flag, not logo or repair counts.

        Passing a tuning parameter that the chosen operation does not accept is
        rejected rather than silently ignored.

        By default every body in the active design is repaired. Narrow the scope
        with exactly one of ``body_ids``, ``named_selection``, or
        ``selection_handle``.

        Partial repair is a normal outcome. The modeling kernel legitimately
        declines work that would invalidate adjacent topology, so problem areas can
        remain afterwards. The reported ``found``/``repaired`` counts are results
        for this call only, not totals for the design. Report them as such rather
        than measuring the model to confirm them. If the user asks what state the
        design is actually in, re-run ``inspect_geometry`` scoped to the bodies
        this call modified. Do not count edges or faces by hand.
        """
    ),
)
def repair_geometry(
    ctx: Context,
    operation: RepairOperation,
    body_ids: list[str] | None = None,
    named_selection: str | None = None,
    selection_handle: str | None = None,
    length: float | None = None,
    angle: float | None = None,
    max_distance: float | None = None,
    allow_multiple_bodies: bool | None = None,
    maintain_components: bool | None = None,
    check_for_coincidence: bool | None = None,
    comprehensive_result: bool = False,
    distance: float | None = None,
    area: float | None = None,
    width: float | None = None,
    min_height: float | None = None,
    max_height: float | None = None,
) -> str:
    """Validate repair options and call the backend repair API.

    Parameters
    ----------
    ctx : Context
        MCP request context (injected automatically).
    operation : str
        Which repair to apply. Options are ``"all"``, ``"short_edges"``, ``"extra_edges"``,
        ``"split_edges"``, ``"simplify"``, ``"stitch_faces"``,
        ``"missing_faces"``, ``"small_faces"``, and ``"logos"``.
    body_ids : list of str, default: None
        IDs of the bodies to repair. Look up a body named by the user with
        ``list_entities(entity_type="body", name=...)``.
    named_selection : str, default: None
        Label of a named selection whose bodies should be repaired.
    selection_handle : str, default: None
        Handle of a selection builder (from ``create_selection_builder``) whose
        selected bodies should be repaired.
    length : float, default: None
        Maximum edge length in meters for ``"short_edges"`` and ``"split_edges"``.
    angle : float, default: None
        Minimum angle between edges in degrees for ``"split_edges"``. Minimum
        angle between faces in degrees for ``"missing_faces"``.
    max_distance : float, default: None
        Maximum gap between faces to stitch in meters for ``"stitch_faces"``.
    allow_multiple_bodies : bool, default: None
        Whether ``"stitch_faces"`` may leave more than one resulting body.
    maintain_components : bool, default: None
        Whether ``"stitch_faces"`` stitches only within each component.
    check_for_coincidence : bool, default: None
        Whether ``"stitch_faces"`` also searches for coincident surfaces.
    distance : float, default: None
        Minimum distance in meters between faces for ``"missing_faces"``.
    area : float, default: None
        Maximum face area in square meters for ``"small_faces"``.
    width : float, default: None
        Maximum face width in meters for ``"small_faces"``.
    min_height : float, default: None
        Minimum logo height in meters for ``"logos"``. Omit to use the backend default.
    max_height : float, default: None
        Maximum logo height in meters for ``"logos"``. Required for ``"logos"``. Ask the
        user for it if they have not given one. Never guess it.
    comprehensive_result : bool, default: False
        Whether to fix each problem area individually. This is expensive. It costs one
        backend round trip per problem area. Leave it set to ``False`` unless the user
        asks for it. This parameter is not supported by ``operation="all"``,
        ``"missing_faces"``, ``"small_faces"``, or ``"logos"``. The face operations fix each
        detected region.

    Returns
    -------
    str
        Summary of what was found and repaired, or an error message.

    """
    app_context = get_geometry_ctx(ctx)

    if app_context.product_instance is None:
        return "Product backend is not connected. Cannot repair geometry."

    if operation not in _REPAIR_OPERATIONS:
        return (
            f"Unknown repair operation '{operation}'. "
            f"Supported operations: {', '.join(sorted(_REPAIR_OPERATIONS))}."
        )

    method_name, accepted = _REPAIR_OPERATIONS[operation]
    if operation == "logos" and max_height is None:
        # The backend detects no logos without a maximum height, and no single default is
        # safe: too large a value also removes real features such as bolt heads.
        return (
            "Operation 'logos' requires 'max_height'. Nothing was changed. Ask the user for "
            "the maximum logo height (for example in millimeters) and call again with "
            "max_height in meters. Do not choose a value yourself: too large a height also "
            "removes real features such as bolt heads."
        )
    supplied = {
        "length": length,
        "angle": angle,
        "max_distance": max_distance,
        "distance": distance,
        "area": area,
        "width": width,
        "min_height": min_height,
        "max_height": max_height,
        "allow_multiple_bodies": allow_multiple_bodies,
        "maintain_components": maintain_components,
        "check_for_coincidence": check_for_coincidence,
    }
    rejected = [
        name for name, value in supplied.items() if value is not None and name not in accepted
    ]
    if comprehensive_result and operation in {"all", "logos", *_PROBLEM_AREA_OPERATIONS}:
        rejected.append("comprehensive_result")
    if rejected:
        allowed = ", ".join(accepted) or "none"
        return (
            f"Parameters not supported by operation '{operation}': {', '.join(rejected)}. "
            f"Supported tuning parameters for this operation: {allowed}."
        )

    kwargs = {name: supplied[name] for name in accepted if supplied[name] is not None}
    if operation not in {"all", "logos", *_PROBLEM_AREA_OPERATIONS}:
        kwargs["comprehensive_result"] = comprehensive_result

    call_kwargs = dict(kwargs)
    if "angle" in call_kwargs:
        # PyAnsys Geometry reads a bare float as radians; this tool's contract is degrees.
        from ansys.geometry.core.misc import UNITS, Angle

        call_kwargs["angle"] = Angle(call_kwargs["angle"], UNITS.degree)

    try:
        design = app_context.product_instance.get_active_design()
        bodies, error = resolve_bodies(
            app_context, design, body_ids, named_selection, selection_handle
        )
        if error is not None:
            return error

        tool_family = "prepare_tools" if operation == "logos" else "repair_tools"
        method = getattr(getattr(app_context.product_instance, tool_family), method_name)
        if operation in _PROBLEM_AREA_OPERATIONS:
            problem_areas = method(bodies, **call_kwargs)
            messages = [problem_area.fix() for problem_area in problem_areas]
            message = SimpleNamespace(
                success=all(result.success for result in messages),
                found=len(problem_areas),
                repaired=sum(result.repaired for result in messages),
                created_bodies=list(
                    dict.fromkeys(body for result in messages for body in result.created_bodies)
                ),
                modified_bodies=list(
                    dict.fromkeys(body for result in messages for body in result.modified_bodies)
                ),
                deleted_bodies=list(
                    dict.fromkeys(body for result in messages for body in result.deleted_bodies)
                ),
            )
        else:
            message = method(bodies, **call_kwargs)

        kwargs_str = "".join(
            f", {name}=Angle({value!r}, UNITS.degree)" if name == "angle" else f", {name}={value!r}"
            for name, value in kwargs.items()
        )
        if "angle" in kwargs:
            app_context.command_history.append("from ansys.geometry.core.misc import UNITS, Angle")
        method_call = f"instance.{tool_family}.{method_name}(bodies{kwargs_str})"
        if operation in _PROBLEM_AREA_OPERATIONS:
            app_context.command_history.append(f"problem_areas = {method_call}")
            app_context.command_history.append(
                "for problem_area in problem_areas:\n    problem_area.fix()"
            )
        else:
            app_context.command_history.append(method_call)
        logger.info(f"repair_geometry: operation={operation!r}, bodies={len(bodies)}")

        if operation == "logos":
            return f"Repair 'logos' ran on {len(bodies)} bodies. Success: {message}."
        return _summarize(operation, message, len(bodies))
    except Exception as e:
        logger.error(f"repair_geometry failed: {e}")
        return f"Error repairing geometry with operation '{operation}': {e}"
