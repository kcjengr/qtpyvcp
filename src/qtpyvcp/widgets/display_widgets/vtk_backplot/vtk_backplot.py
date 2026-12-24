"""The backplot under its old name.

Screens built before the Qt Quick 3D backplot name their plotter ``VTKBackPlot``
in Python and in their .ui files. The name stays available so those screens keep
opening; it is the same widget as ``Qt3D0`` and does not use VTK.

Some of those screens also read the program and machine boxes from the VTK
actors that used to draw them, for example to frame a job before cutting. The
same three attributes are kept here, with only the two calls they need.
"""

import numpy as np
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QSizePolicy

from qtpyvcp.widgets.display_widgets.qtquick3d_backplot.qtquick3d_backplot import Qt3D0


class _BoundsBox:
    """Size and visibility of a box, read the way a VTK actor is read."""

    def __init__(self, bounds, visible):
        self._bounds = tuple(float(value) for value in bounds)
        self._visible = bool(visible)

    def GetBounds(self):
        """xmin, xmax, ymin, ymax, zmin, zmax in machine units."""
        return self._bounds

    def GetXAxisVisibility(self):
        return int(self._visible)


class VTKBackPlot(Qt3D0):

    # Screens that set no background colour of their own were drawn on black.
    DEFAULT_BACKGROUND = "#000000"

    def __init__(self, parent=None):
        super().__init__(parent)
        # The VTK plotter took whatever room its screen had left over.
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)

    def sizeHint(self):
        return QSize(400, 400)

    @property
    def active_wcs_index(self):
        return self._active_wcs_index

    @property
    def program_bounds_actors(self):
        """The box around the program, for each work offset it uses."""
        limits = {}
        for row in self.path_groups.rows():
            low, high = row.world_bounds()
            if row.wcs_index in limits:
                low = np.minimum(low, limits[row.wcs_index][0])
                high = np.maximum(high, limits[row.wcs_index][1])
            limits[row.wcs_index] = (low, high)
        return {
            index: _BoundsBox(np.column_stack(pair).ravel(),
                              self.plot_data.programBoundsVisible)
            for index, pair in limits.items()}

    @property
    def machine_actor(self):
        limits = self._axis_limits()
        if limits is None:
            return None
        return _BoundsBox(limits, self.plot_data.machineBoundsVisible)
