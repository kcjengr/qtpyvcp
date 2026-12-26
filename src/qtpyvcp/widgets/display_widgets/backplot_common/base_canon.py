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
from .tool_compat import (
    ToolEntry,
    canon_tool,
    default_tool_for_canon,
    has_named_tool_api,
    put_in_spindle,
    tool_entry_from_stat,
    tool_key,
    tool_offsets_in_inches,
)
LOG = logger.getLogger(__name__)

# LineCode.block of a line with G53, G28 or G30
MACHINE_POSITION_CODES = (530, 280, 300)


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

        self.placed = False
        # X, Y and Z: what the program has told about the position so far
        self.axis_known = [False] * 3
        self.axis_moved = [False] * 3

        # Tells the lines with a G53, G28 or G30 from the text of the program
        self.machine_lines = None
        # The moves of the line being read, or None for a tool change among them
        self._open_moves = []
        # X, Y and Z: still where a move in machine coordinates has put it
        self._at_machine_position = [False] * 3

        # tool length offsets
        self.tool_offsets = (0.0,) * 9
        # The length of the tool in the spindle, also while G49 is active.
        self.tip_offsets = (0.0,) * 9
        # The offsets of the tool just changed to, as the tool table gives them.
        self.table_offsets = (0.0,) * 9
        self.tool_changed = False
        # A tool change can leave the machine somewhere the parser does not know.
        self.tool_change_moves = True
        self.starting_tool = True
        self.starting_tool_used = False
        self.tool_lengths_used = False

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
        # Rotation of the work offset, for canons that leave it out of the path
        self.wcs_rotation = 0.0

    def add_path_point(self, line_type, start_point, end_point, known_start=False):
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
        finished_line, self.seq_num = self.seq_num, self.state.sequence_number
        self._close_line(finished_line, st.block)
        # 900 == G90 (absolute), 910 == G91 (incremental)
        self.distance_mode = getattr(st, 'distance_mode', None)

        # The state shows the modes the previous block ended with.
        if self.distance_mode == self.DISTANCE_MODE_ABSOLUTE:
            self.axis_known = [known or moved for known, moved
                               in zip(self.axis_known, self.axis_moved)]
        self.axis_moved = [False] * 3

    def _close_line(self, line_number, last_block_code):
        """Work out which rapids of a finished line are machine moves.

        The state tells the G53, G28 or G30 of the block executed last. When
        lines without a callback came in between, the text of the program tells.
        """
        if not self._open_moves:
            return
        machine = (
            line_number == -1  # LinuxCNC's own move to the tool change height
            or last_block_code in MACHINE_POSITION_CODES
            or (self.seq_num != line_number + 1
                and self.machine_lines is not None
                and self.machine_lines(line_number, self.seq_num)))
        for move in self._open_moves:
            if move is None:
                self._at_machine_position = [True] * 3
                continue
            moved, rapid, line = move
            if line is not None and (machine or any(self._at_machine_position)):
                self.mark_machine_move(line)
            if not rapid:
                self._at_machine_position = [False] * 3
            self._at_machine_position = [
                machine if has_moved else before for has_moved, before
                in zip(moved, self._at_machine_position)]
        self._open_moves = []

    def close_last_line(self):
        finished_line, self.seq_num = self.seq_num, -1
        self._close_line(finished_line, -1)

    def mark_machine_move(self, line):
        """*line* is what add_path_point() returned for a rapid to, at or from
        a position in machine coordinates."""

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

    # -- position -----------------------------------------------------------

    def position_known(self):
        return all(self.axis_known)

    def move_to(self, pos, rapid=False, line=None):
        """Note the new position. *line* is the drawn line of a rapid.

        An axis is known once an absolute move has taken it away from where the
        parser starts.
        """
        moves = [abs(pos[i] - self.last_pos[i]) > 1e-6 for i in range(3)]
        self._open_moves.append((moves, rapid, line))
        self.axis_moved = [moved or now for moved, now
                           in zip(self.axis_moved, moves)]
        if self.seq_num == -1:
            # LinuxCNC's own move to the tool change height.
            self.axis_known[2] = True
        self.path_initialized = True
        self.last_pos = tuple(pos)

    def _turned(self, x, y, angle):
        cosine, sine = math.cos(angle), math.sin(angle)
        return x * cosine - y * sine, x * sine + y * cosine

    def _machine_xy(self):
        """Where the machine really stands. The rotation of a work offset can be
        left out of the path, so it must come in when that offset changes."""
        x, y = self._turned(self.last_pos[0] - self.g5x_offset_x,
                            self.last_pos[1] - self.g5x_offset_y,
                            self.wcs_rotation)
        return x + self.g5x_offset_x, y + self.g5x_offset_y

    def _set_machine_xy(self, machine):
        x, y = self._turned(machine[0] - self.g5x_offset_x,
                            machine[1] - self.g5x_offset_y,
                            -self.wcs_rotation)
        self.last_pos = (x + self.g5x_offset_x, y + self.g5x_offset_y,
                         *self.last_pos[2:])

    def moved(self, point, tool_from, tool_to):
        """The same machine position with another tool length."""
        delta = [a - b for a, b in zip(tool_from, tool_to)]
        delta[0], delta[1] = self._turned(delta[0], delta[1], -self.wcs_rotation)
        return tuple(value + change for value, change in zip(point, delta))

    def set_g5x_offset(self, index, x, y, z, a, b, c, u, v, w):
        machine = self._machine_xy()
        self.g5x_offset_x = x
        self.g5x_offset_y = y
        self.g5x_offset_z = z
        self.g5x_offset_a = a
        self.g5x_offset_b = b
        self.g5x_offset_c = c
        self.g5x_offset_u = u
        self.g5x_offset_v = v
        self.g5x_offset_w = w
        self._set_machine_xy(machine)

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

    def tool_offset(self, *offsets):
        self.path_initialized = False
        # The machine stands still, so the program's position changes.
        self.last_pos = self.moved(self.last_pos, self.tool_offsets, offsets)
        self.tool_offsets = offsets
        # Before the loader's move this is the offset already in effect.
        self.starting_tool = self.starting_tool and not self.placed

        # G49 takes the length out of the program, not off the tool.
        if any(offsets):
            self.tip_offsets = offsets
            self.tool_lengths_used = True
            self.move_approach_to_tip()

    def settle_tool(self):
        """Lines are drawn at the tip of the tool.

        The program normally applies a new tool's length (G43) before it cuts.
        If it does not, the offset of the previous tool is still in effect and
        the tool table tells the length. Without any offset in effect the
        program does not use tool lengths.
        """
        if self.tool_changed:
            self.tip_offsets = (self.table_offsets if any(self.tool_offsets)
                                else self.tool_offsets)
            self.move_approach_to_tip()

    def move_approach_to_tip(self):
        self.tool_changed = False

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
        self.settle_tool()
        self.tool_changed = True
        self.starting_tool = False
        self.path_initialized = False
        if self.tool_change_moves:
            self.axis_known = [False] * 3
            self.axis_moved = [False] * 3
            self._open_moves.append(None)

    def get_tool(self, pocket):
        return default_tool_for_canon()

    def _hidden(self):
        # LinuxCNC hides its own moves to the tool change position.
        return self.suppress > (1 if self.seq_num == -1 else 0)

    def _line_to(self, line_type, pos):
        # Without a known position the first move only tells where the next one
        # starts.
        known_start = self.position_known()
        if (known_start or self.path_initialized) and not self._hidden():
            return self.add_path_point(line_type, self.last_pos, pos, known_start)
        return None

    def straight_traverse(self, x, y, z, a, b, c, u, v, w):
        pos = self.rotate_and_translate(x, y, z, a, b, c, u, v, w)
        if not self.placed:
            # The loader's move to where the parser starts, wherever the
            # machine really is.
            self.placed = True
            self.position_anchored = False
            self.last_pos = tuple(pos)
            return
        line = self._line_to('traverse', pos)
        self.move_to(pos, rapid=True, line=line)

    def rigid_tap(self, x, y, z):
        self.settle_tool()
        pos = self.rotate_and_translate(x, y, z, 0, 0, 0, 0, 0, 0)[:3]
        pos += self.last_pos[3:]
        self._line_to('feed', pos)
        # The tap comes back out, so the position stays the same.
        known_start = self.position_known()
        if (known_start or self.path_initialized) and not self._hidden():
            self.add_path_point('feed', pos, self.last_pos, known_start)

    def set_plane(self, plane):
        self.plane = plane

    def arc_feed(self, end_x, end_y, center_x, center_y, rot, end_z, a, b, c, u, v, w):
        self.settle_tool()
        if not self.path_initialized and not self.position_known():
            # Initial machine position is unknown in preview; seed without
            # creating unprovable geometry.
            self.move_to(self.rotate_and_translate(end_x, end_y, end_z, a, b, c, u, v, w))
            return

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
        known_start = self.position_known()
        last_pos = self.last_pos
        for pos in segs:
            if not self._hidden():
                self.add_path_point('arcfeed', last_pos, pos, known_start)
            last_pos = pos
        self.move_to(last_pos)

    def straight_feed(self, x, y, z, a, b, c, u, v, w):
        self.settle_tool()
        pos = self.rotate_and_translate(x, y, z, a, b, c, u, v, w)
        self._line_to('feed', pos)
        self.move_to(pos)

    straight_probe = straight_feed

    def user_defined_function(self, i, p, q):
        if self._hidden():
            return

        self.add_path_point('user', self.last_pos, self.last_pos, self.position_known())

    def dwell(self, arg):
        LOG.debug(f"--------- dwell: {arg}s ---------")
        if self._hidden():
            return

        self.dwell_time += arg
        self.add_path_point('dwell', self.last_pos, self.last_pos, self.position_known())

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

        # Tool table keyed the way LinuxCNC asks for it (see tool_key());
        # entries without a tool number (id == -1) are placeholders and skipped.
        self.tools = {}
        for index, raw in enumerate(self.stat.tool_table):
            entry = tool_entry_from_stat(raw, index=index)
            if entry.id != -1:
                self.tools[tool_key(entry, index)] = entry
        self.spindle_tool = getattr(self.stat, 'tool_in_spindle', 0) or 0

    def change_tool(self, toolno):
        super().change_tool(toolno)
        toolno = int(toolno)
        self.table_offsets = tool_offsets_in_inches(
            self.tools.get(toolno), self.get_external_length_units())
        if not has_named_tool_api():
            put_in_spindle(self.tools, toolno)
            return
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
        tool = self.tools.get(toolno, ToolEntry(id=toolno))
        self.tools[toolno] = tool._replace(**values)

    def get_tool(self, toolno):
        try:
            toolno = int(toolno)
        except (TypeError, ValueError):
            return canon_tool(ToolEntry())
        return canon_tool(self.tools.get(toolno, ToolEntry()))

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
