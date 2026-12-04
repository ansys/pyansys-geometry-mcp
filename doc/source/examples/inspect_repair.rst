.. _ref_inspect_repair:

Inspect and repair imported geometry
====================================

This example shows a conversation with a Geometry-MCP assistant that opens a
sample design, reports its geometry issues, attempts to repair them, and checks
what remains. It adapts the inspection and general repair workflow from the
`PyAnsys Geometry repair tools example
<https://geometry.docs.pyansys.com/version/stable/examples/05_tools/repair_tools.html>`_.

Prerequisites and conventions
-----------------------------

Connect your MCP client to a Geometry-MCP server with a running Ansys Geometry
backend. Inspection and general repair require Ansys 25R2 or later.

Download `InspectAndRepair01.scdocx
<https://github.com/ansys/pyansys-geometry/raw/370ebf89175d229aeff830b5fb8041d97a74a98c/tests/integration/files/InspectAndRepair01.scdocx>`_
from the PyAnsys Geometry repository and save it on the machine running the
MCP server. This run used an identical copy named ``InspectAndRepair.scdocx``.
The sample contains geometry issues for this workflow.

Use a fresh session: importing with ``mode="open"`` closes the active design
and opens the file as a new design. The tool calls below use server tool names;
your client may display a server prefix. ``ctx`` is supplied by MCP and is not
a client argument.

.. note::

   The responses below were captured from an MCP session using Ansys Geometry
   Core Service 27.1.0 on Windows. The path in the import arguments is a
   placeholder; the file used in that run was byte-identical to the linked
   sample. Design names, body IDs, and results can differ between runs.

1. Import the design
--------------------

**Prompt**

    Open ``InspectAndRepair.scdocx`` as a new design, preserving body names.

**Tool:** ``file_operation``

**Arguments**

.. code-block:: json

    {
      "operation": "import",
      "file_path": "C:\\path\\to\\InspectAndRepair.scdocx",
      "mode": "open",
      "import_names": true,
      "cleanup_bodies": false
    }

**Response**

.. code-block:: text

    Imported 'InspectAndRepair.scdocx' into new design 'Konstruktion1' (1 bodies).

Replace the example Windows path with the actual path and filename on the
MCP server host. The response identifies the new design and the number of
imported bodies.
The explicit ``cleanup_bodies`` value avoids requesting cleanup during import,
so inspection takes place before the example's repair step. If import fails,
report the error and do not continue.

2. Inspect the geometry
-----------------------

**Prompt**

    Inspect the imported design for geometry issues.

**Tool:** ``inspect_geometry``

**Arguments**

.. code-block:: json

    {}

``inspect_geometry`` does not modify the design. With no scope argument, it
checks all bodies and reports issues grouped by body, including body IDs and
issue messages. Use the IDs returned in your own session if you later want to
scope a tool call.

**Response**

.. code-block:: text

    Inspected 1 bodies. Issues found on 1:
    LGP (id=254:1): 7 issues
      [2] Surface is not smoothly continuous. (1 faces)
      [2] Surface is not smoothly continuous. (1 faces)
      [2] Surface is not smoothly continuous. (1 faces)
      [1] Edge is inexact and not lying on face. (1 faces, 1 edges)
      [1] Edge is inexact and not lying on face. (1 faces, 1 edges)
      [1] Edge is inexact and not lying on face. (1 faces, 1 edges)
      [1] Edge is inexact and not lying on face. (1 faces, 1 edges)

The body ``LGP`` has three surface-smoothness issues and four inexact-edge
issues. If the tool reports no issues in your run, stop here. If it returns
an error, report the error rather than treating it as a clean inspection.

3. Run the general repair operation
-----------------------------------

For this example, the user explicitly requests the general repair operation
on all bodies in the imported design. The underlying PyAnsys Geometry
``repair_geometry`` method inspects the specified bodies and attempts to
repair their geometry in one call.

**Prompt**

    Run the general repair operation on all bodies in the imported design.

**Tool:** ``repair_geometry``

**Arguments**

.. code-block:: json

    {"operation": "all"}

``operation="all"`` accepts no tuning parameters. The response reports the
number of bodies in scope and a backend success flag; it can also include
problem-area counts and numbers of created, modified, or deleted bodies.
Problem-area counts describe this call, not the total number of issues in the
design. A successful call does not guarantee that every issue was repaired.

**Response**

.. code-block:: text

    Repair 'all' ran on 1 bodies. Success: True. Problem areas found: 0, repaired: 0 (counts are for this call only, not totals for the design). Modified bodies: 1.

The repair call reported success and one modified body. The zero
``found``/``repaired`` values are this call's problem-area counts, not a
statement that the preceding inspection found no issues. Report the result
from your own call, including any error or partial result.

4. Inspect the result
---------------------

**Prompt**

    Inspect the design again and report any geometry issues that remain.

**Tool:** ``inspect_geometry``

**Arguments**

.. code-block:: json

    {}

**Response**

.. code-block:: text

    Inspected 1 bodies. No geometry issues found.

This follow-up inspection found no reported issues on the body. Your result
can differ: partial repair is normal because the geometry kernel can decline
repairs that would invalidate adjacent topology. If issues remain, report them
and let the user decide whether to pursue another repair. Do not count edges
or faces manually to verify the repair.

This workflow changes the active design in the MCP session. It does not
export a repaired file or overwrite the original SCDOCX.
