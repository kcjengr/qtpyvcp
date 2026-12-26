"""Native (C++) backplot geometry, returned as plain NumPy data.

The compiled ``_backplot_cpp`` extension emits renderer-independent arrays.
This module keeps them in :class:`BackplotGeometry` form so the Qt Quick 3D
backplot can consume them without pulling in a renderer dependency.
"""

import os

import numpy as np
from PySide6.QtGui import QColor

from qtpyvcp.native.backplot_cpp.native_module import import_native_module
from qtpyvcp.utilities import logger

from .canon import DEFAULT_ROLE_COLORS
from .geometry import BackplotGeometry, OffsetTransition, PathGeometry
from .tool_compat import (
    canon_tool,
    has_named_tool_api,
    put_in_spindle,
    tool_entry_from_stat,
    tool_key,
    tool_offsets_in_inches,
)

LOG = logger.getLogger(__name__)


def build_native_geometry(filename, datasource, *, path_colors, startup_codes,
                          tool_change_moves, machine_lines, parameter_file,
                          write_parameters):
    """Load *filename* with the native canon and return ``BackplotGeometry``.

    Returns ``None`` when the native module is unavailable or the payload is
    unusable, so the caller can fall back to the Python canon.
    """
    try:
        native = import_native_module()
    except ImportError as ex:
        LOG.debug("native backplot module unavailable: %s", ex)
        return None

    tools = _native_tool_table(datasource)

    class Canon(native.NativeCanon):
        def change_tool(self, tool):
            super().change_tool(tool)
            self.set_table_offsets(tool_offsets_in_inches(
                tools.get(tool), self.get_external_length_units()))
            if not has_named_tool_api():
                put_in_spindle(tools, tool)

    try:
        canon = Canon(_native_colors(path_colors), tools)
        canon.set_tool_change_moves(tool_change_moves)
        canon.set_machine_lines(machine_lines)
    except Exception:
        LOG.exception("failed to construct native canon")
        return None

    try:
        machine_is_metric = bool(datasource.isMachineMetric())
        canon.set_external_length_units(1.0 if machine_is_metric else (1.0 / 25.4))
    except Exception:
        LOG.exception("failed to configure native external length units")

    try:
        axis_mask = int(datasource.getAxisMask())
        canon.set_axis_mask(axis_mask if axis_mask > 0 else 0x1FF)
    except Exception:
        pass

    parse_start = None
    try:
        from time import perf_counter

        import gcode  # heavy; only needed on the native path

        write_parameters(datasource, parameter_file)
        canon.parameter_file = parameter_file

        parse_start = perf_counter()
        result, seq = gcode.parse(filename, canon, startup_codes)
        if result > gcode.MIN_ERROR:
            LOG.warning("native parse error in %s line %s: %s",
                        filename, seq - 1, gcode.strerror(result))
            return None
        parse_ms = (perf_counter() - parse_start) * 1000.0

        payload = native.build_from_canon(canon, datasource)
        geometry = _payload_to_geometry(payload)
        if geometry is None:
            return None
        geometry.starting_tool_used = canon.uses_starting_tool()
        geometry.tool_lengths_used = canon.uses_tool_lengths()

        getter = getattr(canon, "get_floating_wcs", None)
        if callable(getter):
            try:
                geometry.floating_wcs = set(getter())
            except Exception:
                LOG.exception("native canon get_floating_wcs() failed")
        LOG.debug("[backplot-native] file=%s draw_ms=%.2f parse_ms=%.2f",
                  filename, float(payload.get("draw_ms", 0.0)), parse_ms)
        return geometry
    except Exception:
        LOG.exception("native canon parse/build failed")
        return None
    finally:
        for suffix in ("", ".bak"):
            try:
                os.unlink(parameter_file + suffix)
            except OSError:
                pass


def _native_tool_table(datasource):
    """Build the ``{tool_key(): tool_entry}`` map expected by ``NativeCanon``.

    Entries are converted with the same compatibility helpers as the Python
    canon so the native bridge answers ``get_tool()`` in the running
    LinuxCNC's expected shape.
    """
    try:
        raw_table = datasource.getToolTable()
    except Exception:
        raw_table = []
    tools = {}
    for index, raw in enumerate(raw_table or ()):
        entry = tool_entry_from_stat(raw, index=index)
        if entry.id == -1:
            continue
        tools[tool_key(entry, index)] = canon_tool(entry)
    return tools


def _native_colors(colors):
    """Native canon calls ``QColor.getRgb()``; accept tuples or QColors."""
    source = dict(DEFAULT_ROLE_COLORS)
    if colors:
        source.update(colors)

    resolved = {}
    for role, rgba in source.items():
        if hasattr(rgba, 'getRgb'):
            resolved[role] = rgba
        else:
            r, g, b, a = (list(rgba) + [255])[:4]
            resolved[role] = QColor(int(r), int(g), int(b), int(a))
    return resolved


def _payload_to_geometry(payload):
    if not isinstance(payload, dict):
        return None
    wcs_payload = payload.get("wcs_payload")
    if not isinstance(wcs_payload, (list, tuple)):
        LOG.warning("native payload missing wcs_payload")
        return None

    geometry = BackplotGeometry(added_segments=int(payload.get("added_segments", 0) or 0))

    for entry in wcs_payload:
        if not isinstance(entry, dict):
            continue
        wcs_index = entry.get("wcs_index")
        segment_count = int(entry.get("segment_count", 0) or 0)

        points = np.asarray(entry.get("points"), dtype=np.float32)
        colors = np.asarray(entry.get("colors"), dtype=np.uint8)
        line_numbers_raw = entry.get("line_numbers")
        line_numbers = (np.asarray(line_numbers_raw, dtype=np.int32)
                        if line_numbers_raw is not None
                        else np.zeros((0,), dtype=np.int32))

        if points.ndim != 2 or points.shape[1] != 3:
            LOG.warning("native points shape invalid for wcs=%s", wcs_index)
            return None
        if colors.ndim != 2 or colors.shape[1] != 4:
            LOG.warning("native colors shape invalid for wcs=%s", wcs_index)
            return None
        if line_numbers.ndim != 1 or (segment_count and line_numbers.shape[0] != segment_count):
            line_numbers = np.zeros((0,), dtype=np.int32)

        geometry.paths[wcs_index] = PathGeometry(
            wcs_index=wcs_index,
            points=points,
            colors=colors,
            line_numbers=line_numbers,
            machine_moves=np.asarray(entry["machine_moves"], dtype=bool),
        )

    for transition in payload.get("offset_transitions") or ():
        try:
            geometry.offset_transitions.append(OffsetTransition(
                from_wcs=transition["from_wcs"],
                to_wcs=transition["to_wcs"],
                from_end=transition["from_end"],
                to_start=transition["to_start"],
            ))
        except (KeyError, TypeError):
            continue

    return geometry
