#    This is a component of AXIS, a front-end for emc
#    Copyright 2004, 2005, 2006 Jeff Epler <jepler@unpythonic.net>
#
#    This program is free software; you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation; either version 2 of the License, or
#    (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.
#
#    You should have received a copy of the GNU General Public License
#    along with this program; if not, write to the Free Software
#    Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

import gcode
import linuxcnc
import math

from PySide6.QtCore import Signal, QObject

from qtpyvcp.utilities import logger
LOG = logger.getLogger(__name__)

# Tool table entry field names, matching rs274.interpret.Tool and the newer
# LinuxCNC stat.tool_table layout.  Offsets are in machine units.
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

# A namedtuple subclass is still a 14-item tuple for the legacy binding,
# while also exposing the named fields to callers/tests.
_LegacyTool = __import__('collections').namedtuple(
    'Tool',
    _LEGACY_STAT_FIELD_NAMES,
    defaults=(-1,) + (0.0,) * 12 + (0,),
)

_ToolEntry = __import__('collections').namedtuple(
    'ToolEntry',
    TOOL_FIELD_NAMES,
    defaults=(-1,) + (0.0,) * 12 + (0, -1),
)

try:
    from rs274.interpret import Tool as _Rs274Tool
except (ImportError, AttributeError):  # older LinuxCNC without named tools
    _Rs274Tool = None


def has_named_tool_api():
    """Return True when the running LinuxCNC expects named tool entries."""
    return _Rs274Tool is not None


def tool_entry_from_stat(entry, index=-1):
    """Normalise a ``stat.tool_table`` entry into a :class:`ToolEntry`.

    Accepts new named entries (``id``/``pocketno`` attributes), old-style
    14-tuples, new-style 15-tuples, or mappings.  *index* supplies the pocket
    number for entries that do not carry one.
    """
    if isinstance(entry, _ToolEntry):
        return entry

    if hasattr(entry, 'id') and hasattr(entry, 'pocketno'):
        return _ToolEntry(*(getattr(entry, name) for name in TOOL_FIELD_NAMES))

    if isinstance(entry, dict):
        data = dict(entry)
        if 'id' not in data and 'toolno' in data:
            data['id'] = data.pop('toolno')
        if 'pocketno' not in data:
            data['pocketno'] = index
        defaults = _ToolEntry._field_defaults
        return _ToolEntry(**{
            name: data.get(name, defaults[name]) for name in TOOL_FIELD_NAMES
        })

    try:
        seq = tuple(entry)
    except TypeError:
        return _ToolEntry()

    if len(seq) >= 15:
        # New stat.tool_table layout equals the rs274.interpret.Tool fields.
        return _ToolEntry(*seq[:15])
    if len(seq) >= 14:
        # Old stat.tool_table layout has no pocketno; use the table index.
        values = dict(zip(_LEGACY_STAT_FIELD_NAMES, seq[:14]))
        values.setdefault('pocketno', index)
        return _ToolEntry(**values)

    return _ToolEntry()


def canon_tool(tool):
    """Return *tool* in the shape the running LinuxCNC ``gcode`` expects."""
    if not isinstance(tool, _ToolEntry):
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
    return canon_tool(_ToolEntry())


class BaseCanon(QObject):
    def __init__(self):

        self.feedrate = 1
        self.dwell_time = 0

        self.seq_num = -1
        self.last_pos = (0,) * 9

        # G90/G91 tracking. The preview interpreter always starts at 0, so a
        # program that never commands an absolute position (G91 throughout)
        # describes a path relative to an unknown start. position_anchored
        # goes True as soon as motion happens in G90, meaning the coordinates
        # from then on are genuinely absolute and must not be re-anchored.
        self.distance_mode = None
        self.position_anchored = False

        self.first_move = True
        self.in_arc = False
        self.path_initialized = False
        self.suppress = 0

        self.plane = 1
        self.arcdivision = 64

        # extents
        self.min_extents = [9e99, 9e99, 9e99]
        self.max_extents = [-9e99, -9e99, -9e99]
        self.min_extents_notool = [9e99, 9e99, 9e99]
        self.max_extents_notool = [-9e99, -9e99, -9e99]

        # tool length offsets
        self.tlo_x = 0.0
        self.tlo_y = 0.0
        self.tlo_z = 0.0
        self.tlo_a = 0.0
        self.tlo_b = 0.0
        self.tlo_c = 0.0
        self.tlo_u = 0.0
        self.tlo_v = 0.0
        self.tlo_w = 0.0

        self.tool_offsets = (0.0,) * 9

        # G92/G52 offsets
        self.g92_offset_x = 0.0
        self.g92_offset_y = 0.0
        self.g92_offset_z = 0.0
        self.g92_offset_a = 0.0
        self.g92_offset_b = 0.0
        self.g92_offset_c = 0.0
        self.g92_offset_u = 0.0
        self.g92_offset_v = 0.0
        self.g92_offset_w = 0.0

        # g5x offsets
        self.g5x_offset_x = 0.0
        self.g5x_offset_y = 0.0
        self.g5x_offset_z = 0.0
        self.g5x_offset_a = 0.0
        self.g5x_offset_b = 0.0
        self.g5x_offset_c = 0.0
        self.g5x_offset_u = 0.0
        self.g5x_offset_v = 0.0
        self.g5x_offset_w = 0.0

        # XY rotation (degrees)
        self.rotation_xy = 0
        self.rotation_cos = 1
        self.rotation_sin = 0

    def add_path_point(self, line_type, start_point, end_point):
        pass

    def comment(self, msg):
        pass

    def message(self, msg):
        pass

    def check_abort(self):
        pass

    def next_line(self, st):
        # state attributes
        # 'block', 'cutter_side', 'distance_mode', 'feed_mode', 'feed_rate',
        # 'flood', 'gcodes', 'mcodes', 'mist', 'motion_mode', 'origin', 'units',
        # 'overrides', 'path_mode', 'plane', 'retract_mode', 'sequence_number',
        # 'speed', 'spindle', 'stopping', 'tool_length_offset', 'toolchange',
        self.state = st
        self.seq_num = self.state.sequence_number
        # 900 == G90 (absolute), 910 == G91 (incremental)
        self.distance_mode = getattr(st, 'distance_mode', None)


    def calc_extents(self):
        self.min_extents, self.max_extents, self.min_extents_notool, \
        self.max_extents_notool = gcode.calc_extents(self.arcfeed, self.feed, self.traverse)

    DISTANCE_MODE_ABSOLUTE = 900

    def rotate_and_translate(self, x, y, z, a, b, c, u, v, w):
        # Reached only from motion callbacks, so a G90 block here means the
        # resulting position is absolute and the path no longer floats.
        if self.distance_mode == self.DISTANCE_MODE_ABSOLUTE:
            self.position_anchored = True

        x += self.g92_offset_x
        y += self.g92_offset_y
        z += self.g92_offset_z
        a += self.g92_offset_a
        b += self.g92_offset_b
        c += self.g92_offset_c
        u += self.g92_offset_u
        v += self.g92_offset_v
        w += self.g92_offset_w
        
        if self.rotation_xy:
            rotx = x * self.rotation_cos - y * self.rotation_sin
            roty = x * self.rotation_sin + y * self.rotation_cos
            x, y = rotx, roty
        
        x += self.g5x_offset_x
        y += self.g5x_offset_y
        z += self.g5x_offset_z
        a += self.g5x_offset_a
        b += self.g5x_offset_b
        c += self.g5x_offset_c
        u += self.g5x_offset_u
        v += self.g5x_offset_v
        w += self.g5x_offset_w

        return [x, y, z, a, b, c, u, v, w]

    def set_g5x_offset(self, index, x, y, z, a, b, c, u, v, w):
        self.g5x_offset_x = x
        self.g5x_offset_y = y
        self.g5x_offset_z = z
        self.g5x_offset_a = a
        self.g5x_offset_b = b
        self.g5x_offset_c = c
        self.g5x_offset_u = u
        self.g5x_offset_v = v
        self.g5x_offset_w = w

    def set_g92_offset(self, x, y, z, a, b, c, u, v, w):
        self.g92_offset_x = x
        self.g92_offset_y = y
        self.g92_offset_z = z
        self.g92_offset_a = a
        self.g92_offset_b = b
        self.g92_offset_c = c
        self.g92_offset_u = u
        self.g92_offset_v = v
        self.g92_offset_w = w

    def set_xy_rotation(self, rotation):
        self.rotation_xy = rotation
        theta = math.radians(rotation)
        self.rotation_cos = math.cos(theta)
        self.rotation_sin = math.sin(theta)

    def tool_offset(self, xo, yo, zo, ao, bo, co, uo, vo, wo):
        self.first_move = True
        self.path_initialized = False
        x, y, z, a, b, c, u, v, w = self.last_pos

        self.last_pos = (
            x - xo + self.tlo_x, y - yo + self.tlo_y, z - zo + self.tlo_z,
            a - ao + self.tlo_a, b - bo + self.tlo_b, c - co + self.tlo_c,
            u - uo + self.tlo_u, v - vo + self.tlo_v, w - wo + self.tlo_w)

        self.tlo_x = xo
        self.tlo_y = yo
        self.tlo_z = zo
        self.tlo_a = ao
        self.tlo_b = bo
        self.tlo_c = co
        self.tlo_u = uo
        self.tlo_v = vo
        self.tlo_w = wo

        self.tool_offsets = xo, yo, zo, ao, bo, co, uo, vo, wo

    def set_spindle_rate(self, speed):
        pass

    def set_feed_rate(self, feed_rate):
        self.feedrate = feed_rate / 60.

    def select_plane(self, plane):
        pass

    def set_traverse_rate(self, traverse_rate):
        pass

    def set_feed_mode(self, mode):
        pass

    def change_tool(self, pocket):
        self.first_move = True
        self.path_initialized = False

    def get_tool(self, pocket):
        return default_tool_for_canon()

    def straight_traverse(self, x, y, z, a, b, c, u, v, w):
        if self.suppress > 0:
            return

        pos = self.rotate_and_translate(x, y, z, a, b, c, u, v, w)
        if not self.path_initialized:
            self.path_initialized = True
            self.first_move = False
            self.last_pos = pos
            return
        if not self.first_move:
            self.add_path_point('traverse', self.last_pos, pos)
        else:
            # Suppress only the first discontinuity move (e.g. after tool
            # change/tool offset), then resume normal rapid plotting so
            # subsequent rapids stay visually connected.
            self.first_move = False

        self.last_pos = pos

    def rigid_tap(self, x, y, z):
        if self.suppress > 0:
            return

        pos = self.rotate_and_translate(x, y, z, 0, 0, 0, 0, 0, 0)[:3]
        pos += self.last_pos[3:]

        if not self.path_initialized:
            self.path_initialized = True
            self.first_move = False
            self.last_pos = pos
            return

        self.first_move = False

        self.add_path_point('feed', self.last_pos, pos)
        self.last_pos = pos

    def set_plane(self, plane):
        self.plane = plane

    def arc_feed(self, end_x, end_y, center_x, center_y, rot, end_z, a, b, c, u, v, w):
        if self.suppress > 0:
            return

        if not self.path_initialized:
            # Initial machine position is unknown in preview; seed without
            # creating unprovable geometry.
            self.path_initialized = True
            self.first_move = False
            self.last_pos = self.rotate_and_translate(end_x, end_y, end_z, a, b, c, u, v, w)
            return

        self.first_move = False
        self.in_arc = True
        try:
            # this self.lo goes straight into the c code, cannot be changed
            self.lo = tuple(self.last_pos)
            segs = gcode.arc_to_segments(self, end_x, end_y, center_x, center_y,
                                         rot, end_z, a, b, c, u, v, w, self.arcdivision)
            self.straight_arcsegments(segs)
        finally:
            self.in_arc = False

    def straight_arcsegments(self, segs):
        self.first_move = False
        last_pos = self.last_pos
        for pos in segs:
            self.add_path_point('arcfeed', last_pos, pos)
            last_pos = pos
        self.last_pos = last_pos

    def straight_feed(self, x, y, z, a, b, c, u, v, w):
        if self.suppress > 0:
            return

        pos = self.rotate_and_translate(x, y, z, a, b, c, u, v, w)

        if not self.path_initialized:
            self.path_initialized = True
            self.first_move = False
            self.last_pos = pos
            return

        self.first_move = False

        self.add_path_point('feed', self.last_pos, pos)
        self.last_pos = pos

    straight_probe = straight_feed

    def user_defined_function(self, i, p, q):
        if self.suppress > 0:
            return

        self.add_path_point('user', self.last_pos, self.last_pos)

    def dwell(self, arg):
        LOG.debug(f"--------- dwell: {arg}s ---------")
        if self.suppress > 0:
            return

        self.dwell_time += arg
        self.add_path_point('dwell', self.last_pos, self.last_pos)

    def get_external_angular_units(self):
        return 1.0

    def get_external_length_units(self):
        return 1.0

    def get_axis_mask(self):
        return 0

    def get_block_delete(self):
        return 0
    


class StatCanon(BaseCanon):
    def __init__(self, geometry='XYZ', random=False, stat=None):
        super(StatCanon, self).__init__()

        self.geometry = geometry
        self.random = random

        self.stat = stat or linuxcnc.stat()
        self.stat.poll()

        # Tool table keyed by tool number (not table index); entries without
        # a tool number (id == -1) are placeholders and skipped.
        self.tools = {}
        for index, raw in enumerate(self.stat.tool_table):
            entry = tool_entry_from_stat(raw, index=index)
            if entry.id != -1:
                self.tools[int(entry.id)] = entry
        self.spindle_tool = getattr(self.stat, 'tool_in_spindle', 0) or 0

    def change_tool(self, toolno):
        toolno = int(toolno)
        new = self.tools.get(toolno)
        if self.random and new is not None and toolno != self.spindle_tool:
            old = self.tools.get(self.spindle_tool)
            if old is not None:
                self.tools[old.id] = old._replace(pocketno=new.pocketno)
            self.tools[toolno] = new._replace(pocketno=0)
        self.spindle_tool = toolno

    def set_tool_number(self, toolno):
        """M61: record the spindle tool without changing the tool table."""
        self.spindle_tool = int(toolno)

    def set_tool_table_entry(self, toolno, **values):
        """Apply a G10 tool-table edit for later get_tool() lookups."""
        toolno = int(toolno)
        tool = self.tools.get(toolno, _ToolEntry(id=toolno))
        self.tools[toolno] = tool._replace(**values)

    def get_tool(self, toolno):
        try:
            toolno = int(toolno)
        except (TypeError, ValueError):
            return canon_tool(_ToolEntry())
        return canon_tool(self.tools.get(toolno, _ToolEntry()))

    def get_tool_in_spindle(self):
        """Return the spindle tool number."""
        return int(self.spindle_tool)

    def get_selected_tool(self):
        """Return the prepped tool number (M61 pending)."""
        return int(getattr(self.stat, 'tool_prepped', 0) or 0)

    def get_external_angular_units(self):
        return self.stat.angular_units or 1.0

    def get_external_length_units(self):
        return self.stat.linear_units or 1.0

    def get_axis_mask(self):
        return self.stat.axis_mask

    def get_block_delete(self):
        return self.stat.block_delete


class PrintCanon(BaseCanon):
    def set_g5x_offset(self, *args):
        pass

    def set_g92_offset(self, *args):
        pass

    def next_line(self, state):
        self.state = state

    def set_plane(self, plane):
        pass

    def set_feed_rate(self, arg):
        pass

    def comment(self, arg):
        pass

    def straight_traverse(self, *args):
        pass

    def straight_feed(self, *args):
        pass

    def dwell(self, arg):
        pass

    def arc_feed(self, *args):
        pass

    def get_axis_mask(self):
        return 7  # XYZ


    def change_tool(self, pocket):
        pass

    def next_line(self, st):
        # state attributes
        # 'block', 'cutter_side', 'distance_mode', 'feed_mode', 'feed_rate',
        # 'flood', 'gcodes', 'mcodes', 'mist', 'motion_mode', 'origin', 'units',
        # 'overrides', 'path_mode', 'plane', 'retract_mode', 'sequence_number',
        # 'speed', 'spindle', 'stopping', 'tool_length_offset', 'toolchange',
        self.state = st
