"""Compatibility helpers for the LinuxCNC canon ``get_tool()`` protocol.

Newer LinuxCNC (commit 8d62d08239, Nov 2026) reads the result of
``canon.get_tool(toolno)`` by attribute name and expects an
``rs274.interpret.Tool`` (or a named ``stat.tool_table`` entry).  Older
builds read a positional 14-tuple laid out as
``(toolno, x, y, z, a, b, c, u, v, w, diameter, frontangle, backangle,
orientation)``.

Internally the canon code uses :class:`ToolEntry` (new field names) and
converts to whichever shape the running LinuxCNC binding expects.
"""

from collections import namedtuple
from collections.abc import Mapping

TOOL_FIELD_NAMES = (
    'id',
    'xoffset', 'yoffset', 'zoffset',
    'aoffset', 'boffset', 'coffset',
    'uoffset', 'voffset', 'woffset',
    'diameter', 'frontangle', 'backangle',
    'orientation', 'pocketno',
)

# Legacy stat.tool_table entries have the same fields minus pocketno.
_LEGACY_STAT_FIELD_NAMES = TOOL_FIELD_NAMES[:-1]

ToolEntry = namedtuple(
    'ToolEntry',
    TOOL_FIELD_NAMES,
    defaults=(-1,) + (0.0,) * 12 + (0, -1),
)

# A namedtuple subclass is still a 14-item tuple for the legacy binding, while
# also exposing the named fields to callers/tests.
_LegacyTool = namedtuple(
    'Tool',
    _LEGACY_STAT_FIELD_NAMES,
    defaults=(-1,) + (0.0,) * 12 + (0,),
)

try:
    from rs274.interpret import Tool as _Rs274Tool
except (ImportError, AttributeError):  # older LinuxCNC without named tools
    _Rs274Tool = None


def has_named_tool_api():
    """Return True when the running LinuxCNC expects named tool entries."""
    return _Rs274Tool is not None


def tool_key(entry, row):
    """The number the running LinuxCNC uses to ask for this tool.

    Builds with named tools ask by tool number. Older ones, 2.9 included, ask
    by the row of the tool table, which differs from the tool number as soon as
    the table skips one. Row 0 is the tool in the spindle.
    """
    return int(entry.id) if has_named_tool_api() else row


def put_in_spindle(tools, row):
    """Follow a tool change in a table that is asked for by row."""
    tools.pop(0, None)
    if row in tools:
        tools[0] = tools[row]


def tool_offsets_in_inches(tool, length_units):
    """A tool's nine offsets in the inches the parser hands to a canon.

    *length_units* are the machine's units per millimeter. No tool has no
    offsets.
    """
    if tool is None:
        return (0.0,) * 9
    scale = 1.0 / (25.4 * length_units)
    offsets = tool_entry_from_stat(tool)[1:10]
    return tuple(float(value) * (1.0 if 3 <= axis <= 5 else scale)
                 for axis, value in enumerate(offsets))


def make_tool(**values):
    """Build a :class:`ToolEntry` from named-field overrides."""
    unknown = set(values) - set(TOOL_FIELD_NAMES)
    if unknown:
        raise TypeError("unknown tool field(s): %s" % ", ".join(sorted(unknown)))
    return ToolEntry(**values)


def tool_entry_from_stat(entry, index=-1):
    """Normalise a ``stat.tool_table`` entry into a :class:`ToolEntry`.

    Accepts new named entries (``id``/``pocketno`` attributes), old-style
    14-tuples, new-style 15-tuples, or mappings.  *index* supplies the pocket
    number for entries that do not carry one.
    """
    if isinstance(entry, ToolEntry):
        return entry

    if hasattr(entry, 'id') and hasattr(entry, 'pocketno'):
        return ToolEntry(*(getattr(entry, name) for name in TOOL_FIELD_NAMES))

    if isinstance(entry, Mapping):
        data = dict(entry)
        if 'id' not in data and 'toolno' in data:
            data['id'] = data.pop('toolno')
        if 'pocketno' not in data:
            data['pocketno'] = index
        defaults = ToolEntry._field_defaults
        return ToolEntry(**{
            name: data.get(name, defaults[name]) for name in TOOL_FIELD_NAMES
        })

    try:
        seq = tuple(entry)
    except TypeError:
        return ToolEntry()

    if len(seq) >= 15:
        # New stat.tool_table layout equals the rs274.interpret.Tool fields.
        return ToolEntry(*seq[:15])
    if len(seq) >= 14:
        # Old stat.tool_table layout has no pocketno; use the table index.
        values = dict(zip(_LEGACY_STAT_FIELD_NAMES, seq[:14]))
        values.setdefault('pocketno', index)
        return ToolEntry(**values)

    return ToolEntry()


def canon_tool(tool):
    """Return *tool* in the shape the running LinuxCNC ``gcode`` expects."""
    if not isinstance(tool, ToolEntry):
        tool = tool_entry_from_stat(tool)

    if _Rs274Tool is not None:
        return _Rs274Tool(*tool)

    # Legacy layout: toolno, nine offsets, diameter, angles, orientation.
    return _LegacyTool(
        int(tool.id),
        tool.xoffset, tool.yoffset, tool.zoffset,
        tool.aoffset, tool.boffset, tool.coffset,
        tool.uoffset, tool.voffset, tool.woffset,
        tool.diameter, tool.frontangle, tool.backangle,
        int(tool.orientation),
    )


def default_tool_for_canon():
    """Return the "not in tool table" entry for the running LinuxCNC."""
    return canon_tool(ToolEntry())
