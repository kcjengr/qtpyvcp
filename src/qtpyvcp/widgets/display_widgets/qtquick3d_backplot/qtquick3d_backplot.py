"""LinuxCNC backplot rendered with Qt Quick 3D.

The parser, coordinate normalization, work-coordinate paths, and segment
bookkeeping come from ``backplot_common``.  This widget owns the Qt Quick host
and converts those arrays to QQuick3DGeometry buffers; it does not import or
depend on Qt3D.
"""

import math
import os
from collections import deque
from itertools import chain
from time import perf_counter

import numpy as np
from PySide6.QtCore import Property, QObject, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QGuiApplication, QQuaternion, QVector3D
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget
from shiboken6 import isValid

import linuxcnc
from qtpyvcp.utilities import logger
from qtpyvcp.utilities.settings import connectSetting, getSetting
from qtpyvcp.widgets import VCPWidget
from qtpyvcp.widgets.base_widgets.base_widget import reset_to
from qtpyvcp.widgets.display_widgets.backplot_common import (
    DEFAULT_ROLE_COLORS,
    load_geometry,
    program_setup,
    tool_offset_in_effect,
)
from qtpyvcp.widgets.display_widgets.backplot_common.linuxcnc_datasource import (
    LinuxCncDataSource,
)
from qtpyvcp.widgets.display_widgets.backplot_common.tool_compat import (
    tool_entry_from_stat,
)

from . import machine, tool
from .geometry import (
    Quick3DPlotData,
    map_point_from_quick3d,
    map_points_to_quick3d,
    map_vector_to_quick3d,
)
from .motion import MachineMotion
from .navigation import BackplotNavigation
from .paths import (
    ROLE_NAMES,
    PathGroupModel,
    ray_segment_distances,
    transform_point,
)
from .position_recorder import PositionRecorder
from .trail import TrailSectionModel
from .wcs_origins import WCS_LABELS, SceneLabelModel, WcsOriginModel

LOG = logger.getLogger(__name__)
IN_DESIGNER = os.getenv("DESIGNER", "").lower() not in ("", "0", "false", "no")

# Extra radius around the machine/program bounds, as a fraction of the bounds
# half-diagonal, so the camera fit and clip planes cover space beyond the
# machine envelope. Scale-independent, so it works for inch and metric.
BOUNDS_MARGIN = 0.6
# Used to fit the view before any machine or program bounds are available.
DEFAULT_BOUNDS = (-10.0, 10.0, -10.0, 10.0, -10.0, 10.0)
# Click tolerance as a fraction of the scene half-diagonal.
PICK_TOLERANCE_FRACTION = 0.005
# The view turns about the line nearest to the mouse pointer. Lines within
# ORBIT_HIT_PIXELS count as under it. A rapid can be far from the part it passes
# on the screen, so a cutting move is taken up to ORBIT_RAPID_PIXELS further away.
ORBIT_HIT_PIXELS = 10
ORBIT_RAPID_PIXELS = 40
# Cap for line highlighting, so selecting a line used many times cannot upload
# an unbounded buffer.
MAX_HIGHLIGHT_SEGMENTS = 20000
# How far the highlight is lifted toward the camera, as a fraction of the scene
# half-diagonal. It lies exactly on the path line, which would otherwise hide it.
HIGHLIGHT_LIFT_FRACTION = 0.002
# Shortest wait before a program is read again after an offset or tool change.
REDRAW_DELAY_MS = 500
# Number of work coordinate systems (G54 .. G59.3).
NUMBER_OF_WCS = len(WCS_LABELS)
# Work-offset origin marker size as a fraction of the scene half-diagonal.
WCS_ORIGIN_FRACTION = 0.02
# Cube-axis tick length as a fraction of the longest bounds span.
TICK_FRACTION = 0.02
# Distance from a box to the numbers beside it, as a fraction of its longest side.
LABEL_GAP_FRACTION = 0.05
# How far the gridlines sit behind the side they belong to, in the same measure.
GRID_SETBACK_FRACTION = 0.0005
# LinuxCNC reports +-1e99 for an axis whose limits are not in the INI file.
UNLIMITED = 1e9
# How often the tool is moved and the trail is lengthened. The readings for the
# trail come from a thread of their own (see position_recorder).
LIVE_POSITION_INTERVAL_MS = 16
# How many of the last G-code lines LinuxCNC reported the trail looks back over.
TRAIL_REPORTED_LINES = 8
# Lines repeated more often than this (long loops) are not searched for the trail.
TRAIL_MAX_SEGMENTS = 20000
# How long the end of the trail grows before it becomes a finished section. It
# is prepared again for every picture in which the tool has moved.
TRAIL_SECTION_POINTS = 2000
# The choices of the backplot.tracer-length setting: how many lines the finished
# sections keep at least.
TRAIL_LENGTHS = (100000, 1000000, math.inf)
VIEW_DIRECTIONS = {
    "P": ((1.0, -1.0, 1.0), (0.0, 0.0, 1.0)),
    "X": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
    "Y": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "Z": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "Z2": ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),
    "XZ": ((0.0, 1.0, 0.0), (1.0, 0.0, 0.0)),
    "XZ2": ((0.0, -1.0, 0.0), (-1.0, 0.0, 0.0)),
}
FLAT_VIEWS = ("X", "Y", "Z", "Z2", "XZ", "XZ2")
LATHE_TOOL_COLOR = "#d4ad38"


def _unit(vector):
    result = np.asarray(vector, dtype=np.float64)
    length = float(np.linalg.norm(result))
    return result / length if length > 1e-12 else np.array((1.0, -1.0, 1.0)) / math.sqrt(3.0)


def _box_lines(bounds):
    if bounds is None:
        return np.zeros((0, 3), dtype=np.float32)
    xmin, xmax, ymin, ymax, zmin, zmax = bounds
    corners = ((xmin, ymin, zmin), (xmax, ymin, zmin),
               (xmax, ymax, zmin), (xmin, ymax, zmin),
               (xmin, ymin, zmax), (xmax, ymin, zmax),
               (xmax, ymax, zmax), (xmin, ymax, zmax))
    edges = ((0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6),
             (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7))
    return np.asarray([corners[index] for edge in edges for index in edge],
                      dtype=np.float32)


class QuickCameraRig:
    """Small camera controller compatible with the existing navigation filter."""

    def __init__(self, plot_data, camera_provider, viewport_size):
        self.data = plot_data
        self._camera_provider = camera_provider
        self._viewport_size = viewport_size
        self._center = QVector3D()
        self._offset = QVector3D(100.0, 100.0, 100.0)
        self._up = QVector3D(0.0, 1.0, 0.0)
        self._orthographic = True
        self._fov = 35.0
        # Half the scene diagonal, used to derive clip planes. Set from the
        # machine/program bounds so inch and metric machines both get a sane
        # near/far range instead of a fixed 0.01 / 1e6 span.
        self._scene_radius = None
        # Where the isometric view looks from.
        self._isometric = VIEW_DIRECTIONS["P"][0]
        # The box the view was last fitted to, until the operator zooms or pans.
        self._fitted = None
        self._up = self._orthogonalize(
            self._up, (-self._offset).normalized())
        self._apply()

    def set_scene_radius(self, radius):
        try:
            radius = float(radius)
        except (TypeError, ValueError):
            return
        if radius <= 0.0 or radius == self._scene_radius:
            return
        self._scene_radius = radius
        self._apply()

    @property
    def offset(self):
        """From the point looked at to the camera, in scene axes."""
        return QVector3D(self._offset.x(), self._offset.y(), self._offset.z())

    @property
    def scene_radius(self):
        """Half-diagonal of the scene, or ``None`` before a fit."""
        return self._scene_radius

    def _clip_planes(self):
        eye = max(self._offset.length(), 1e-6)
        radius = self._scene_radius if self._scene_radius else max(eye * 0.5, 1.0)
        # The scene lies within `radius` of the view centre. Keep the near
        # plane as large as safely possible and the far plane proportional to
        # the camera distance: a tiny near/far ratio destroys depth-buffer
        # precision and makes near-coplanar material layers z-fight.
        near = max(eye - radius * 1.5, eye * 0.01, 1e-3)
        far = eye + radius * 1.5
        return near, far

    def _apply(self):
        position = self._center + self._offset
        self._place_highlight()
        toward = self._offset.normalized()
        # Scene X, Z and Y are the machine's X, Y and Z.
        self.data.endOnAxis = next(
            (axis for axis, along in enumerate(
                (toward.x(), toward.z(), toward.y())) if abs(along) > 0.9999), -1)
        orientation = QQuaternion.fromDirection(self._offset, self._up)
        clip_near, clip_far = self._clip_planes()
        try:
            cameras = self._camera_provider()
        except RuntimeError:
            cameras = ()
        applied = False
        for camera in cameras:
            if camera is None or not isValid(camera):
                continue
            try:
                camera.setProperty("position", position)
                camera.setProperty("rotation", orientation)
                camera.setProperty("clipNear", clip_near)
                camera.setProperty("clipFar", clip_far)
                applied = True
            except RuntimeError:
                # Qt Quick may replace its QML root while the editor reloads a
                # scene; the next camera update will reacquire its new objects.
                continue
        if applied:
            # 2D overlay labels project through View3D.mapFrom3DScene, so they
            # need to know that the camera moved.
            self.data.touch_camera()

    def _visible_height(self):
        """Height of the scene shown in the window, in machine units."""
        if self._orthographic:
            _width, height = self._viewport_size()
            return height / max(self.data.orthoMagnification, 1e-9)
        return 2.0 * self._offset.length() * math.tan(math.radians(self._fov / 2.0))

    def _place_highlight(self):
        toward = self._offset.normalized()
        right = QVector3D.crossProduct(-toward, self._up).normalized()
        try:
            _width, height = self._viewport_size()
        except RuntimeError:
            return
        pixel = self._visible_height() / max(height, 1)
        lift = (self._scene_radius or self._offset.length()) * HIGHLIGHT_LIFT_FRACTION
        self.data.set_highlight_offsets(
            toward * lift, right * pixel,
            QVector3D.crossProduct(right, -toward).normalized() * pixel)

    def _refit(self):
        """Fit again after a projection change, if the view was a plain fit."""
        if self._fitted is not None:
            self.fit_bounds(*self._fitted)

    def set_perspective(self):
        if self._orthographic:
            # Stand back far enough to show the same height of the scene.
            self._offset = self._offset.normalized() * (
                self._visible_height() * 0.5
                / math.tan(math.radians(self._fov / 2.0)))
        self._orthographic = False
        self.data.perspective = True
        self._refit()
        self._apply()
        # QML switches the active camera on the next event-loop turn; nudge the
        # overlay projection once more after that.
        QTimer.singleShot(0, self.data.touch_camera)

    def set_orthographic(self):
        if not self._orthographic:
            _width, height = self._viewport_size()
            self.data.orthoMagnification = height / max(self._visible_height(), 1e-9)
            # The distance no longer sets the size, so keep the camera outside
            # the scene and nothing in front of it is clipped.
            distance = max(self._offset.length(), (self._scene_radius or 0.0) * 2.5)
            self._offset = self._offset.normalized() * distance
        self._orthographic = True
        self.data.perspective = False
        self._refit()
        self._apply()
        QTimer.singleShot(0, self.data.touch_camera)

    @property
    def is_orthographic(self):
        return self._orthographic

    def look_at(self, center, direction, up=None, distance=None):
        self._center = map_vector_to_quick3d(center)
        direction = np.asarray(direction, dtype=np.float64)
        mapped_direction = np.asarray((direction[0], direction[2], -direction[1]))
        mapped_direction = _unit(mapped_direction)
        if up is not None:
            up = np.asarray(up, dtype=np.float64)
            mapped_up = map_vector_to_quick3d(up).normalized()
            # Keep the Python-side up vector perpendicular to the view; the
            # camera quaternion orthogonalizes internally, but orbit/pan reuse
            # this vector and a tilted one would slowly roll the view.
            self._up = self._orthogonalize(
                mapped_up, -QVector3D(*map(float, mapped_direction)))
        self._offset = QVector3D(*map(float, mapped_direction)) * float(
            distance if distance is not None else max(self._offset.length(), 1.0))
        self._apply()

    @staticmethod
    def _orthogonalize(up, forward):
        """Project *up* perpendicular to *forward*, keeping a stable fallback."""
        projected = up - forward * QVector3D.dotProduct(up, forward)
        if projected.lengthSquared() < 1e-10:
            fallback = QVector3D(0.0, 0.0, 1.0)
            projected = fallback - forward * QVector3D.dotProduct(fallback, forward)
        if projected.lengthSquared() < 1e-10:
            return up
        return projected.normalized()

    def set_isometric_direction(self, x=0.0, y=0.0, z=0.0):
        """Look at the isometric view from another side; 0 keeps the default."""
        self._isometric = tuple(
            float(value) or default for value, default
            in zip((x, y, z), VIEW_DIRECTIONS["P"][0]))

    def set_view(self, name, center, distance=None):
        self._fitted = None
        name = str(name or "P").upper()
        if name not in VIEW_DIRECTIONS:
            name = "P"
        direction, up = VIEW_DIRECTIONS[name]
        if name == "P":
            direction = self._isometric
        self.look_at(center, direction, up, distance)

    def fit_bounds(self, bounds, padding=1.1, view=None):
        """Centre *bounds* and size them to the window.

        *view* names one of VIEW_DIRECTIONS; without it the current angle is
        kept. The fit uses the box as seen from that angle, so a tilted view
        is not cut off at the edges.
        """
        if bounds is None:
            bounds = DEFAULT_BOUNDS
        xmin, xmax, ymin, ymax, zmin, zmax = bounds
        center = ((xmin + xmax) * 0.5, (ymin + ymax) * 0.5,
                  (zmin + zmax) * 0.5)
        extent = np.asarray((xmax - xmin, ymax - ymin, zmax - zmin), dtype=float)
        diagonal = max(float(np.linalg.norm(extent)), 1.0)
        # Add a margin so the fit/clip envelope sits just outside the bounds.
        self._scene_radius = diagonal * 0.5 * (1.0 + BOUNDS_MARGIN)
        if view is not None:
            self.set_view(view, center)

        toward = self._offset.normalized()
        right = QVector3D.crossProduct(-toward, self._up).normalized()
        true_up = QVector3D.crossProduct(right, -toward).normalized()
        half = extent * 0.5
        corners = map_points_to_quick3d([
            (x * half[0], y * half[1], z * half[2])
            for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)])
        across, above, nearer = (
            np.abs(corners @ np.asarray((right.x(), right.y(), right.z()))),
            np.abs(corners @ np.asarray((true_up.x(), true_up.y(), true_up.z()))),
            corners @ np.asarray((toward.x(), toward.y(), toward.z())))
        # Looking straight down a single hole leaves nothing to size the view
        # by, so never zoom in past a quarter of the longest side.
        smallest = (float(np.max(extent)) or 1.0) * 0.125
        across = np.maximum(across, smallest) * max(float(padding), 1.0)
        above = np.maximum(above, smallest) * max(float(padding), 1.0)

        try:
            width, height = self._viewport_size()
        except (TypeError, ValueError, RuntimeError, AttributeError):
            width, height = 1, 1
        width, height = max(width, 1), max(height, 1)
        if self._orthographic:
            # Magnification is pixels per world unit.
            self.data.orthoMagnification = min(
                width / (2.0 * float(np.max(across))),
                height / (2.0 * float(np.max(above))))
            distance = diagonal * 2.0
        else:
            slope = math.tan(math.radians(self._fov / 2.0))
            distance = float(max(
                np.max(across / (slope * width / height) + nearer),
                np.max(above / slope + nearer)))
        self._center = map_vector_to_quick3d(center)
        self._offset = toward * distance
        self._fitted = (bounds, padding)
        self._apply()

    def zoom(self, factor):
        factor = float(factor)
        if factor <= 0:
            return
        self._fitted = None
        if self._orthographic:
            self.data.orthoMagnification = self.data.orthoMagnification / factor
        else:
            self._offset *= factor
        self._apply()

    def dolly(self, factor):
        factor = float(factor)
        if factor <= 0:
            return
        self._fitted = None
        if self._orthographic:
            self.data.orthoMagnification *= factor
        else:
            self._offset /= factor
        self._apply()

    def pixel_size(self, distance):
        """Machine units per pixel at a distance from the camera."""
        _width, height = self._viewport_size()
        if self._orthographic:
            return 1.0 / max(self.data.orthoMagnification, 1e-9)
        return (2.0 * distance * math.tan(math.radians(self._fov / 2.0))
                / max(height, 1))

    def view_ray(self, x, y):
        """Start and direction of the line of sight through a window point."""
        width, height = self._viewport_size()
        forward = (-self._offset).normalized()
        right = QVector3D.crossProduct(forward, self._up).normalized()
        true_up = QVector3D.crossProduct(right, forward).normalized()
        pixel = self.pixel_size(self._offset.length())
        aside = (right * float((x - width / 2.0) * pixel)
                 + true_up * float((height / 2.0 - y) * pixel))
        if self._orthographic:
            return self._center + self._offset + aside, forward
        return self._center + self._offset, (aside - self._offset).normalized()

    def point_at_center_depth(self, origin, direction):
        """Where a line of sight is as far away as the center of the view."""
        depth = QVector3D.dotProduct(self._center - origin, self._offset)
        return origin + direction * (
            depth / QVector3D.dotProduct(direction, self._offset))

    def set_depth(self, point):
        """Bring the center of the view to a scene point's distance.

        The picture stays the same. It keeps the center within the scene, and
        zooming and panning in perspective go by what is being looked at.
        """
        toward = self._offset.normalized()
        shift = toward * QVector3D.dotProduct(point - self._center, toward)
        self._center += shift
        if not self._orthographic:
            self._offset -= shift
        self._fitted = None

    def orbit(self, azimuth_deg, elevation_deg, pivot=None):
        """Turn the view about its center, or about the scene point *pivot*,
        which then stays where it is in the window."""
        if pivot is None:
            pivot = self._center
        else:
            self.set_depth(pivot)
        arm = self._center - pivot
        around_z = QQuaternion.fromAxisAndAngle(QVector3D(0, 1, 0), float(azimuth_deg))
        arm = around_z.rotatedVector(arm)
        self._offset = around_z.rotatedVector(self._offset)
        self._up = around_z.rotatedVector(self._up)
        forward = (-self._offset).normalized()
        right = QVector3D.crossProduct(forward, self._up).normalized()
        if right.lengthSquared() > 1e-12:
            pitch = QQuaternion.fromAxisAndAngle(right, float(elevation_deg))
            arm = pitch.rotatedVector(arm)
            self._offset = pitch.rotatedVector(self._offset)
            self._up = pitch.rotatedVector(self._up)
        self._center = pivot + arm
        self._up = self._orthogonalize(self._up, (-self._offset).normalized())
        self._apply()

    def pan(self, dx_pixels, dy_pixels, viewport_width, viewport_height):
        height = max(float(viewport_height), 1.0)
        forward = (-self._offset).normalized()
        right = QVector3D.crossProduct(forward, self._up).normalized()
        if right.lengthSquared() < 1e-12:
            return
        true_up = QVector3D.crossProduct(right, forward).normalized()
        if self._orthographic:
            # Magnification is pixels per world unit, so the visible height is
            # viewport_height / magnification.
            world_height = height / max(self.data.orthoMagnification, 1e-9)
        else:
            world_height = 2.0 * self._offset.length() * math.tan(math.radians(self._fov / 2.0))
        delta = right * (-float(dx_pixels) * world_height / height)
        delta += true_up * (float(dy_pixels) * world_height / height)
        self._center += delta
        self._fitted = None
        self._apply()


class Qt3D0(QWidget, VCPWidget):
    """Qt Quick 3D backplot using the historical ``Qt3D0`` widget name."""

    programLineSelected = Signal(int)
    programLinesSelected = Signal(object)

    DEFAULT_BACKGROUND = "#101820"

    def __init__(self, parent=None):
        super().__init__(parent)
        self._designer = IN_DESIGNER
        self._geometry = None
        # Bounds must exist before any view slot runs: setViewProgram/Ortho or
        # a camera action can fire before a program has been loaded.
        self._machine_bounds = None
        # Which side of the machine box each axis has its gridlines on.
        self._grid_walls = None
        self._program_bounds = None
        self._show_rapids = True
        self._show_g53_moves = True
        self._last_filename = ""
        # The offsets and tools the drawn program was read with, and the wait
        # before it is read again when they change.
        self._drawn_setup = None
        self._redraw_timer = QTimer(self)
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(REDRAW_DELAY_MS)
        self._redraw_timer.timeout.connect(self._redraw_changed_program)
        self._active_view = "P"
        # The flat view a lathe is drawn in: XZ2 for a front tool, XZ for a
        # back tool, or whichever of the two the screen last asked for.
        self._lathe_plan_view = "XZ2"
        self._position = (0.0, 0.0, 0.0)
        # What the axes move: the head, or the table with the work on it.
        self._motion = MachineMotion()
        # The same for the readings the trail is made of, which are older.
        self._trail_motion = MachineMotion()
        # The joints that drive X, Y and Z, on a machine with a sliding table.
        self._table_joints = None
        # The end of the trail at the tool; None is a gap. What came before it
        # is in trail_sections.
        self._trail = []
        self._tip_tool = None
        self._tip_offset = (0.0,) * 9
        self._tip_pending = False
        self._applied_offset = None
        self._trail_tip_offset = None
        self._trail_limit = TRAIL_LENGTHS[0]
        # The segments of _trail that cannot change any more, ready to draw, and
        # the index of the point they end at.
        self._forget_settled()
        # The program segments the tool is on (see _segments_of_motion_lines).
        self._near_lines = self._near_segments = None
        # Direction of the straight stretch the trail is drawing now.
        self._trail_direction = None
        self._show_fps = False
        self._show_spindle = True
        self._show_machine = True
        self._show_machine_ticks = False
        self._show_machine_labels = False
        self._show_program_ticks = False
        self._show_program_labels = False
        self._show_surface = False
        self._alpha_blend = False
        self._multitool_colors = False
        self._enable_program_ticks = True
        self._running = False
        self._is_lathe = False
        self._is_jet = False
        self._joints = None
        self._background_color = QColor(self.DEFAULT_BACKGROUND)
        # The top colour of a two-colour background; None keeps it solid.
        self._background_color2 = None
        self._nav_helper_x_axis_color = QColor(255, 60, 60)
        self._nav_helper_y_axis_color = QColor(60, 220, 60)
        self._nav_helper_z_axis_color = QColor(80, 120, 255)
        self._nav_helper_props = {}
        # Live WCS state: the active WCS must use the status values, not the
        # offset-table snapshot (see _wcs_offsets).
        self._active_wcs_index = None
        self._active_wcs_offset = None
        self._active_rotation = 0.0
        self._rotation_reported = False
        self._g92_offset = (0.0, 0.0, 0.0)
        # How far the drawn program must move for the G92 offset in effect.
        self._g92_shift = (0.0, 0.0, 0.0)
        # Floating (G91-only) programs have no meaningful WCS origin; their
        # shape is anchored to the machine instead.
        self._floating_wcs = set()
        self._anchor_offset = None
        self._anchor_latched = False
        self._program_running = False
        self._highlighted_lines = []
        self._breadcrumbs_enabled = True
        # The last lines LinuxCNC reported, oldest first (see _trail_lines).
        self._reported_lines = deque(maxlen=TRAIL_REPORTED_LINES)
        self._program_view_on_load = True
        self._program_view_name = "p"
        self._last_wcs_origin_points = None
        self._pending_initial_fit = True
        self._tool_shape = tool.ToolShape()
        self._tool_number = 0
        self._default_role_colors = {
            role: QColor(*DEFAULT_ROLE_COLORS[role]) for role in ROLE_NAMES
        }
        self._role_colors = {role: QColor(color)
                             for role, color in self._default_role_colors.items()}

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        if self._designer:
            label = QLabel("Qt Quick 3D Backplot\n(3D visualization)", self)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._layout.addWidget(label)
            self.setMinimumSize(400, 300)
            return

        # Create the QQuickWidget first so it is destroyed before plot_data /
        # path_groups / machine_parts. QObject deletes children in creation
        # order; if those died first, every QML binding would re-evaluate
        # against a null object at teardown.
        self.quick_widget = QQuickWidget(self)
        self.quick_widget.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self.quick_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.plot_data = Quick3DPlotData(self)
        self.path_groups = PathGroupModel(self)
        self.trail_sections = TrailSectionModel(self)
        self.wcs_origins = WcsOriginModel(self)
        self.machine_tick_labels = SceneLabelModel(self)
        self.program_tick_labels = SceneLabelModel(self)
        self._apply_plot_colors()
        self.machine_parts = machine.MachinePartsModel(self)
        context = self.quick_widget.rootContext()
        context.setContextProperty("plotData", self.plot_data)
        context.setContextProperty("pathGroups", self.path_groups)
        context.setContextProperty("trailSections", self.trail_sections)
        context.setContextProperty("machineParts", self.machine_parts)
        context.setContextProperty("wcsOrigins", self.wcs_origins)
        context.setContextProperty("machineTickLabels", self.machine_tick_labels)
        context.setContextProperty("programTickLabels", self.program_tick_labels)
        self.plot_data.picked.connect(self._on_picked)
        qml_path = os.path.join(os.path.dirname(__file__), "scene.qml")
        self.quick_widget.setSource(QUrl.fromLocalFile(qml_path))
        self._layout.addWidget(self.quick_widget)
        for error in self.quick_widget.errors():
            LOG.error("Qt Quick 3D scene load error: %s", error.toString())

        self.rig = QuickCameraRig(self.plot_data, self._find_cameras,
                                  self._viewport_size)
        self.navigation = BackplotNavigation(
            self.rig, self.quick_widget, self._viewport_size, parent=self,
            orbit_anchor=self._orbit_anchor)
        self.quick_widget.installEventFilter(self.navigation)
        self.plot_data.pinchStarted.connect(self._on_pinch_start)
        self.plot_data.pinchZoomed.connect(self._on_pinch_zoom)
        self.plot_data.pinchPanned.connect(self._on_pinch_pan)
        self.plot_data.pinchRotated.connect(self._on_pinch_rotate)
        self.plot_data.viewRequested.connect(self._on_view_requested)
        self.plot_data.cameraChanged.connect(self._sync_nav_helper)
        self.plot_data.cameraChanged.connect(self._sync_grid)

        self.datasource = LinuxCncDataSource()
        self.config_dir = self._resolve_config_dir()
        self._stat = linuxcnc.stat()
        self._use_actual_position = True
        try:
            self._use_actual_position = bool(
                self.datasource._info.getPositionFeedback())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._use_actual_position = True
        self._recorder = PositionRecorder(
            linuxcnc.stat(), self._use_actual_position)
        self.destroyed.connect(self._recorder.stop)
        QGuiApplication.instance().aboutToQuit.connect(self._recorder.stop)
        self._position_timer = QTimer(self)
        self._position_timer.setInterval(LIVE_POSITION_INTERVAL_MS)
        self._position_timer.timeout.connect(self._poll_live_position)
        self._position_timer.start()
        try:
            self._is_metric = bool(self.datasource.isMachineMetric())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._is_metric = True
        self._is_lathe = self.datasource.isMachineLathe()
        self._is_jet = self.datasource.isMachineJet()
        if self._is_lathe and self.datasource.isBackToolLathe():
            self._lathe_plan_view = "XZ"
        self._read_isometric_direction()
        moved_by_axes = (
            self.datasource.getAxisMotionOwners(),
            getattr(self.datasource, "getRotaryAxisOrigins", dict)())
        self._motion = MachineMotion(*moved_by_axes)
        self._trail_motion = MachineMotion(*moved_by_axes)
        if self._motion.slides_table:
            self._table_joints = self._read_linear_joints()
        self._seed_g92_state()
        self._seed_wcs_state()
        self._initialize_geometry()
        self._wire_signals()
        self._connect_settings()
        self.setViewMachine()
        self._sync_nav_helper()
        self._recorder.start()
        QTimer.singleShot(0, self._load_current_program)
        QTimer.singleShot(500, self._load_current_program)
        LOG.info("Qt Quick 3D backplot initialized")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Qt Quick 3D orthographic magnification is pixels per world unit, so a
        # fit computed while the widget still had its default size is wrong.
        # Refit once, on the first real resize, before the user can interact.
        if self._pending_initial_fit and not self._designer:
            self._pending_initial_fit = False
            QTimer.singleShot(0, self._fit_initial_view)

    def _fit_initial_view(self):
        if not isValid(self) or not hasattr(self, "rig"):
            return
        if self._program_bounds is not None:
            self.setViewProgram("p")
        else:
            self.setViewMachine()

    def _read_linear_joints(self):
        """The joint numbers of X, Y and Z, or None when one has no joint."""
        axes = self.datasource._info.JOINT_AXIS_DICT
        joints = [min((joint for joint, axis in axes.items() if axis == number),
                      default=None) for number in range(3)]
        return None if None in joints else joints

    def _read_isometric_direction(self):
        """Apply [VTK] VIEW_X, VIEW_Y and VIEW_Z."""
        ini = getattr(self.datasource, "_inifile", None)
        if ini is None:
            return
        values = []
        for option in ("VIEW_X", "VIEW_Y", "VIEW_Z"):
            text = ini.find("VTK", option)
            try:
                values.append(float(text or 0.0))
            except ValueError:
                LOG.warning("Invalid [VTK] %s=%r, using the default", option, text)
                values.append(0.0)
        self.rig.set_isometric_direction(*values)

    def _resolve_config_dir(self):
        """Config directory used to resolve MACHINE_PARTS and model paths."""
        ini_path = os.getenv("INI_FILE_NAME")
        if ini_path:
            return os.path.dirname(ini_path)
        return getattr(self.datasource, "config_dir", None)

    # -- scene and geometry -------------------------------------------------

    def _viewport_size(self):
        widget = getattr(self, "quick_widget", None)
        if widget is None:
            return 1, 1
        return max(widget.width(), 1), max(widget.height(), 1)

    def _find_cameras(self):
        """Return currently-live QML cameras, avoiding cached scene wrappers."""
        widget = getattr(self, "quick_widget", None)
        if widget is None or not isValid(widget):
            return ()
        try:
            root = widget.rootObject()
            if root is None or not isValid(root):
                return ()
            cameras = tuple(root.findChild(QObject, name) for name in (
                "perspectiveCamera", "orthographicCamera"))
        except RuntimeError:
            return ()
        return tuple(camera for camera in cameras
                     if camera is not None and isValid(camera))

    def _initialize_geometry(self):
        self._machine_bounds = self._machine_box_bounds()
        self._rebuild_machine_bounds()
        self._rebuild_axes()
        self._rebuild_grid()
        self._rebuild_tool()
        self._build_machine_parts()
        self._rebuild_wcs_origins()

    # -- machine parts (MACHINE_PARTS) --------------------------------------

    def _config_path(self, path):
        """*path* from the INI file; a relative one starts at the config dir."""
        if os.path.isabs(path) or not self.config_dir:
            return path
        return os.path.normpath(os.path.join(self.config_dir, path))

    def _read_machine_parts(self, path):
        """The parsed MACHINE_PARTS file, or None."""
        path = self._config_path(path)
        if not os.path.isfile(path):
            LOG.warning("Quick 3D MACHINE_PARTS not found: %s", path)
            return None
        try:
            import yaml
            with open(path, "r", encoding="utf-8") as handle:
                return yaml.safe_load(handle)
        except Exception:
            LOG.exception("failed to load MACHINE_PARTS for Qt Quick 3D: %s", path)
            return None

    def _build_machine_parts(self):
        """Load the models named in [VTK]: MACHINE_PARTS, TABLE and SPINDLE."""
        ini = getattr(self.datasource, "_inifile", None)
        if ini is None:
            return
        spindle_file = ini.find("VTK", "SPINDLE")
        parts_file = ini.find("VTK", "MACHINE_PARTS")
        data = self._read_machine_parts(parts_file) if parts_file else None
        if data is not None:
            # The spindle comes from [VTK] SPINDLE, not the machine-parts YAML.
            self.machine_parts.load(
                data, config_dir=self.config_dir,
                skip_ids=("spindle",) if spindle_file else ())

        for option, attach in (("TABLE", self.machine_parts.add_table),
                               ("SPINDLE", self.machine_parts.set_spindle)):
            model_file = ini.find("VTK", option)
            if not model_file:
                continue
            path = self._config_path(model_file)
            geometry = self._load_model_geometry(path)
            if geometry is None:
                LOG.warning("Quick 3D [VTK] %s unavailable: %s", option, path)
                continue
            attach(geometry)
        self.machine_parts.set_spindle_visible(self._show_spindle)
        self._update_clip_reference()

    @staticmethod
    def _load_model_geometry(path):
        """Load an STL/glTF model file into a Quick 3D geometry, or None."""
        if not path or not os.path.isfile(path):
            return None
        lower = str(path).lower()
        try:
            if lower.endswith(".stl"):
                return machine._stl_geometry(path)
            if lower.endswith((".glb", ".gltf")):
                return machine._gltf_geometry(path)
        except (OSError, ValueError, KeyError, IndexError):
            LOG.exception("failed to load model geometry: %s", path)
        LOG.warning("Unsupported model format for Qt Quick 3D: %s", path)
        return None

    def _apply_joint_feedback(self):
        if not self.machine_parts.is_robot:
            return
        status = getattr(self.datasource, "_status", None)
        stat = getattr(status, "stat", None)
        joints = getattr(stat, "joint_actual_position", None)
        if not joints:
            return
        snapshot = tuple(float(value) for value in joints)
        if snapshot == self._joints:
            return
        self._joints = snapshot
        self.machine_parts.apply_joint_values(snapshot)
        self._update_clip_reference()

    # -- picking / highlighting --------------------------------------------

    def _clear_highlight(self):
        self.plot_data.highlight.replace(np.zeros((0, 3), np.float32))

    def _pick_tolerance(self):
        """World-space distance within which a click counts as a hit."""
        radius = getattr(self.rig, "scene_radius", None)
        if not radius:
            return 1e-3
        return max(float(radius) * PICK_TOLERANCE_FRACTION, 1e-6)

    def _set_highlight_segments(self, starts, ends):
        starts = np.asarray(starts, dtype=np.float32).reshape(-1, 3)
        ends = np.asarray(ends, dtype=np.float32).reshape(-1, 3)
        count = min(starts.shape[0], ends.shape[0], MAX_HIGHLIGHT_SEGMENTS)
        if count == 0:
            self._clear_highlight()
            return
        points = np.empty((count * 2, 3), dtype=np.float32)
        points[0::2] = starts[:count]
        points[1::2] = ends[:count]
        self.plot_data.highlight.replace(map_points_to_quick3d(points))

    def _update_highlight_for_lines(self, lines):
        """Highlight every segment belonging to the given program lines."""
        self._highlighted_lines = [int(value) for value in lines if int(value) >= 0]
        starts, ends = self.path_groups.segments_for_lines(self._highlighted_lines)
        self._set_highlight_segments(starts, ends)

    def _paths_along(self, origin, direction):
        """How far each shown path's segments pass from a ray, and where along it."""
        target = self._motion.on_work(origin + direction)
        origin = np.asarray(self._motion.on_work(origin))
        direction = target - origin
        for row in self.path_groups.visible_rows():
            start = np.asarray(row.local_point(origin), dtype=np.float64)
            aim = np.asarray(row.local_point(origin + direction)) - start
            distances, depths = ray_segment_distances(
                start, aim, row.starts, row.ends)
            if distances.size:
                yield row, distances, depths

    def _orbit_anchor(self, x, y):
        """The scene point the view turns about when dragged from a window point.

        It lies under the pointer, as far away as the line or tool there. Beside
        the lines, the nearest one gives the distance.
        """
        ray = self.rig.view_ray(x, y)
        origin, direction = (
            map_point_from_quick3d((v.x(), v.y(), v.z())) for v in ray)
        found = [(distances, depths,
                  ORBIT_RAPID_PIXELS if row.role == "traverse" else 0)
                 for row, distances, depths
                 in self._paths_along(origin, direction)]
        shape = self._tool_shape
        if shape.visible and shape.kind in ("cone", "cylinder"):
            tip = np.asarray(self._tool_tip_position()[:3], dtype=np.float64)
            distances, depths = ray_segment_distances(
                origin, direction, [tip], [tip + (0.0, 0.0, shape.length)])
            found.append((np.maximum(distances - shape.radius, 0.0), depths, 0))

        best = None
        for distances, depths, handicap in found:
            visible = depths > 0.0
            if not visible.any():
                continue
            distances, depths = distances[visible], depths[visible]
            pixels = distances / self.rig.pixel_size(depths)
            pixels = np.maximum(pixels - ORBIT_HIT_PIXELS, 0.0) + handicap
            nearest = pixels.min()
            depth = depths[pixels == nearest].min()
            if best is None or (nearest, depth) < best:
                best = (nearest, depth)
        if best is None:
            return self.rig.point_at_center_depth(*ray)
        return ray[0] + ray[1] * float(best[1])

    def _on_picked(self, near, far):
        """Select the path segment nearest the click ray.

        QML unprojects the click into a scene-space ray, so this does not
        depend on Qt Quick 3D supporting picking for line primitives.
        Candidates within a small world-space tolerance are ranked by distance
        along the ray, so the segment in front wins when several lines overlap
        on screen.
        """
        if self._geometry is None or not self.path_groups.rows():
            return
        # Releasing the button after turning or panning also arrives here.
        if self.navigation.dragged or self.navigation.pan_mode:
            return
        origin = map_point_from_quick3d((near.x(), near.y(), near.z()))
        target = map_point_from_quick3d((far.x(), far.y(), far.z()))
        direction = target - origin
        length = float(np.linalg.norm(direction))
        if length < 1e-9:
            return
        direction /= length

        tolerance = self._pick_tolerance()
        best = None
        for row, distances, ray_t in self._paths_along(origin, direction):
            index = int(np.argmin(distances))
            if distances[index] > tolerance:
                continue
            candidate = (float(ray_t[index]), float(distances[index]), row, index)
            if best is None or candidate[0] < best[0]:
                best = candidate

        if best is None:
            return
        _, _, row, index = best
        line_number = int(row.line_numbers[index]) if index < row.line_numbers.size else -1
        if line_number >= 0:
            self._update_highlight_for_lines([line_number])
            self.programLineSelected.emit(line_number)
            self.programLinesSelected.emit([line_number])
            self._publish_selected_line(line_number)
        else:
            self._highlighted_lines = []
            self._set_highlight_segments(
                [row.world_point(row.starts[index])],
                [row.world_point(row.ends[index])])

    def _publish_selected_line(self, line):
        """Tell the G-code editor which line was clicked.

        Shift or Ctrl adds the line to the ones already selected.
        """
        status = getattr(self.datasource, "_status", None)
        if status is None or line <= 0:
            return
        lines = [line]
        if QGuiApplication.keyboardModifiers() & (
                Qt.KeyboardModifier.ShiftModifier
                | Qt.KeyboardModifier.ControlModifier):
            lines = sorted(set(lines + self._selected_status_lines()))
        # The editor follows the selection only when the backplot made it.
        status._selected_program_line_source = "backplot"
        for name, value in (("selected_program_lines", lines),
                            ("selected_program_line", line)):
            set_value = getattr(getattr(status, name, None), "setValue", None)
            if callable(set_value):
                set_value(value)

    def _selected_status_lines(self):
        """Every selected line, from the channel that holds the whole list."""
        status = getattr(self.datasource, "_status", None)
        channel = getattr(status, "selected_program_lines", None)
        return [line for line in self._normalize_lines(
            getattr(channel, "value", None)) if line > 0]

    # -- active tool body ---------------------------------------------------

    def _current_tool_number(self):
        stat = getattr(getattr(self.datasource, "_status", None), "stat", None)
        try:
            return int(getattr(stat, "tool_in_spindle", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _resolve_tool_mesh(self, tool_entry, lathe, metric=False):
        """Return ``(geometry, shape, kind)`` for an insert or per-tool model.

        Lathe tools prefer the DB insert silhouette, matching the tool-table
        editor, then a model, then the outline the plain tool table describes.
        Mill tools can supply an STL/glTF path on their table row.
        ``None`` keeps the generic cylinder/cone primitive.
        """
        if lathe:
            record = tool.resolve_insert_record(
                self.datasource, self._tool_number, tool_entry)
            if record is not None:
                mesh = self._lathe_outline_mesh(
                    tool.insert_polygon(record, tool_entry))
                if mesh is not None:
                    return mesh

        path = tool.resolve_tool_model_path(
            self.datasource, tool_entry, self._tool_number)
        if path:
            geometry = self._load_model_geometry(path)
            if geometry is not None:
                geometry.setObjectName("backplot_tool_model")
                shape = tool.ToolShape(
                    kind="mesh", radius=1.0, length=1.0,
                    tool_number=self._tool_number)
                LOG.debug("Qt Quick 3D per-tool model: T%s %s",
                          self._tool_number, path)
                return geometry, shape, "mesh"
        if lathe:
            return self._lathe_outline_mesh(tool.plain_lathe_outline(
                tool_entry if self._tool_number > 0 else None, metric=metric))
        return None

    def _lathe_outline_mesh(self, outline):
        """``(geometry, shape, "insert")`` for a tip-relative outline."""
        mesh = tool.insert_mesh(outline) if outline else None
        if mesh is None:
            return None
        vertices, normals = mesh
        geometry = machine._geometry_from_arrays(vertices, normals=normals)
        if geometry is None:
            return None
        geometry.setObjectName("backplot_tool_insert")
        xs = [point[0] for point in outline]
        zs = [point[1] for point in outline]
        shape = tool.ToolShape(
            kind="insert", radius=max(max(abs(value) for value in xs), 1e-3),
            length=max(max(zs) - min(zs), 1e-3),
            tool_number=self._tool_number)
        LOG.debug("Qt Quick 3D lathe tool: T%s points=%d radius=%.4f length=%.4f",
                  self._tool_number, len(outline), shape.radius, shape.length)
        return geometry, shape, "insert"

    def _rebuild_tool(self):
        self._tool_number = self._current_tool_number()
        try:
            tool_table = self.datasource.getToolTable()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            LOG.debug("tool table unavailable for Qt Quick 3D tool geometry",
                      exc_info=True)
            tool_table = []

        def _flag(name):
            fn = getattr(self.datasource, name, None)
            if not callable(fn):
                return False
            try:
                return bool(fn())
            except (AttributeError, RuntimeError, TypeError, ValueError):
                return False

        lathe = _flag("isMachineLathe")
        shape = tool.tool_shape(
            tool_table,
            self._tool_number,
            metric=_flag("isMachineMetric"),
            lathe=lathe,
            robot=False,
            foam=_flag("isMachineFoam"),
            jet=_flag("isMachineJet"),
        )
        tool_entry = tool.resolve_tool_entry(tool_table, self._tool_number)
        mesh = self._resolve_tool_mesh(
            tool_entry, lathe, _flag("isMachineMetric"))
        if mesh is not None:
            geometry, shape, mesh_kind = mesh
            self.plot_data.toolMesh = geometry
            if mesh_kind == "insert":
                shape.kind = "insert"
        else:
            self.plot_data.toolMesh = None

        self._tool_shape = shape
        self.plot_data.toolKind = shape.kind
        self.plot_data.toolColor = (
            LATHE_TOOL_COLOR if shape.kind == "insert" else "#d2d2d7")
        LOG.debug(
            "Qt Quick 3D tool: number=%s entries=%s kind=%s visible=%s "
            "spindle_model=%s radius=%.4f length=%.4f",
            self._tool_number, len(tool_table), shape.kind, shape.visible,
            self._show_spindle, shape.radius, shape.length)
        if shape.kind == "none":
            LOG.info(
                "Qt Quick 3D tool body not drawn (foam=%s jet=%s); use a "
                "machine-parts model for this machine type",
                _flag("isMachineFoam"), _flag("isMachineJet"))
        if shape.visible:
            # Built-in primitives are 100 units tall with a 100-unit diameter.
            self.plot_data.toolScale = QVector3D(
                shape.radius / 50.0, shape.length / 100.0, shape.radius / 50.0)
        # The cutter bit is its own object; backplot.show-spindle only
        # controls the [VTK] SPINDLE machine model.
        self.plot_data.toolVisible = bool(shape.visible)
        self._update_tool_transform()

    def _current_tool_offset(self):
        # Prefer the high-rate polled stat object so G43/G43.1 changes are
        # picked up at the same rate as the trail/tool position.
        stat = getattr(self, "_stat", None)
        if stat is None or not hasattr(stat, "tool_offset"):
            stat = getattr(getattr(self.datasource, "_status", None), "stat", None)
        try:
            values = getattr(stat, "tool_offset", None)
            return tuple(float(v) for v in values)
        except (TypeError, ValueError):
            return (0.0,) * 9

    def _head_position(self, motion=None):
        """Where the head is drawn: the live machine position, without the axes
        that move the table. A plasma, laser or waterjet head is shown at the
        height of the active work zero, level with the path."""
        x, y, z = (motion or self._motion).head
        if self._is_jet:
            z = self._active_work_zero()[2]
        return x, y, z

    def _table_tool_offset(self, number):
        """The offset of a tool in the tool table; zero for a tool it lacks."""
        try:
            table = self.datasource.getToolTable() or ()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            table = ()
        for row in table if number > 0 else ():
            entry = tool_entry_from_stat(row)
            if entry.id == number:
                return tuple(float(value) for value in entry[1:10])
        return (0.0,) * 9

    def _tool_tip_offset(self, reading=None):
        """The length of the tool in the spindle, now or at a recorded reading.

        G43/G43.1 apply it. LinuxCNC keeps the previous tool's offset after a
        tool change until then, so a new tool's length comes from the tool
        table. G49 in a program takes the length out of the program, not off the
        tool. The path is drawn the same way.
        """
        running = self._is_program_running()
        if reading is None:
            applied = self._current_tool_offset()
            number = getattr(self._stat, "tool_in_spindle", None)
        else:
            applied, number = reading.offset, reading.tool
        if number is None:
            number = self._current_tool_number()
        if number != self._tip_tool:
            self._tip_pending = self._tip_tool is not None and (
                any(self._tip_offset)
                or running and getattr(self._geometry, "tool_lengths_used", False))
            self._tip_tool = number
            if self._tip_pending:
                self._tip_offset = self._table_tool_offset(number)
        if applied != self._applied_offset:
            self._applied_offset = applied
            if any(applied):
                self._tip_pending = False
        if any(applied):
            if not self._tip_pending:
                self._tip_offset = applied
        elif not running:
            self._tip_offset = applied
            self._tip_pending = False
        return self._tip_offset

    def _tool_tip_position(self, motion=None, reading=None):
        """Where the tool's tip is drawn.

        The trail and the cutter bit must use this position, while the spindle
        model stays at the head's own position (the tool top).
        """
        x, y, z = self._head_position(motion)
        if self._is_jet:
            return x, y, z
        tlo = self._tool_tip_offset(reading)
        return (
            x - (tlo[0] if len(tlo) > 0 else 0.0),
            y - (tlo[1] if len(tlo) > 1 else 0.0),
            z - (tlo[2] if len(tlo) > 2 else 0.0),
        )

    def _update_tool_transform(self):
        # The spindle model is the head, not the cutter: keep it at the head's
        # position even when no tool bit is loaded. Robot/DH assemblies
        # position the spindle from their tool frame instead.
        if hasattr(self, "machine_parts"):
            self.machine_parts.set_spindle_position(self._head_position())

        shape = self._tool_shape
        if not shape.visible:
            return
        tip = self._tool_tip_position()
        offset = tool.tool_body_offset(shape)
        self.plot_data.toolPosition = map_vector_to_quick3d(
            (tip[0] + offset[0], tip[1] + offset[1], tip[2] + offset[2]))

    def _apply_plot_colors(self):
        if not hasattr(self, "plot_data"):
            return
        self._apply_background()
        for role in ROLE_NAMES:
            setattr(self.plot_data, role + "Color", self._role_colors[role].name())
        if hasattr(self, "path_groups"):
            self.path_groups.set_colors(self._role_color_map())

    def _role_color_map(self):
        return {role: self._role_colors[role].name() for role in ROLE_NAMES}

    def _wcs_transform(self, wcs_index):
        """WCS placement for a path row: ``(x, y, z, rotation_degrees)``.

        Floating (G91-only) paths have no meaningful work offset; they are
        anchored to the machine position instead.
        """
        if wcs_index in self._floating_wcs:
            anchor = self._anchor_offset or (0.0, 0.0, 0.0)
            return float(anchor[0]), float(anchor[1]), float(anchor[2]), 0.0
        return self._with_g92(self._wcs_offsets(wcs_index), self._g92_shift)

    @staticmethod
    def _with_g92(transform, g92):
        """Move a work offset by a G92 offset, which turns with its rotation."""
        x, y, z, rotation = transform
        radians = math.radians(rotation)
        cosine, sine = math.cos(radians), math.sin(radians)
        return (x + cosine * g92[0] - sine * g92[1],
                y + sine * g92[0] + cosine * g92[1],
                z + g92[2], rotation)

    def _sync_g92_shift(self):
        """Note how far G92 has moved since the drawn program was read.

        A program that sets G92 itself already has it in its path, so the
        offset is left alone while a program runs. Returns True on a change.
        """
        if self._is_program_running():
            return False
        drawn = getattr(self._geometry, "g92_offset", (0.0, 0.0, 0.0))
        shift = tuple(self._g92_offset[index] - drawn[index]
                      for index in range(3))
        if shift == self._g92_shift:
            return False
        self._g92_shift = shift
        return True

    def _rebuild_program_geometry(self):
        self._highlighted_lines = []
        self.path_groups.build(self._geometry, self._role_color_map(),
                               self._wcs_transform)
        self._program_bounds = self.path_groups.world_bounds()
        self._rebuild_program_bounds()
        self._rebuild_offset_transitions()
        self._clear_highlight()
        self._update_clip_reference()
        self._rebuild_wcs_origins()

    def _rebuild_offset_transitions(self):
        """Draw the link between the end of one WCS path and the next."""
        points = []
        # The link stands in for the rapids between the two.
        if (self._geometry is not None
                and self._show_rapids and self._show_g53_moves):
            for transition in self._geometry.offset_transitions:
                from_transform = self._wcs_transform(transition.from_wcs)
                to_transform = self._wcs_transform(transition.to_wcs)
                start = transform_point(transition.from_end, *from_transform)
                end = transform_point(transition.to_start, *to_transform)
                # Elbow: from -> same Z as the start -> to.
                elbow = (end[0], end[1], start[2])
                points.extend((start, elbow, elbow, end))
        self.plot_data.transitions.replace(
            map_points_to_quick3d(points) if points
            else np.zeros((0, 3), dtype=np.float32))

    def _wcs_origin_indices(self):
        """Work offsets that should show an origin marker.

        Only offsets that the loaded program actually uses are shown, so an
        empty file (or no file) draws no part origins. Configured but unused
        offsets are intentionally ignored: they are not part of the current
        job. Floating (G91-only) paths are anchored to the machine rather than
        to a work offset, so they are skipped.
        """
        if self._geometry is None:
            return []

        needed = set()
        for index, path in self._geometry.paths.items():
            try:
                index = int(index)
            except (TypeError, ValueError):
                continue
            if (0 <= index < NUMBER_OF_WCS and not path.is_empty
                    and index not in self._floating_wcs):
                needed.add(index)
        return sorted(needed)

    def _rebuild_wcs_origins(self):
        """Draw a small origin glyph and a G54..G59.3 label at each WCS origin."""
        radius = getattr(self.rig, "scene_radius", None) or 10.0
        length = max(float(radius) * WCS_ORIGIN_FRACTION, 1e-3)
        half = length * 0.35
        points = []
        rows = []
        for index in self._wcs_origin_indices():
            try:
                x, y, z, rotation = self._with_g92(
                    self._wcs_offsets(index), self._g92_offset)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                continue
            radians = math.radians(rotation)
            cosine, sine = math.cos(radians), math.sin(radians)

            # A small square in the WCS XY plane (so the work-offset rotation
            # is visible) plus a vertical stem.
            corners = []
            for local_x, local_y in ((-half, -half), (half, -half),
                                     (half, half), (-half, half)):
                corners.append((
                    x + cosine * local_x - sine * local_y,
                    y + sine * local_x + cosine * local_y,
                    z,
                ))
            for corner, next_corner in zip(corners, corners[1:] + corners[:1]):
                points.extend((corner, next_corner))
            points.extend(((x, y, z), (x, y, z + length)))

            rows.append((WCS_LABELS[index],
                         map_vector_to_quick3d((x, y, z)), index))

        scene_points = (map_points_to_quick3d(points) if points
                        else np.zeros((0, 3), dtype=np.float32))
        if (rows == self.wcs_origins.rows()
                and self._last_wcs_origin_points is not None
                and np.array_equal(scene_points, self._last_wcs_origin_points)):
            return
        self._last_wcs_origin_points = scene_points
        self.plot_data.origins.replace(scene_points)
        self.wcs_origins.set_rows(rows)

    def _refresh_path_transforms(self):
        """Apply new WCS/anchor values without re-uploading vertex data."""
        if self.path_groups.update_transforms(self._wcs_transform):
            self._program_bounds = self.path_groups.world_bounds()
            self._rebuild_program_bounds()
            self._rebuild_offset_transitions()
            self._update_clip_reference()
        if self._highlighted_lines:
            self._update_highlight_for_lines(self._highlighted_lines)
        self._rebuild_wcs_origins()
        self._schedule_redraw()

    def _schedule_redraw(self):
        if self._last_filename and not self._designer:
            self._redraw_timer.start()

    def _program_setup(self):
        """What the drawn program depends on besides the program itself."""
        starting_offset = None
        if getattr(self._geometry, "starting_tool_used", False):
            starting_offset = tool_offset_in_effect(self.datasource)
        return program_setup(self.datasource), starting_offset

    def _redraw_changed_program(self):
        """Read the program again when an offset or a tool has changed.

        A path follows its work offset without this, but moves to a machine
        position (G53, G28, G30, a tool change) stay where they are and end at a
        height that depends on the tool length.
        """
        if self._is_machine_busy():
            self._redraw_timer.start()
        elif self._program_setup() != self._drawn_setup:
            lines = self._highlighted_lines
            self.load_program(force=True, keep_view=True)
            self._update_highlight_for_lines(lines)

    def _is_machine_busy(self):
        """True while a program, an MDI command or a jog is under way.

        Reading a long program holds up the screen, which must not happen while
        an axis moves: letting go of a jog button would go unnoticed.
        """
        try:
            self._stat.poll()
            return (self._stat.interp_state != linuxcnc.INTERP_IDLE
                    or any(abs(joint["velocity"]) > 1e-6 for joint in
                           self._stat.joint[:self._stat.joints]))
        except (AttributeError, KeyError, TypeError, linuxcnc.error):
            return True

    def _seed_g92_state(self):
        try:
            self._g92_offset = tuple(
                float(value) for value in self.datasource.getG92_offset()[:3])
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._g92_offset = (0.0, 0.0, 0.0)

    def _compute_anchor_offset(self):
        """Machine position with any baked-in G92 removed, in machine units."""
        try:
            machine_position = self.datasource.getMachinePosition()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return None
        if machine_position is None:
            return None
        values = list(machine_position[:3])
        while len(values) < 3:
            values.append(0.0)
        return tuple(
            float(values[index]) - float(self._g92_offset[index])
            for index in range(3)
        )

    def _is_program_running(self):
        checker = getattr(self.datasource, "isProgramRunning", None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return False

    def _update_floating_anchor(self):
        """Track or latch the anchor for floating (G91-only) programs."""
        if not self._floating_wcs:
            return
        anchor = self._compute_anchor_offset()
        if anchor is None:
            return

        running = self._is_program_running()
        if running != self._program_running:
            self._program_running = running
            self._anchor_latched = running

        if self._anchor_latched:
            return
        if anchor == self._anchor_offset:
            return
        self._anchor_offset = anchor
        self._refresh_path_transforms()

    @staticmethod
    def _major_step(size):
        """Distance between the marks along an edge: 1, 2 or 5 times a power
        of ten, about 5 to 12 of them. Gridlines, ticks and numbers share it."""
        if size <= 0:
            return 1.0
        power = 10.0 ** math.floor(math.log10(size) + 1e-9)
        count = math.floor(size / power + 0.5)
        return power / (5.0 if count <= 2 else 2.0 if count < 5 else 1.0)

    @classmethod
    def _tick_values(cls, low, high, step):
        if step <= 0:
            return [low, high]
        values = []
        value = math.ceil(low / step) * step
        while value <= high + 1e-9:
            values.append(value)
            value += step
        return values or [low, high]

    @classmethod
    def _build_cube_ticks(cls, bounds, *, sizes=False):
        """Return ``(tick_line_points, label_rows)`` for a bounds box.

        X is marked along the front, Y along the right side and Z up the left
        corner; on a lathe, which has no Y, X is marked up the left side and Z
        along the bottom. With *sizes* the numbers count from the low corner of the box,
        so the last one is its size; otherwise they are machine positions.
        """
        if bounds is None:
            return [], []
        low = [float(bounds[index]) for index in (0, 2, 4)]
        size = [float(bounds[index + 1]) - low[index // 2]
                for index in (0, 2, 4)]
        span = max(*size, 1e-6)
        tick = span * TICK_FRACTION
        gap = span * LABEL_GAP_FRACTION
        xmax = low[0] + size[0]
        # Per axis: a point on its edge, which way the ticks point, and which
        # way the numbers are moved off the box.
        flat = size[1] <= span * 1e-6
        edges = (((low[0], low[1], low[2]),
                  (0, 0, 1) if flat else (0, 1, 0),
                  (0, 0, -1) if flat else (0, -1, 0)),
                 ((xmax, low[1], low[2]), (-1, 0, 0), (1, 0, 0)),
                 ((low[0], low[1], low[2]), (1, 0, 0), (-1, -1, 0)))
        points, labels = [], []
        for axis, (corner, inward, outward) in enumerate(edges):
            if size[axis] <= span * 1e-6:
                continue
            start = 0.0 if sizes else low[axis]
            end = start + size[axis]

            def on_edge(value, direction, distance):
                point = list(corner)
                point[axis] = low[axis] + value - start
                return tuple(point[index] + direction[index] * distance
                             for index in range(3))

            values = cls._tick_values(start, end, cls._major_step(size[axis]))
            for value in values:
                points.extend((on_edge(value, inward, 0.0),
                               on_edge(value, inward, tick)))
            if sizes:
                numbers = [(value, f"{value:.3f}")
                           for value in (start, (start + end) / 2.0, end)]
            else:
                numbers = [(value, f"{value + 0.0:.6g}") for value in values]
            for value, text in numbers:
                labels.append((text, map_vector_to_quick3d(
                    on_edge(value, outward, gap)), axis))
        return points, labels

    def _rebuild_machine_ticks(self):
        points, labels = self._build_cube_ticks(self._machine_bounds)
        self.plot_data.machineTicks.replace(
            map_points_to_quick3d(points) if points
            else np.zeros((0, 3), np.float32))
        self.machine_tick_labels.set_rows(labels)

    def _rebuild_program_ticks(self):
        points, labels = self._build_cube_ticks(self._program_bounds, sizes=True)
        self.plot_data.programTicks.replace(
            map_points_to_quick3d(points) if points
            else np.zeros((0, 3), np.float32))
        self.program_tick_labels.set_rows(labels)

    def _sync_machine_bounds(self):
        """Follow the axis limits.

        They can still be zero while LinuxCNC is starting, so the size read
        when the plot was created is checked again wherever it is used.
        """
        if self._machine_box_bounds() == self._machine_bounds:
            return
        self._rebuild_machine_bounds()
        self._rebuild_grid()

    def _rebuild_machine_bounds(self):
        self._machine_bounds = self._machine_box_bounds()
        bounds = self._machine_bounds
        self.plot_data.machineBounds.replace(
            map_points_to_quick3d(_box_lines(bounds)) if bounds else np.zeros((0, 3), np.float32))
        self._rebuild_machine_ticks()
        self._update_clip_reference()

    def _update_clip_reference(self):
        """Size the camera clip range from the machine/program extents.

        Uses the current program bounds when available, else the machine
        bounds, so inch (small) and metric (large) machines both get a
        proportional near/far range. Hidden moves count too: a selected one is
        still highlighted.
        """
        program_bounds = self.path_groups.world_bounds(self.path_groups.rows())
        boxes = [b for b in (
            self._motion.drawn_work_box(program_bounds),
            self._motion.drawn_limits_box(self._machine_bounds)) if b]
        # The arm/tool can reach outside the Cartesian limits, so include the
        # machine-parts extent or the clip planes eat it front and back.
        if getattr(self, "machine_parts", None) is not None:
            world_bounds = self.machine_parts.world_bounds()
            if world_bounds is not None:
                low, high = world_bounds
                boxes.append((low[0], high[0], low[1], high[1], low[2], high[2]))
        if not boxes:
            return
        minimum = [min(box[i] for box in boxes) for i in (0, 2, 4)]
        maximum = [max(box[i] for box in boxes) for i in (1, 3, 5)]
        diagonal = math.sqrt(sum(
            (maximum[i] - minimum[i]) ** 2 for i in range(3)))
        half = diagonal * 0.5
        self.rig.set_scene_radius(max(half * (1.0 + BOUNDS_MARGIN), 0.5))

    def _rebuild_program_bounds(self):
        bounds = self._program_bounds
        self.plot_data.programBounds.replace(
            map_points_to_quick3d(_box_lines(bounds)) if bounds else np.zeros((0, 3), np.float32))
        self._rebuild_program_ticks()

    def _rebuild_axes(self):
        length = 25.4 if self.datasource.isMachineMetric() else 1.0
        self.plot_data.axesX.replace(map_points_to_quick3d(((0, 0, 0), (length, 0, 0))))
        self.plot_data.axesY.replace(map_points_to_quick3d(((0, 0, 0), (0, length, 0))))
        self.plot_data.axesZ.replace(map_points_to_quick3d(((0, 0, 0), (0, 0, length))))

    def _far_walls(self):
        """Per axis: True when the machine box's high side is the far one."""
        offset = self.rig.offset
        # Scene (x, z, -y) back to machine axes.
        return offset.x() < 0.0, offset.z() > 0.0, offset.y() < 0.0

    def _sync_grid(self):
        """Move the gridlines when the view has turned past a side."""
        if self._far_walls() != self._grid_walls:
            self._rebuild_grid()

    def _rebuild_grid(self):
        """Draw gridlines on the three sides of the machine box behind the work."""
        self._grid_walls = self._far_walls()
        points = []
        if self._machine_bounds is not None:
            low = [float(self._machine_bounds[index]) for index in (0, 2, 4)]
            high = [float(self._machine_bounds[index]) for index in (1, 3, 5)]
            span = max(high[axis] - low[axis] for axis in range(3))
            marks = [self._tick_values(low[axis], high[axis],
                                       self._major_step(high[axis] - low[axis]))
                     if high[axis] > low[axis] else [] for axis in range(3)]
            if self.plot_data.machineBoundsVisible:
                # The box itself already draws a line there.
                marks = [[value for value in marks[axis]
                          if min(value - low[axis], high[axis] - value)
                          > span * 1e-6] for axis in range(3)]
            for wall in range(3):
                # A hair back, so that a lathe's path, which lies in the same
                # plane, stays on top.
                behind = span * GRID_SETBACK_FRACTION
                at = (high[wall] + behind if self._grid_walls[wall]
                      else low[wall] - behind)
                across, along = [axis for axis in range(3) if axis != wall]
                for axis, other in ((across, along), (along, across)):
                    if high[other] <= low[other]:
                        continue
                    for value in marks[axis]:
                        start, end = [0.0] * 3, [0.0] * 3
                        start[wall] = end[wall] = at
                        start[axis] = end[axis] = value
                        start[other], end[other] = low[other], high[other]
                        points.extend((tuple(start), tuple(end)))
        self.plot_data.grid.replace(
            map_points_to_quick3d(points) if points
            else np.zeros((0, 3), dtype=np.float32))

    # -- LinuxCNC and program input ----------------------------------------

    def _wire_signals(self):
        ds = self.datasource
        ds.programLoaded.connect(self._on_program_loaded)
        # Live position is polled by _position_timer at a higher rate than the
        # status plugin (75 ms in some configs). Connecting positionChanged
        # here would insert stale 75 ms samples between the high-rate polls.
        ds.g5xOffsetChanged.connect(self.update_g5x_offset)
        ds.g92OffsetChanged.connect(self.update_g92_offset)
        ds.g5xIndexChanged.connect(self.update_g5x_index)
        ds.rotationXYChanged.connect(self.update_rotation_xy)
        ds.offsetTableChanged.connect(self.on_offset_table_changed)
        ds.toolInSpindleChanged.connect(self.update_tool_number)
        ds.toolTableChanged.connect(self.update_tool_table)
        ds.toolOffsetChanged.connect(self.update_tool_table)

        # Optional signals: keep the widget usable with older/minimal
        # datasources (and with the fakes used by the tests).
        for name, slot in (
            ("runStateChanged", self.on_run_state_changed),
            ("activeOffsetChanged", self.update_active_wcs),
            ("motionTypeChanged", self.motion_type),
        ):
            signal = getattr(ds, name, None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(slot)

        # Tool-table plugin edits (remark/comment-only changes may not produce a
        # LinuxCNC status event).
        tooltable = getattr(ds, "_tooltable", None)
        plugin_signal = getattr(tooltable, "tool_table_changed", None)
        if plugin_signal is not None and hasattr(plugin_signal, "connect"):
            plugin_signal.connect(self.update_tool_table)

        self._bind_line_highlight_channels()

        try:
            self._stat.poll()
            # Place the tool at the current machine position before the first
            # motion update, otherwise it sits at the machine origin and can be
            # outside the fitted program view.
            attribute = ("actual_position" if self._use_actual_position
                         else "position")
            position = getattr(self._stat, attribute, None)
            if position is None:
                position = self._stat.position
            self.update_position(tuple(position))
        except Exception:
            LOG.debug("LinuxCNC status not ready during Qt Quick 3D startup", exc_info=True)
        self._seed_wcs_state()

    def _bind_line_highlight_channels(self):
        """Follow the G-code editor's selected line(s)."""
        status = getattr(self.datasource, "_status", None)
        for name, handler in (
            ("selected_program_line", self._on_selected_program_line),
            ("selected_program_lines", self._on_selected_program_lines),
        ):
            channel = getattr(status, name, None)
            notify = getattr(channel, "notify", None)
            if not callable(notify):
                continue
            try:
                notify(handler)
            except Exception:
                LOG.debug("Unable to watch status channel %s", name, exc_info=True)

    @staticmethod
    def _normalize_lines(value):
        if isinstance(value, (list, tuple, set)):
            values = list(value)
        elif value is None:
            values = []
        else:
            values = [value]
        normalized = []
        for item in values:
            try:
                normalized.append(int(item))
            except (TypeError, ValueError):
                continue
        return normalized

    def _on_selected_program_line(self, line):
        # This channel holds only one line of a selection, the other channel
        # holds all of them. It counts only when it includes this line.
        lines = self._normalize_lines(line)
        selected = self._selected_status_lines()
        self._update_highlight_for_lines(
            selected if set(lines) <= set(selected) else lines)

    def _on_selected_program_lines(self, lines):
        self._update_highlight_for_lines(self._normalize_lines(lines))

    def _seed_wcs_state(self):
        """Capture the live active-WCS offsets/rotation for path placement."""
        ds = self.datasource
        try:
            self._active_wcs_index = ds.getActiveWcsIndex()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._active_wcs_index = None
        try:
            self._active_wcs_offset = tuple(ds.getActiveWcsOffsets())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._active_wcs_offset = None
        try:
            self._active_rotation = float(ds.getRotationOfActiveWcs())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            self._active_rotation = 0.0

    def _connect_settings(self):
        connectSetting("backplot.show-grid", self.showGrid)
        connectSetting("backplot.show-program-bounds", self.showProgramBounds)
        connectSetting("backplot.show-program-labels", self.showProgramLabels)
        connectSetting("backplot.show-program-ticks", self.showProgramTicks)
        connectSetting("backplot.show-machine-bounds", self.showMachineBounds)
        connectSetting("backplot.show-machine-ticks", self.showMachineTicks)
        connectSetting("backplot.show-machine-labels", self.showMachineLabels)
        connectSetting("backplot.show-machine", self.showMachine)
        connectSetting("backplot.show-wcs-origins", self.showWcsOrigins)
        connectSetting("backplot.show-rapids", self.showRapids)
        connectSetting("backplot.show-g53-moves", self.showG53Moves)
        connectSetting("backplot.show-spindle", self.showSpindle)
        connectSetting("backplot.multitool-colors", self.showMultiColorPath)
        connectSetting("backplot.show-points-surface", self.showSurface)
        connectSetting("backplot.show-fps", self.showFPS)
        connectSetting("backplot.antialiasing", self.setAntialiasing)
        connectSetting("backplot.contact-shading", self.showContactShading)
        connectSetting("backplot.tracer-length", self.setTracerLength)
        connectSetting("backplot.view", self.setView)
        connectSetting("backplot.perspective-view", self.viewPerspective)

    def _load_current_program(self):
        try:
            self._stat.poll()
            filename = self._stat.file
        except Exception:
            LOG.debug("Unable to read active LinuxCNC file", exc_info=True)
            return
        if filename and os.path.isfile(filename) and filename != self._last_filename:
            self.load_program(filename)

    @Slot()
    def reload_program(self, *args, **kwargs):
        self.load_program(self._last_filename, force=True)

    @Slot(str)
    def _on_program_loaded(self, filename):
        """Draw the program again even when its name did not change.

        An edited program is announced under the same name.
        """
        self.load_program(filename, force=True)

    def load_program(self, filename=None, *, force=False, keep_view=False):
        if self._designer:
            return
        filename = filename or self._last_filename
        if not filename or not os.path.isfile(filename):
            return
        if not force and filename == self._last_filename and self._geometry is not None:
            return
        self._last_filename = filename
        self._redraw_timer.stop()
        setup = program_setup(self.datasource), tool_offset_in_effect(self.datasource)
        started = perf_counter()
        table_rotary = any(
            self.datasource.getAxisMotionOwners().get(axis, "head") == "table"
            for axis in ("A", "B", "C"))
        geometry = load_geometry(
            filename, self.datasource,
            colors={key: color.getRgb() for key, color in self._role_colors.items()},
            prefer_native=True, cpp_ok=not table_rotary)
        # Offsets are often set one axis after the other. A program that takes
        # long to read waits for the last of them.
        self._redraw_timer.setInterval(
            max(REDRAW_DELAY_MS, int((perf_counter() - started) * 1000)))
        self._geometry = geometry
        # What changes during the read may be missing in it.
        self._drawn_setup = setup[0], (
            setup[1] if getattr(geometry, "starting_tool_used", False) else None)
        if self._program_setup() != self._drawn_setup:
            self._schedule_redraw()
        if geometry is None:
            LOG.warning("Qt Quick 3D backplot produced no geometry for %s", filename)
            # Never leave the previous program's path on the screen.
            self._floating_wcs = set()
            self._rebuild_program_geometry()
            self.clearLivePlot()
            return
        self._floating_wcs = set(geometry.floating_wcs)
        self._seed_g92_state()
        self._sync_g92_shift()
        self._program_running = self._is_program_running()
        self._anchor_latched = self._program_running
        self._anchor_offset = (self._compute_anchor_offset()
                               if self._floating_wcs else None)
        self._rebuild_program_geometry()
        if self._program_view_on_load and not keep_view:
            self._show_loaded_program()
        LOG.info("Qt Quick 3D backplot loaded %s: %d WCS paths, %d segments",
                 filename, len(geometry.paths), geometry.added_segments)

    def _offset_columns(self):
        if not hasattr(self, "_offset_columns_cache"):
            try:
                self._offset_columns_cache = dict(self.datasource.getOffsetColumns() or {})
            except (AttributeError, RuntimeError, TypeError, ValueError):
                self._offset_columns_cache = {}
        return self._offset_columns_cache

    def _wcs_offsets(self, wcs_index):
        columns = self._offset_columns()
        try:
            entry = self.datasource.getWcsOffsets().get(wcs_index)
            values = list(entry) if entry is not None else []
        except (AttributeError, RuntimeError, TypeError, ValueError, KeyError):
            values = []

        def table_value(name):
            index = columns.get(name)
            if index is None:
                return None
            try:
                return float(values[index])
            except (IndexError, TypeError, ValueError):
                return None

        x = table_value("X") or 0.0
        y = table_value("Y") or 0.0
        z = table_value("Z") or 0.0
        rotation = table_value("R") or 0.0

        # Prefer live status values for the active WCS: the offset-table
        # snapshot can be stale or not yet loaded, which drew the active path
        # at program coordinates while the tool sat at program + offset.
        if wcs_index == self._active_wcs_index:
            live = self._active_wcs_offset
            if isinstance(live, (list, tuple)):
                if len(live) > 0:
                    x = float(live[0])
                if len(live) > 1:
                    y = float(live[1])
                if len(live) > 2:
                    z = float(live[2])
            # A rotation of 0 only counts once the status has reported one: at
            # start-up it can read 0 before the parameter file is loaded.
            live_rotation = float(self._active_rotation or 0.0)
            if live_rotation != 0.0 or self._rotation_reported:
                rotation = live_rotation

        return x, y, z, rotation

    def _machine_box_bounds(self):
        """The machine box, or None when an axis has no limits to draw it by."""
        limits = self._axis_limits()
        if limits is None or max(map(abs, limits)) >= UNLIMITED:
            return None
        return limits

    def _axis_limits(self):
        """The X, Y and Z limits as LinuxCNC reports them."""
        try:
            axes = self.datasource.getAxis()
            return tuple(float(axes[index][key]) for index in range(3)
                         for key in ("min_position_limit", "max_position_limit"))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return None

    # -- coordinates and live position ------------------------------------

    def update_g5x_offset(self, offset):
        if offset is not None:
            self._active_wcs_offset = tuple(offset)
        self._refresh_path_transforms()

    @Slot(object)
    def on_offset_table_changed(self, _offset_table=None):
        self._refresh_path_transforms()

    def update_g92_offset(self, offset):
        if offset is not None:
            values = list(offset)[:3]
            while len(values) < 3:
                values.append(0.0)
            self._g92_offset = tuple(float(value) for value in values)
        if self._floating_wcs:
            self._update_floating_anchor()
        self._sync_g92_shift()
        self._refresh_path_transforms()

    def update_g5x_index(self, index):
        try:
            self._active_wcs_index = int(index)
        except (TypeError, ValueError):
            pass
        self._refresh_path_transforms()

    def update_rotation_xy(self, rotation):
        self._rotation_reported = True
        try:
            self._active_rotation = float(rotation)
        except (TypeError, ValueError):
            self._active_rotation = 0.0
        self._refresh_path_transforms()

    @Slot(object)
    @Slot(int)
    def update_tool_number(self, tool_number):
        """Rebuild the tool body when the spindle tool changes."""
        try:
            self._tool_number = int(tool_number)
        except (TypeError, ValueError):
            self._tool_number = 0
        self._rebuild_tool()
        self._schedule_redraw()

    @Slot(object)
    def update_tool_table(self, *_args):
        """Rebuild the tool body when the tool table or TLO changes."""
        self._rebuild_tool()
        self._schedule_redraw()

    # -- live trail (breadcrumbs) -----------------------------------------

    def _poll_live_position(self):
        """Sample LinuxCNC at a fixed rate independent of the status plugin."""
        stat = getattr(self, "_stat", None)
        if stat is None:
            return
        try:
            with self._recorder.lock:
                stat.poll()
                readings = self._recorder.take()
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return
        attribute = "actual_position" if self._use_actual_position else "position"
        position = getattr(stat, attribute, None)
        if position is None:
            position = (getattr(stat, "position", None)
                        or getattr(stat, "actual_position", None))
        if position is None:
            return
        try:
            self.update_position(tuple(position), readings)
        except (TypeError, ValueError):
            return

    def _current_motion_line(self):
        """G-code line currently being executed, or 0 when unknown."""
        stat = getattr(self, "_stat", None)
        try:
            line = int(getattr(stat, "motion_line", 0) or 0)
        except (TypeError, ValueError):
            line = 0
        if line > 0:
            return line

        status = getattr(self.datasource, "_status", None)
        channel = getattr(status, "motion_line", None)
        try:
            line = int(getattr(channel, "value", 0) or 0)
        except (TypeError, ValueError):
            line = 0
        if line > 0:
            return line
        stat = getattr(status, "stat", None)
        try:
            return max(0, int(getattr(stat, "motion_line", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _trail_lines(self, line=0):
        """The G-code lines the tool may be on, as a range; without the *line*
        of a reading, the lines it may be on now.

        LinuxCNC joins a run of short, nearly straight moves into one move
        (G64 P) and reports only the last of their lines, so the tool can be
        anywhere on the lines since the one reported before. The actual
        position also lags the reported line, so a few reports are kept.
        """
        line = line or self._current_motion_line()
        reported = self._reported_lines
        if line > 0 and (not reported or line != reported[-1]):
            if reported and line < reported[-1]:
                # A loop, a subroutine or another program.
                reported.clear()
            reported.append(line)
        if not reported:
            return range(0)
        return range(reported[0], reported[-1] + 1)

    def _segments_of_motion_lines(self, lines):
        """Starts, directions and squared lengths of the program segments made by
        the given G-code lines; None when they draw nothing, or too much to
        search at every sample. The tool is on the same lines for many samples,
        so the answer is kept."""
        found = lines, self.path_groups.revision
        if found == self._near_lines:
            return self._near_segments
        self._near_lines, self._near_segments = found, None
        starts, ends = [], []
        for row in self.path_groups.rows():
            indices = row.segments_of_lines(lines)
            if indices.size > TRAIL_MAX_SEGMENTS:
                return None
            if indices.size:
                starts.append(row.world_points(row.starts[indices]))
                ends.append(row.world_points(row.ends[indices]))
        if starts:
            starts = np.concatenate(starts)
            directions = np.concatenate(ends) - starts
            length_sq = np.einsum("ij,ij->i", directions, directions)
            # The nearest spot of a segment without a length is its start.
            length_sq[length_sq <= 1e-24] = math.inf
            self._near_segments = starts, directions, length_sq
        return self._near_segments

    def _nearest_on_motion_lines(self, point, lines):
        """The spot nearest to *point* on the segments of the given G-code lines,
        and its squared distance; ``(None, None)`` without such segments."""
        if not lines or not hasattr(self, "path_groups"):
            return None, None
        segments = self._segments_of_motion_lines(lines)
        if segments is None:
            return None, None
        starts, directions, length_sq = segments
        offsets = np.array(point, dtype=np.float64) - starts
        along = np.einsum("ij,ij->i", offsets, directions)
        along /= length_sq
        np.maximum(along, 0.0, out=along)
        np.minimum(along, 1.0, out=along)
        spots = directions * along[:, None]
        offsets -= spots
        distance_sq = np.einsum("ij,ij->i", offsets, offsets)
        nearest = int(distance_sq.argmin())
        return (tuple((starts[nearest] + spots[nearest]).tolist()),
                float(distance_sq[nearest]))

    def _snapped_trail_point(self, point, line=0):
        """Project the live tip onto the program segment it is on.

        Actual-position feedback carries following error and encoder noise at
        speed, which makes a raw breadcrumb wander around the programmed path.
        Samples farther than 0.25 mm / 0.01 in from the path are kept raw, so
        the trail always shows where the tool really is. A wider limit makes
        it jump ahead to the next segment and wait there for the tool.
        """
        tolerance = 0.25 if self._is_metric else 0.01
        snapped, distance_sq = self._nearest_on_motion_lines(
            point, self._trail_lines(line))
        if snapped is not None and distance_sq <= tolerance * tolerance:
            return snapped
        return point

    def _extends_trail(self, point):
        """True when *point* only lengthens the straight stretch being drawn.

        At a slow feed the samples lie much closer together than one pixel. A
        line made of such short pieces has gaps that show the path below it,
        and it would soon use up the trail's length.
        """
        trail = self._trail
        if len(trail) < 2 or trail[-1] is None or trail[-2] is None:
            return False
        tolerance = 0.0025 if self._is_metric else 0.0001
        (x, y, z), (lx, ly, lz) = trail[-2], trail[-1]
        lx, ly, lz = lx - x, ly - y, lz - z
        px, py, pz = point[0] - x, point[1] - y, point[2] - z
        if self._trail_direction is None:
            length = math.sqrt(px * px + py * py + pz * pz)
            if length < tolerance * 10.0:
                return True
            dx, dy, dz = px / length, py / length, pz / length
        else:
            dx, dy, dz = self._trail_direction
        last_along = lx * dx + ly * dy + lz * dz
        along = px * dx + py * dy + pz * dz
        if along < last_along:
            return False
        if self._trail_direction is None:
            ox, oy, oz = (lx - dx * last_along, ly - dy * last_along,
                          lz - dz * last_along)
        else:
            ox, oy, oz = px - dx * along, py - dy * along, pz - dz * along
        if ox * ox + oy * oy + oz * oz > tolerance * tolerance:
            return False
        self._trail_direction = dx, dy, dz
        return True

    def _append_trail_point(self, point):
        """Append one breadcrumb; True when the trail has changed."""
        if self._trail and self._trail[-1] is not None:
            last = self._trail[-1]
            dx = point[0] - last[0]
            dy = point[1] - last[1]
            dz = point[2] - last[2]
            if dx * dx + dy * dy + dz * dz <= 1e-12:
                return False

        if self._extends_trail(point):
            self._trail[-1] = point
        else:
            self._trail.append(point)
            self._trail_direction = None
        return True

    @staticmethod
    def _trail_segments(trail):
        """The line segments of *trail* in scene coordinates, without the gaps."""
        gap = (math.nan,) * 3
        points = np.fromiter(
            chain.from_iterable(gap if spot is None else spot for spot in trail),
            np.float32, 3 * len(trail)).reshape(-1, 3)
        if len(points) < 2:
            return np.zeros((0, 3), dtype=np.float32)
        segments = np.empty((2 * (len(points) - 1), 3), dtype=np.float32)
        segments[0::2], segments[1::2] = points[:-1], points[1:]
        drawn = np.isfinite(segments).all(axis=1).reshape(-1, 2).all(axis=1)
        return map_points_to_quick3d(segments[np.repeat(drawn, 2)])

    def _draw_trail(self):
        """Draw the end of the trail; a long one becomes a finished section."""
        trail = self._trail
        finished = len(trail) > TRAIL_SECTION_POINTS
        if finished or len(trail) - self._trail_settled > 100:
            # The last point may still move on along a straight stretch, so what
            # is settled ends at the one before it and the trail goes on there.
            self._settled_segments = np.concatenate((
                self._settled_segments,
                self._trail_segments(trail[self._trail_settled:-1])))
            self._trail_settled = len(trail) - 2
        if finished:
            self.trail_sections.append(self._settled_segments, self._trail_limit)
            del trail[:-2]
            self._forget_settled()
        self.plot_data.trail.replace(np.concatenate((
            self._settled_segments,
            self._trail_segments(trail[self._trail_settled:]))))

    def _forget_settled(self):
        self._trail_settled = 0
        self._settled_segments = np.zeros((0, 3), dtype=np.float32)

    def _axis_position(self, position, joints=None):
        """Where the axes are for a position reported by LinuxCNC.

        Kinematics that hold the tool point report that point, which is not
        where X, Y and Z are. A sliding table is drawn where its joints are.
        """
        if self._table_joints is None:
            return position
        if joints is None:
            joints = (self._stat.joint_actual_position
                      if self._use_actual_position else self._stat.joint_position)
        return (*(joints[joint] for joint in self._table_joints), *position[3:])

    def _place_table(self):
        """Draw the table, the head and the work where the axes have moved them."""
        self.plot_data.place_table(
            *machine.scene_pose(self._motion.work),
            map_vector_to_quick3d(self._motion.shift))
        if (self.machine_parts.apply_axis_travel(self._motion.travel)
                or self._motion.moves_table):
            self._update_clip_reference()

    def _follow_tool(self, motion, reading=None):
        """Lengthen the trail to where the tool is, now or at a reading; True
        when that has changed it."""
        # Breadcrumbs follow the cutter tip, not the spindle/tool top.
        # Snap to the active program segment to suppress following-error
        # wander at speed. The trail is on the work and moves with it.
        tip = motion.on_work(self._tool_tip_position(motion, reading))
        if self._trail and self._tip_offset != self._trail_tip_offset:
            # Another tool, or another length: the tip did not travel there.
            self._trail.append(None)
            self._trail_direction = None
        self._trail_tip_offset = self._tip_offset
        return self._append_trail_point(self._snapped_trail_point(
            tip, 0 if reading is None else reading.line))

    def update_position(self, position, readings=()):
        """Move the tool to *position* and draw the trail up to there, through
        the *readings* recorded on the way."""
        if self._designer or position is None:
            return
        self._update_floating_anchor()
        longer = False
        if self._breadcrumbs_enabled:
            for reading in readings:
                self._trail_motion.move_to(
                    self._axis_position(reading.position, reading.joints))
                longer |= self._follow_tool(self._trail_motion, reading)
        self._position = tuple(map(float, position[:3]))
        if self._motion.move_to(self._axis_position(position)):
            self._place_table()
        self._update_tool_transform()
        self._apply_joint_feedback()
        if self._breadcrumbs_enabled:
            longer |= self._follow_tool(self._motion)
        if longer:
            self._draw_trail()

    @Slot()
    def clearLivePlot(self):
        if hasattr(self, "_recorder"):
            with self._recorder.lock:
                self._recorder.take()
        self._trail.clear()
        self._forget_settled()
        self._trail_direction = None
        self._reported_lines.clear()
        if hasattr(self, "plot_data"):
            self.trail_sections.clear()
            self.plot_data.trail.replace(np.zeros((0, 3), dtype=np.float32))

    # -- camera controls ----------------------------------------------------

    def _facing_view(self):
        """The view a fit should face: a lathe stays flat, a mill keeps X/Y/Z."""
        if self._is_lathe:
            return self._lathe_plan_view
        return self._active_view if self._active_view in FLAT_VIEWS else "P"

    def _drawn_program_box(self):
        """The box of the program, or of the machine without one, as drawn."""
        return (self._motion.drawn_work_box(self._program_bounds)
                or self._motion.drawn_limits_box(self._machine_bounds))

    def _active_center(self):
        bounds = self._drawn_program_box()
        if bounds is None:
            return (0.0, 0.0, 0.0)
        return tuple((bounds[i] + bounds[i + 1]) / 2.0 for i in (0, 2, 4))

    @Slot()
    def setViewP(self):
        self._active_view = "P"
        self.rig.set_view("P", self._active_center())

    @Slot()
    def setViewX(self):
        self._active_view = "X"
        self.rig.set_view("X", self._active_center())

    @Slot()
    def setViewY(self):
        self._active_view = "Y"
        self.rig.set_view("Y", self._active_center())

    @Slot()
    def setViewZ(self):
        self._active_view = "Z"
        self.rig.set_view("Z", self._active_center())

    @Slot()
    def setViewZ2(self):
        self._active_view = "Z2"
        self.rig.set_view("Z2", self._active_center())

    @Slot()
    def setViewXZ(self):
        self._active_view = self._lathe_plan_view = "XZ"
        self.rig.set_view("XZ", self._active_center())

    @Slot()
    def setViewXZ2(self):
        self._active_view = self._lathe_plan_view = "XZ2"
        self.rig.set_view("XZ2", self._active_center())

    @Slot()
    def setViewMachine(self):
        self._sync_machine_bounds()
        view = self._facing_view()
        self._active_view = "M"
        self.rig.fit_bounds(
            self._motion.drawn_limits_box(self._machine_bounds), view=view)

    @Slot()
    def setViewPath(self):
        """Look at the active work zero without changing the zoom."""
        self.rig.set_view(self._lathe_plan_view if self._is_lathe else "P",
                          self._motion.drawn(self._active_work_zero()))

    def _active_work_zero(self):
        index = self._active_wcs_index
        x, y, z, _rotation = self._wcs_offsets(index if index is not None else 0)
        return x, y, z

    @Slot()
    @Slot(str)
    def setViewProgram(self, view="p"):
        """Fit the program. "p" keeps the flat view the operator is using."""
        self._sync_machine_bounds()
        view = str(view or "p").upper()
        if view == "P" or view not in VIEW_DIRECTIONS:
            view = self._facing_view()
        self.rig.fit_bounds(self._drawn_program_box(), view=view)
        self.clearLivePlot()

    def _show_loaded_program(self):
        """Fit a program that was just loaded, from the angle in use."""
        if self._is_lathe or self._program_view_name.upper() != "P":
            self.setViewProgram(self._program_view_name)
            return
        self._sync_machine_bounds()
        self.rig.fit_bounds(self._drawn_program_box())
        self.clearLivePlot()

    @Slot()
    def setViewOrtho(self):
        self.rig.set_orthographic()

    @Slot()
    def setViewPersp(self):
        self.rig.set_perspective()

    @Slot(int)
    @Slot(str)
    @Slot(object)
    def setView(self, view):
        if isinstance(view, int):
            options = list(getSetting("backplot.view").enum_options or ())
            names = [option.split(":")[0] for option in options]
            if 0 <= view < len(names):
                view = names[view]
        dispatch = {name: getattr(self, "setView" + name, None)
                    for name in ("P", "X", "Y", "Z", "Z2", "XZ", "XZ2", "Machine")}
        dispatch["M"] = self.setViewMachine
        handler = dispatch.get(str(view or "P").upper(), self.setViewP)
        if handler is not None:
            handler()

    @Slot(bool)
    @Slot(object)
    def viewPerspective(self, perspective):
        self.setViewPersp() if perspective else self.setViewOrtho()

    @Slot()
    def zoomIn(self):
        self.rig.zoom(0.9)

    @Slot()
    def zoomOut(self):
        self.rig.zoom(1.1)

    # -- touch and camera-orientation gizmo -------------------------------

    def _on_pinch_start(self, x, y):
        self.rig.set_depth(self._orbit_anchor(x, y))

    def _on_pinch_zoom(self, factor):
        if factor > 0.0 and math.isfinite(factor):
            self.rig.zoom(factor)

    def _on_pinch_pan(self, dx, dy):
        width, height = self._viewport_size()
        self.rig.pan(dx, dy, width, height)

    def _on_pinch_rotate(self, degrees, x, y):
        if degrees:
            self.rig.orbit(degrees, 0.0, self.rig.point_at_center_depth(
                *self.rig.view_ray(x, y)))

    def _on_view_requested(self, axis):
        handler = {
            "X": self.setViewX, "Y": self.setViewY, "Z": self.setViewZ,
            "P": self.setViewP,
        }.get(str(axis or "").upper())
        if handler is not None:
            handler()

    def _sync_nav_helper(self):
        """Push the current camera basis and ``navHelper*`` config to QML."""
        if not hasattr(self, "plot_data") or not hasattr(self, "rig"):
            return
        props = self._nav_helper_props
        enabled = bool(props.get("enabled") or False)
        size = props.get("size") or QSize(96, 96)
        padding = props.get("padding") or QSize(12, 12)
        labels = props.get("labels") or ["X", "Y", "Z"]
        labels = [str(label) for label in labels]
        width = max(int(size.width()), 48)
        height = max(int(size.height()), 48)
        axis_color = props.get("axis_color")
        config = {
            "enabled": enabled,
            "anchor": str(props.get("anchor") or "lower-left"),
            "width": width,
            "height": height,
            "padding_x": max(int(padding.width()), 0),
            "padding_y": max(int(padding.height()), 0),
            "labels_visible": bool(props.get("labels_visible", True)),
            "labels": labels,
            "length": max(10.0, min(width, height) * 0.34),
            "pickable": bool(props.get("pickable", True)),
            "axis_color": (QColor(axis_color).name()
                           if isinstance(axis_color, QColor) else "#b8c2cc"),
        }
        axes = []
        if enabled:
            forward = (-self.rig._offset).normalized()
            up = self.rig._up
            right = QVector3D.crossProduct(forward, up).normalized()
            true_up = QVector3D.crossProduct(right, forward).normalized()
            for name, vector, color in (
                ("X", QVector3D(1.0, 0.0, 0.0),
                 self._nav_helper_x_axis_color.name()),
                ("Y", QVector3D(0.0, 0.0, -1.0),
                 self._nav_helper_y_axis_color.name()),
                ("Z", QVector3D(0.0, 1.0, 0.0),
                 self._nav_helper_z_axis_color.name()),
            ):
                axes.append({
                    "axis": name,
                    "dx": QVector3D.dotProduct(vector, right),
                    "dy": -QVector3D.dotProduct(vector, true_up),
                    "depth": QVector3D.dotProduct(vector, forward),
                    "color": color,
                })
        self.plot_data.set_nav_helper(axes, config)

    # -- visibility and host-widget properties ----------------------------

    @Slot(bool)
    @Slot(object)
    def showGrid(self, show):
        self._sync_machine_bounds()
        self.plot_data.gridVisible = bool(show)

    @Slot(bool)
    @Slot(object)
    def showMachineBounds(self, show):
        show = bool(show)
        self._sync_machine_bounds()
        self.plot_data.machineBoundsVisible = show
        self._rebuild_grid()
        setting = getSetting("backplot.show-machine-bounds")
        if setting is not None and setting.value != show:
            setting.setValue(show)

    @Slot()
    def toggleMachineBounds(self):
        self.showMachineBounds(not bool(self.plot_data.machineBoundsVisible))

    @Slot(bool)
    @Slot(object)
    def showProgramBounds(self, show):
        show = bool(show)
        self.plot_data.programBoundsVisible = show
        self._sync_program_marks()
        setting = getSetting("backplot.show-program-bounds")
        if setting is not None and setting.value != show:
            setting.setValue(show)

    @Slot()
    def toggleProgramBounds(self):
        self.showProgramBounds(not bool(self.plot_data.programBoundsVisible))

    def _sync_program_marks(self):
        """The program box carries its ticks and numbers; each of them can also
        be shown without the box."""
        bounds = bool(self.plot_data.programBoundsVisible)
        enabled = self._enable_program_ticks
        self.plot_data.programTicksVisible = enabled and (
            bounds or self._show_program_ticks)
        self.plot_data.programLabelsVisible = enabled and (
            bounds or self._show_program_labels)

    @Slot(bool)
    @Slot(object)
    def showProgramTicks(self, show):
        self._show_program_ticks = bool(show)
        self._sync_program_marks()

    @Slot(bool)
    @Slot(object)
    def showProgramLabels(self, show):
        self._show_program_labels = bool(show)
        self._sync_program_marks()

    @Slot(bool)
    @Slot(object)
    def showMachineTicks(self, show):
        self._show_machine_ticks = bool(show)
        self.plot_data.machineTicksVisible = self._show_machine_ticks

    @Slot()
    def toggleMachineTicks(self):
        self.showMachineTicks(not self._show_machine_ticks)

    @Slot(bool)
    @Slot(object)
    def showMachineLabels(self, show):
        self._show_machine_labels = bool(show)
        self.plot_data.machineLabelsVisible = self._show_machine_labels

    @Slot()
    def toggleMachineLabels(self):
        self.showMachineLabels(not self._show_machine_labels)

    @Slot(bool)
    @Slot(object)
    def enable_panning(self, enabled):
        if hasattr(self, "navigation"):
            self.navigation.pan_mode = bool(enabled)
        if hasattr(self, "plot_data"):
            self.plot_data.panning = bool(enabled)

    @Slot(bool)
    @Slot(object)
    def showWcsOrigins(self, show):
        self.plot_data.wcsOriginsVisible = bool(show)

    @Slot(bool)
    @Slot(object)
    def showRapids(self, show):
        self._show_rapids = bool(show)
        self._sync_shown_paths()

    @Slot(bool)
    @Slot(object)
    def showG53Moves(self, show):
        """Show or hide the rapids to, at and from a G53, G28 or G30 position."""
        self._show_g53_moves = bool(show)
        self._sync_shown_paths()

    def _sync_shown_paths(self):
        self.path_groups.show(rapids=self._show_rapids,
                              machine_moves=self._show_g53_moves)
        self._program_bounds = self.path_groups.world_bounds()
        self._rebuild_program_bounds()
        self._rebuild_offset_transitions()

    @Slot(bool)
    @Slot(object)
    def showSpindle(self, show):
        self._show_spindle = bool(show)
        if hasattr(self, "machine_parts"):
            self.machine_parts.set_spindle_visible(self._show_spindle)
        # The cutter bit is not the spindle; leave it visible.
        if hasattr(self, "plot_data"):
            self.plot_data.toolVisible = bool(self._tool_shape.visible)

    @Slot(bool)
    @Slot(object)
    def showMachine(self, show):
        self._show_machine = bool(show)
        if hasattr(self, "plot_data"):
            self.plot_data.machineVisible = self._show_machine
        if hasattr(self, "machine_parts"):
            self.machine_parts.set_enabled(self._show_machine)

    @Slot(bool)
    @Slot(object)
    def showMultiColorPath(self, show):
        self._multitool_colors = bool(show)

    @Slot()
    def toggleMultiColorPath(self):
        self.showMultiColorPath(not self._multitool_colors)

    @Slot(bool)
    @Slot(object)
    def showFPS(self, show):
        self._show_fps = bool(show)

    @Slot(int)
    @Slot(object)
    def setAntialiasing(self, level):
        """0 is off; 1, 2 and 3 are 2, 4 and 8 samples per pixel."""
        self.plot_data.antialiasing = level

    @Slot(bool)
    @Slot(object)
    def showContactShading(self, show):
        self.plot_data.contactShading = bool(show)

    @Slot(int)
    @Slot(object)
    def setTracerLength(self, choice):
        """How much of the live trail stays: an index of TRAIL_LENGTHS."""
        self._trail_limit = TRAIL_LENGTHS[choice]
        self.trail_sections.trim(self._trail_limit)

    @Slot(bool)
    @Slot(object)
    def showSurface(self, show):
        # The legacy VTK "points surface" was a hard-coded probe demo, not a
        # data-driven mode; keep the setting as state for config compatibility
        # but do not draw it. Machine geometry belongs in MACHINE_PARTS.
        self._show_surface = bool(show)
        LOG.debug("Qt Quick 3D showSurface is deprecated (legacy probe demo)")

    @Slot(bool)
    def alphaBlend(self, alpha):
        self._alpha_blend = bool(alpha)

    @Slot(bool)
    def enableMultiTouch(self, enabled):
        if hasattr(self, "plot_data"):
            self.plot_data.touchEnabled = bool(enabled)
        # Touch and click-to-pick compete for the same surface; QML disables
        # the single-click picker while pinch navigation is active.

    @Slot(bool)
    def enableBreadcrumbs(self, enabled):
        self._breadcrumbs_enabled = bool(enabled)
        if hasattr(self, "plot_data"):
            self.plot_data.trailVisible = self._breadcrumbs_enabled
        if not self._breadcrumbs_enabled:
            self.clearLivePlot()

    @Slot(bool)
    def setProgramViewWhenLoadingProgram(self, enabled, view="p"):
        self._program_view_on_load = bool(enabled)
        self._program_view_name = str(view or "p")

    # -- API-parity methods ------------------------------------------------

    @Slot()
    def reapplyNavHelperConfig(self):
        """Re-read ``navHelper*`` properties into the 2D orientation gizmo."""
        self._sync_nav_helper()

    @Slot()
    def printView(self):
        """Save a PNG snapshot of the current plot view.

        ``printView`` writes a real image next to the
        loaded program (or the temp dir) so the button has an effect.
        """
        if self._designer or not hasattr(self, "quick_widget"):
            return
        if not isValid(self.quick_widget):
            return
        try:
            image = self.quick_widget.grabFramebuffer()
        except (AttributeError, RuntimeError):
            LOG.debug("printView: framebuffer grab unavailable", exc_info=True)
            return
        directory = os.path.dirname(self._last_filename) if self._last_filename else ""
        if not directory or not os.path.isdir(directory):
            import tempfile
            directory = tempfile.gettempdir()
        path = os.path.join(directory, "backplot_view.png")
        try:
            image.save(path)
            LOG.info("printView: saved %s", path)
        except Exception:
            LOG.exception("printView: failed to save %s", path)

    @Slot(bool)
    def on_run_state_changed(self, running=False):
        self._running = bool(running)
        self._program_running = self._running
        self._anchor_latched = self._running
        if self._floating_wcs:
            self._update_floating_anchor()
        if self._sync_g92_shift():
            self._refresh_path_transforms()
        # LinuxCNC stores new G28 and G30 positions when it leaves MDI mode.
        self._schedule_redraw()

    @Slot(object)
    def update_joints(self, joint_values):
        if not joint_values:
            return
        self._joints = tuple(float(value) for value in joint_values)
        if hasattr(self, "machine_parts"):
            self.machine_parts.apply_joint_values(self._joints)

    @Slot(int)
    def update_active_wcs(self, wcs_index):
        self.update_g5x_index(wcs_index)

    @Slot(object)
    def update_tool(self, *_args):
        self._rebuild_tool()

    def tlo(self, _tlo):
        # Tool length offset is read live from status; kept for API parity.
        pass

    @Slot(int)
    @Slot(object)
    def motion_type(self, _value):
        pass

    def _role_property(role):
        def getter(self):
            return self._role_colors[role]
        def setter(self, color):
            self._role_colors[role] = QColor(color)
            if hasattr(self, "plot_data"):
                setattr(self.plot_data, role + "Color", QColor(color).name())
            # Path geometry is grouped by role at load time, so a colour change
            # only needs the material colours refreshed -- no re-parse.
            if hasattr(self, "path_groups"):
                self.path_groups.set_colors(self._role_color_map())
        return Property(QColor, getter, setter,
                        freset=reset_to(role + "Color", lambda self: QColor(self._default_role_colors[role])))

    traverseColor = _role_property("traverse")
    arcfeedColor = _role_property("arcfeed")
    feedColor = _role_property("feed")
    dwellColor = _role_property("dwell")
    userColor = _role_property("user")

    @Property(QColor, freset=reset_to("backgroundColor", lambda self: QColor(self.DEFAULT_BACKGROUND)))
    def backgroundColor(self):
        return self._background_color

    @backgroundColor.setter
    def backgroundColor(self, color):
        self._background_color = QColor(color)
        self._apply_background()

    @Property(QColor, freset=reset_to("backgroundColor2", lambda self: QColor()))
    def backgroundColor2(self):
        """Top colour. The background is one solid colour until this is set."""
        if self._background_color2 is None:
            return self._background_color
        return self._background_color2

    @backgroundColor2.setter
    def backgroundColor2(self, color):
        color = QColor(color)
        self._background_color2 = color if color.isValid() else None
        self._apply_background()

    def _apply_background(self):
        if hasattr(self, "plot_data"):
            self.plot_data.backgroundColor = self._background_color.name()
            self.plot_data.backgroundColor2 = self.backgroundColor2.name()

    @Property(bool, freset=reset_to("enableProgramTicks", True))
    def enableProgramTicks(self):
        return self._enable_program_ticks

    @enableProgramTicks.setter
    def enableProgramTicks(self, value):
        self._enable_program_ticks = bool(value)
        if hasattr(self, "plot_data"):
            self._sync_program_marks()

    @Property(bool, freset=reset_to("gridVisible", False))
    def gridVisible(self):
        return getattr(getattr(self, "plot_data", None), "gridVisible", False)

    @gridVisible.setter
    def gridVisible(self, value):
        self.showGrid(value)

    @Property(bool, freset=reset_to("wcsOriginsVisible", True))
    def wcsOriginsVisible(self):
        return bool(getattr(self.plot_data, "wcsOriginsVisible", True))

    @wcsOriginsVisible.setter
    def wcsOriginsVisible(self, value):
        self.showWcsOrigins(value)

    @Property(bool, freset=reset_to("machineBoundsVisible", True))
    def machineBoundsVisible(self):
        return getattr(getattr(self, "plot_data", None), "machineBoundsVisible", True)

    @machineBoundsVisible.setter
    def machineBoundsVisible(self, value):
        self.showMachineBounds(value)

    @Property(bool, freset=reset_to("programBoundsVisible", False))
    def programBoundsVisible(self):
        return getattr(getattr(self, "plot_data", None), "programBoundsVisible", False)

    @programBoundsVisible.setter
    def programBoundsVisible(self, value):
        self.showProgramBounds(value)

    @Property(QColor, freset=reset_to("navHelperXAxisColor", lambda self: QColor(255, 60, 60)))
    def navHelperXAxisColor(self):
        return self._nav_helper_x_axis_color

    @navHelperXAxisColor.setter
    def navHelperXAxisColor(self, color):
        self._nav_helper_x_axis_color = QColor(color)
        self._sync_nav_helper()

    @Property(QColor, freset=reset_to("navHelperYAxisColor", lambda self: QColor(60, 220, 60)))
    def navHelperYAxisColor(self):
        return self._nav_helper_y_axis_color

    @navHelperYAxisColor.setter
    def navHelperYAxisColor(self, color):
        self._nav_helper_y_axis_color = QColor(color)
        self._sync_nav_helper()

    @Property(QColor, freset=reset_to("navHelperZAxisColor", lambda self: QColor(80, 120, 255)))
    def navHelperZAxisColor(self):
        return self._nav_helper_z_axis_color

    @navHelperZAxisColor.setter
    def navHelperZAxisColor(self, color):
        self._nav_helper_z_axis_color = QColor(color)
        self._sync_nav_helper()

    @staticmethod
    def _nav_prop(qt_type, key, default):
        def getter(self):
            value = self._nav_helper_props.get(key)
            if value is None:
                return default() if callable(default) else default
            return value

        def setter(self, value):
            self._nav_helper_props[key] = value
            self._sync_nav_helper()

        def reset(self):
            self._nav_helper_props.pop(key, None)
            self._sync_nav_helper()

        return Property(qt_type, getter, setter, freset=reset)

    # Retained for panels and helper widgets. Values are retained
    # for panels and helper widgets that configure these through Designer.
    navHelperEnabled = _nav_prop(bool, "enabled", False)
    navHelperAnimate = _nav_prop(bool, "animate", False)
    navHelperShouldResetCamera = _nav_prop(bool, "should_reset_camera", False)
    navHelperKeyActivation = _nav_prop(str, "key_activation", "")
    navHelperAnchor = _nav_prop(str, "anchor", "lower-left")
    navHelperPadding = _nav_prop(QSize, "padding", lambda: QSize(12, 12))
    navHelperSize = _nav_prop(QSize, "size", lambda: QSize(96, 96))
    navHelperTotalLength = _nav_prop(float, "total_length", 0.0)
    navHelperHandleSize = _nav_prop(float, "handle_size", 0.0)
    navHelperNormalizedHandleDia = _nav_prop(float, "normalized_handle_dia", 0.0)
    navHelperContainerVisibility = _nav_prop(bool, "container_visibility", False)
    navHelperDragable = _nav_prop(bool, "dragable", False)
    navHelperPickable = _nav_prop(bool, "pickable", True)
    navHelperShaftResolution = _nav_prop(int, "shaft_resolution", 0)
    navHelperHandleResolution = _nav_prop(int, "handle_resolution", 0)
    navHelperHandleVisibility = _nav_prop(bool, "handle_visibility", False)
    navHelperLabelsVisible = _nav_prop(bool, "labels_visible", True)
    navHelperLabels = _nav_prop("QStringList", "labels",
                                lambda: ["X", "Y", "Z"])
    navHelperAxisColor = _nav_prop(QColor, "axis_color",
                                   lambda: QColor("#b8c2cc"))
    navHelperContainerCircumferentialResolution = _nav_prop(
        int, "container_circumferential_resolution", 0)
    navHelperContainerRadialResolution = _nav_prop(
        int, "container_radial_resolution", 0)
    navHelperAnimatorTotalFrames = _nav_prop(int, "animator_total_frames", 0)
    navHelperProcessEvents = _nav_prop(bool, "process_events", False)
    navHelperManagesCursor = _nav_prop(bool, "manages_cursor", False)
    navHelperPriority = _nav_prop(float, "priority", 0.0)
