"""Program -> :class:`BackplotGeometry` loading, shared by both backplots.

Uses the native C++ canon when available (fast and renderer-independent) and
falls back to the pure-Python :class:`BackplotCanon`.  Foam/jet machines and
any table-rotary case the native builder cannot shape are routed to Python.
"""

import os
import re
import tempfile

from qtpyvcp.utilities import logger

from .canon import BackplotCanon
from .geometry import BackplotGeometry
from .machine_lines import MachineLines
from .native import build_native_geometry
from .tool_compat import tool_entry_from_stat

LOG = logger.getLogger(__name__)


def load_geometry(filename, datasource, *, colors=None, prefer_native=True,
                   cpp_ok=True) -> BackplotGeometry | None:
    """Parse *filename* and return its geometry, or ``None`` on failure.

    Parameters
    ----------
    filename:
        Path to the G-code file.
    datasource:
        A ``LinuxCncDataSource``-compatible object.
    colors:
        Optional mapping of motion role -> colour accepted by ``BackplotCanon``.
    prefer_native:
        Try the native builder first when *cpp_ok* is also true.
    cpp_ok:
        Caller's machine-level veto (e.g. table-rotary machines want the
        Python canon so rotary shaping happens at load time).
    """
    if datasource is None or not filename or not os.path.isfile(filename):
        return None

    startup_codes = _startup_codes(datasource, _program_unitcode(filename))
    tool_change_moves = _tool_change_moves(datasource)
    machine_lines = MachineLines(filename, _subroutine_folders(datasource))
    temp_parameter_file = _parameter_file(datasource) + '.temp'

    g92_offset = _starting_g92(datasource, temp_parameter_file, startup_codes)

    use_native = prefer_native and cpp_ok and not datasource.isMachineFoam()

    if use_native:
        geometry = build_native_geometry(
            filename,
            datasource,
            path_colors=colors or {},
            startup_codes=startup_codes,
            tool_change_moves=tool_change_moves,
            machine_lines=machine_lines,
            parameter_file=temp_parameter_file,
            write_parameters=_write_parameters,
        )
        if geometry is not None:
            geometry.g92_offset = g92_offset
            return geometry
        LOG.info("native backplot unavailable; using Python canon for %s", filename)

    geometry = _load_with_python_canon(
        filename, datasource, colors, temp_parameter_file, startup_codes,
        tool_change_moves, machine_lines)
    if geometry is not None:
        geometry.g92_offset = g92_offset
    return geometry


def program_setup(datasource):
    """What a program's moves depend on besides the program itself.

    The positions and offsets in effect (G28, G30, G92, G54 to G59.3) and the
    tool table.
    """
    offsets = tuple((number, value) for number, value
                    in sorted(_parameters(datasource).items())
                    if 5161 <= number <= 5390)
    try:
        tools = tuple(tool_entry_from_stat(row, index=index) for index, row
                      in enumerate(datasource.getToolTable() or ()))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        tools = ()
    return offsets, tools


def _parameters(datasource):
    """LinuxCNC's stored parameters, with the offsets that are in effect now.

    LinuxCNC writes a changed offset to the file only when it leaves MDI mode.
    """
    parameters = {}
    try:
        with open(_parameter_file(datasource)) as stored:
            for line in stored:
                fields = line.split()
                if len(fields) > 1 and fields[0].isdigit():
                    parameters[int(fields[0])] = fields[1]
    except OSError:
        return {}

    stat = getattr(getattr(datasource, "_status", None), "stat", None)
    try:
        index = int(stat.g5x_index)
        if index < 1:
            return parameters
        now = {5220: index, 5210: any(stat.g92_offset),
               5210 + 20 * index: stat.rotation_xy}
        now.update((5201 + 20 * index + axis, value)
                   for axis, value in enumerate(stat.g5x_offset))
        if now[5210]:
            now.update((5211 + axis, value)
                       for axis, value in enumerate(stat.g92_offset))
    except (AttributeError, TypeError, ValueError):
        return parameters
    parameters.update((number, "%.6f" % value) for number, value in now.items())
    return parameters


def _write_parameters(datasource, filename):
    """Write the parameter file the parser starts from."""
    parameters = _parameters(datasource)
    if parameters:
        with open(filename, "w") as stored:
            stored.writelines("%d\t%s\n" % item
                              for item in sorted(parameters.items()))


def _starting_g92(datasource, temp_parameter_file, startup_codes):
    """The G92 offset every program starts with when it is parsed.

    The stored offset, the start-up code and the INI file can all change it, so
    the parser is asked with an empty program. In machine units.
    """
    handle, empty_program = tempfile.mkstemp(suffix=".ngc")
    try:
        with os.fdopen(handle, "w") as program:
            program.write("M2\n")
        canon = _parse_with_python_canon(
            empty_program, datasource, None, temp_parameter_file, startup_codes)
    finally:
        os.unlink(empty_program)
    if canon is None:
        return (0.0, 0.0, 0.0)
    # The parser works in inches.
    factor = 25.4 if datasource.isMachineMetric() else 1.0
    return (canon.g92_offset_x * factor, canon.g92_offset_y * factor,
            canon.g92_offset_z * factor)


def _load_with_python_canon(filename, datasource, colors, temp_parameter_file,
                            startup_codes, tool_change_moves, machine_lines):
    canon = _parse_with_python_canon(
        filename, datasource, colors, temp_parameter_file, startup_codes,
        tool_change_moves, machine_lines)
    if canon is None:
        return None
    try:
        return canon.build_geometry()
    except Exception:
        LOG.exception("Python canon build failed for %s", filename)
        return None


def _parse_with_python_canon(filename, datasource, colors, temp_parameter_file,
                             startup_codes, tool_change_moves=True,
                             machine_lines=None):
    """Run the parser over *filename*; returns the filled canon, or None."""
    import gcode

    stat = getattr(getattr(datasource, "_status", None), "stat", None)
    try:
        canon = BackplotCanon(datasource, colors=colors, stat=stat)
    except Exception:
        LOG.exception("Python canon construction failed for %s", filename)
        return None

    canon.tool_change_moves = tool_change_moves
    canon.machine_lines = machine_lines
    _write_parameters(datasource, temp_parameter_file)
    canon.parameter_file = temp_parameter_file

    try:
        result, seq = gcode.parse(filename, canon, startup_codes)
        if result > gcode.MIN_ERROR:
            LOG.warning("Python canon parse error in %s line %s: %s",
                        filename, seq - 1, gcode.strerror(result))
            return None
        return canon
    except KeyboardInterrupt:
        # Raised by an "(AXIS, stop)" comment to abort plot generation.
        return None
    except Exception:
        LOG.exception("Python canon parse failed for %s", filename)
        return None
    finally:
        for suffix in ("", ".bak"):
            try:
                os.unlink(temp_parameter_file + suffix)
            except OSError:
                pass


def _ini(datasource):
    return getattr(datasource, "_inifile", None)


def _unitcode(datasource):
    """Mirror ``BaseBackPlot``: G20 for inch machines, G21 for metric."""
    ini = _ini(datasource)
    stat = getattr(getattr(datasource, "_status", None), "stat", None)
    linear_units = getattr(stat, "linear_units", None)
    if linear_units is None and ini is not None:
        raw = ini.find("TRAJ", "LINEAR_UNITS")
        # LinuxCNC stat.linear_units is 1.0 for metric and 1/25.4 for inch.
        # Keep the INI fallback in that same convention.
        linear_units = (1.0 / 25.4
                        if str(raw or "").strip().lower().startswith("inch")
                        else 1.0)
    if linear_units is None:
        linear_units = 1.0 if datasource.isMachineMetric() else (1.0 / 25.4)
    return "G%d" % (20 + (linear_units == 1))


def _program_unitcode(filename):
    """The G20 or G21 a program selects before it moves, or None."""
    in_subroutine = False
    try:
        with open(filename, errors="replace") as program:
            for line in program:
                line = re.sub(r"\([^)]*\)|;.*", "", line).upper()
                flow = re.match(r"\s*O\s*(?:<[^>]*>|\d+)\s*([A-Z]+)", line)
                if flow:
                    if flow[1] == "CALL":
                        return None
                    in_subroutine = flow[1] == "SUB" or (
                        in_subroutine and flow[1] != "ENDSUB")
                    continue
                if in_subroutine or line.lstrip().startswith("#"):
                    continue
                units = re.search(r"G\s*0*(2[01])(?![\d.])", line)
                if units:
                    return "G" + units[1]
                if re.search(r"[XYZABCUVWIJKR]", line):
                    return None
    except OSError:
        pass
    return None


def _subroutine_folders(datasource):
    """Where LinuxCNC looks for the file of a called subroutine."""
    ini = _ini(datasource)
    if ini is None:
        return []
    config_dir = (getattr(datasource, "config_dir", None)
                  or os.path.dirname(os.getenv("INI_FILE_NAME") or ""))
    folders = [ini.find("DISPLAY", "PROGRAM_PREFIX") or "",
               *(ini.find("RS274NGC", "SUBROUTINE_PATH") or "").split(":")]
    return [os.path.join(config_dir, os.path.expanduser(folder.strip()))
            for folder in ["", *folders]]


def _startup_codes(datasource, unitcode=None):
    """The blocks that bring the parser to the state a program starts from.

    LinuxCNC runs the start-up code once when it starts. The offsets may have
    changed since, so the ones it selects or clears are left out.

    *unitcode* are the units the program selects. The parser does not convert
    the tool offset in effect when the units change, so it gets the offset in
    those units.
    """
    machine_unitcode = _unitcode(datasource)
    unitcode = unitcode or machine_unitcode
    scale = {("G21", "G20"): 1 / 25.4,
             ("G20", "G21"): 25.4}.get((machine_unitcode, unitcode), 1.0)
    offset = ["%s%.8f" % (axis, value if axis in "ABC" else value * scale)
              for axis, value in zip("XYZABCUVW", tool_offset_in_effect(datasource))
              if value]
    # The parser keeps the tool offset of the program it read before. It starts
    # each program at the work zero; the move there tells the canon so.
    codes = [
        unitcode,
        "G49",
        *(["G43.1 " + " ".join(offset)] if offset else []),
        "G0 " + " ".join("%s0" % axis for bit, axis in enumerate("XYZ")
                         if datasource.getAxisMask() & 1 << bit),
        "G80",
    ]
    ini = _ini(datasource)
    if ini is not None:
        codes.append(re.sub(
            r"(?i)G\s*(92\s*\.\s*[1-3]|59\s*\.\s*[1-3]|5[4-9]|49)", "",
            ini.find("RS274NGC", "RS274NGC_STARTUP_CODE") or ""))
    return codes


def tool_offset_in_effect(datasource):
    stat = getattr(getattr(datasource, "_status", None), "stat", None)
    try:
        return tuple(float(value) for value in stat.tool_offset)
    except (AttributeError, TypeError, ValueError):
        return (0.0,) * 9


def _tool_change_moves(datasource):
    """True when a tool change can move the machine without the parser knowing.

    That is the case with a tool change position in the INI file and with an M6
    macro, which usually skips its moves in the preview.
    """
    ini = _ini(datasource)
    if ini is None:
        return True
    return bool(ini.find("EMCIO", "TOOL_CHANGE_POSITION")) or any(
        re.match(r"(?i)\s*M0*6\b", remap)
        for remap in ini.findall("RS274NGC", "REMAP") or ())


def _parameter_file(datasource):
    config_dir = getattr(datasource, "config_dir", None)
    ini = _ini(datasource)
    name = None
    if ini is not None:
        name = ini.find("RS274NGC", "PARAMETER_FILE")

    if config_dir:
        return os.path.join(config_dir, name or "linuxcnc.var")

    ini_file = os.getenv("INI_FILE_NAME") or ""
    return os.path.join(os.path.dirname(ini_file) or ".", name or "linuxcnc.var")
