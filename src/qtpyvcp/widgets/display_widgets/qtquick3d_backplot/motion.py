"""Where the head, the table and the work are drawn for a machine position.

``[VTK]`` in the INI file says for every axis whether it moves the head or the
table. An axis that moves the table leaves the tool where it is and moves the
table the other way, together with the work and everything drawn on it: the
program, its box, the work offsets and the live trail. All of those keep their
machine coordinates and are placed by one matrix, so a moving table never
rebuilds a line.
"""

import numpy as np

from .machine import AXES, LINEAR_AXES, ROTARY_AXES, moved_by, turned_about


class MachineMotion:
    """Turns a machine position into the movement of the parts drawn."""

    def __init__(self, owners=None, pivots=None):
        """*owners* maps an axis letter to ``head`` or ``table``; *pivots* maps
        a rotary axis to the point it turns about, in machine coordinates."""
        owners, pivots = owners or {}, pivots or {}
        self._table = frozenset(
            axis for axis in AXES if owners.get(axis) == "table")
        # The path reader does not turn a program about an axis without a
        # pivot, so the work is not turned about it either.
        self._pivots = {
            axis: tuple(float(value) for value in pivots[axis][:3])
            for axis in ROTARY_AXES
            if axis in self._table and pivots.get(axis) is not None}
        # How far each axis moves the parts it drives.
        self.travel = dict.fromkeys(AXES, 0.0)
        # Where the head is.
        self.head = (0.0, 0.0, 0.0)
        # How far the table has moved, and with it the box of the axis limits.
        self.shift = (0.0, 0.0, 0.0)
        # Places the work: from machine coordinates to where it is drawn.
        self.work = np.eye(4)

    @property
    def moves_table(self):
        return bool(self._table)

    @property
    def slides_table(self):
        """True when the table moves along X, Y or Z."""
        return any(axis in self._table for axis in LINEAR_AXES)

    def move_to(self, position):
        """Go to a machine position; returns True when anything has moved."""
        travel = dict.fromkeys(AXES, 0.0)
        travel.update(zip(AXES, map(float, position)))
        for axis in self._table:
            travel[axis] = -travel[axis]
        if travel == self.travel:
            return False
        self.travel = travel
        if not self._table:
            self.head = tuple(travel[axis] for axis in LINEAR_AXES)
            return True
        self.head = tuple(0.0 if axis in self._table else travel[axis]
                          for axis in LINEAR_AXES)
        self.shift = tuple(travel[axis] if axis in self._table else 0.0
                           for axis in LINEAR_AXES)
        work = moved_by(self.shift)
        for axis, pivot in self._pivots.items():
            work = work @ turned_about(axis, travel[axis], pivot)
        self.work = work
        return True

    def on_work(self, point):
        """The machine coordinates, on the work, of a point as drawn."""
        if not self._table:
            return tuple(map(float, point))
        return tuple(((np.asarray(point, dtype=float) - self.work[:3, 3])
                      @ self.work[:3, :3]).tolist())

    def drawn(self, point):
        """Where a point on the work is drawn."""
        return tuple(self.work[:3, :3] @ np.asarray(point, dtype=float)
                     + self.work[:3, 3])

    def drawn_work_box(self, bounds):
        """Upright box around a box ``(xmin, xmax, ymin, ...)`` on the work."""
        if bounds is None or not self._table:
            return bounds
        corners = np.array([self.drawn((x, y, z)) for x in bounds[0:2]
                            for y in bounds[2:4] for z in bounds[4:6]])
        low, high = corners.min(axis=0), corners.max(axis=0)
        return tuple(float(value) for pair in zip(low, high) for value in pair)

    def drawn_limits_box(self, bounds):
        """The box of the axis limits where the table has taken it."""
        if bounds is None:
            return None
        return tuple(value + self.shift[index // 2]
                     for index, value in enumerate(bounds))
