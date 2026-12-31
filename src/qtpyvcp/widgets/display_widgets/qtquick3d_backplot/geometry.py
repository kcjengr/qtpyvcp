"""Qt Quick 3D geometry adapters for the shared backplot data model.

Qt Quick 3D custom geometry is a packed vertex buffer.  Keeping this
conversion in one small adapter makes the LinuxCNC parser and
``BackplotGeometry`` renderer agnostic.
"""

import numpy as np
from PySide6.QtCore import Property, QObject, Signal, Slot
from PySide6.QtGui import QQuaternion, QVector3D
from PySide6.QtQuick3D import QQuick3DGeometry


def map_vector_to_quick3d(vector):
    """Convert a CNC Z-up vector to Quick 3D's Y-up coordinate system."""
    x, y, z = vector
    return QVector3D(float(x), float(z), float(-y))


def map_points_to_quick3d(points):
    """Convert an ``(N, 3)`` CNC point array to Quick 3D scene coordinates."""
    vertices = np.asarray(points, dtype=np.float32).reshape(-1, 3)
    if not vertices.size:
        return vertices
    return np.ascontiguousarray(
        vertices[:, (0, 2, 1)] * np.asarray((1.0, 1.0, -1.0), dtype=np.float32))


def map_point_from_quick3d(point):
    """Convert a Quick 3D scene point back to CNC (Z-up) coordinates."""
    x, y, z = (float(value) for value in point)
    return np.asarray((x, -z, y), dtype=np.float64)


class LineGeometry(QQuick3DGeometry):
    """A mutable list of independent 3D line segments."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("backplot_lines")
        self.setPrimitiveType(QQuick3DGeometry.PrimitiveType.Lines)
        self.setStride(3 * np.dtype(np.float32).itemsize)
        self.addAttribute(QQuick3DGeometry.Attribute.PositionSemantic, 0,
                          QQuick3DGeometry.Attribute.F32Type)
        self.replace(np.zeros((0, 3), dtype=np.float32))

    def replace(self, points):
        """Replace the segment endpoint array and refresh Quick 3D's bounds."""
        vertices = np.ascontiguousarray(points, dtype=np.float32).reshape(-1, 3)
        self.setVertexData(vertices.tobytes())
        if vertices.size:
            minimum = vertices.min(axis=0)
            maximum = vertices.max(axis=0)
            self.setBounds(QVector3D(*map(float, minimum)),
                           QVector3D(*map(float, maximum)))
        else:
            self.setBounds(QVector3D(), QVector3D())
        self.update()


class Quick3DPlotData(QObject):
    """QML-facing style properties and shared overlay geometries.

    Motion paths are *not* held here: they live in
    :class:`~.paths.PathGroupModel`, one row per WCS/motion role, so work-offset
    changes never rewrite vertex buffers.  This object keeps the overlay
    geometries (grid, axes, bounds, trail, highlight), the projection state and
    the motion-role colours.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._geometries = {name: LineGeometry() for name in (
            "grid", "axesX", "axesY", "axesZ", "machineBounds",
            "programBounds", "trail", "highlight", "transitions", "origins",
            "machineTicks", "programTicks",
        )}
        for name, geometry in self._geometries.items():
            geometry.setObjectName("backplot_" + name)
        self._background = "#101820"
        self._background2 = "#101820"
        self._colors = {
            "traverse": "#c82323",
            "arcfeed": "#6e6eff",
            "feed": "#d2d2ff",
            "dwell": "#0000ff",
            "user": "#0064ff",
            "grid": "#454d55",
            "axesX": "#ff3c3c",
            "axesY": "#3cdc3c",
            "axesZ": "#5078ff",
            "bounds": "#b8c2cc",
            "trail": "#00ffff",
            "highlight": "#ffe633",
            "transition": "#6e6eff",
            "wcsOrigin": "#ffb347",
        }
        self._grid_visible = False
        self._machine_bounds_visible = True
        self._program_bounds_visible = False
        self._machine_ticks_visible = False
        self._machine_labels_visible = False
        self._program_ticks_visible = False
        self._program_labels_visible = False
        self._perspective = False
        self._panning = False
        # Qt Quick 3D orthographic magnification is pixels per world unit, so
        # 1.0 shows one unit per pixel. A real fit replaces this at startup.
        self._ortho_magnification = 1.0
        self._tool_kind = "none"
        self._tool_visible = False
        self._tool_color = "#d2d2d7"
        self._tool_mesh = None
        self._tool_position = QVector3D()
        self._tool_scale = QVector3D(1.0, 1.0, 1.0)
        self._work_position = QVector3D()
        self._work_rotation = QQuaternion()
        self._table_shift = QVector3D()
        self._machine_visible = True
        self._wcs_origins_visible = True
        self._trail_visible = True
        self._antialiasing = 2
        self._contact_shading = False
        self._touch_enabled = False
        self._highlight_offset = QVector3D()
        self._highlight_right = QVector3D()
        self._highlight_up = QVector3D()
        self._nav_axes = []
        self._nav_config = {}
        self._nav_revision = 0
        self._camera_revision = 0
        self._end_on_axis = -1

    colorChanged = Signal()
    toolChanged = Signal()
    toolMoved = Signal()
    tableChanged = Signal()
    visibilityChanged = Signal()
    qualityChanged = Signal()
    cameraChanged = Signal()
    endOnAxisChanged = Signal()
    navHelperChanged = Signal()
    touchChanged = Signal()
    picked = Signal(QVector3D, QVector3D)
    pinchStarted = Signal(float, float)
    pinchZoomed = Signal(float)
    pinchPanned = Signal(float, float)
    pinchRotated = Signal(float, float, float)
    viewRequested = Signal(str)

    @Slot(QVector3D, QVector3D)
    def reportPick(self, near, far):
        """Called from QML with the click ray; forwards it to Python."""
        self.picked.emit(near, far)

    @Slot(float, float)
    def pinchStart(self, x, y):
        self.pinchStarted.emit(float(x), float(y))

    @Slot(float)
    def pinchZoom(self, factor):
        self.pinchZoomed.emit(float(factor))

    @Slot(float, float)
    def pinchPan(self, dx, dy):
        self.pinchPanned.emit(float(dx), float(dy))

    @Slot(float, float, float)
    def pinchRotate(self, degrees, x, y):
        self.pinchRotated.emit(float(degrees), float(x), float(y))

    @Slot(str)
    def requestView(self, axis):
        self.viewRequested.emit(str(axis))

    @Property(bool, notify=toolChanged)
    def machineVisible(self):
        return self._machine_visible

    @machineVisible.setter
    def machineVisible(self, value):
        value = bool(value)
        if value != self._machine_visible:
            self._machine_visible = value
            self.toolChanged.emit()

    @Property(QVector3D, notify=tableChanged)
    def workPosition(self):
        """Where the table has taken the work: the program, the work offsets
        and the trail keep machine coordinates and are placed by this."""
        return self._work_position

    @Property(QQuaternion, notify=tableChanged)
    def workRotation(self):
        return self._work_rotation

    @Property(QVector3D, notify=tableChanged)
    def tableShift(self):
        """How far the table has moved, without its rotation."""
        return self._table_shift

    def place_table(self, work_position, work_rotation, table_shift):
        placed = work_position, work_rotation, table_shift
        if placed != (self._work_position, self._work_rotation,
                      self._table_shift):
            (self._work_position, self._work_rotation,
             self._table_shift) = placed
            self.tableChanged.emit()

    def geometry(self, name):
        return self._geometries[name]

    def _geometry_property(name):
        return Property(QObject, lambda self: self.geometry(name), constant=True)

    grid = _geometry_property("grid")
    axesX = _geometry_property("axesX")
    axesY = _geometry_property("axesY")
    axesZ = _geometry_property("axesZ")
    machineBounds = _geometry_property("machineBounds")
    programBounds = _geometry_property("programBounds")
    trail = _geometry_property("trail")
    highlight = _geometry_property("highlight")
    transitions = _geometry_property("transitions")
    origins = _geometry_property("origins")
    machineTicks = _geometry_property("machineTicks")
    programTicks = _geometry_property("programTicks")

    def _string_property(name, notify=colorChanged):
        return Property(str, lambda self: self._colors[name],
                        lambda self, value: self._set_color(name, value),
                        notify=notify)

    def _set_color(self, name, value):
        value = str(value)
        if value != self._colors[name]:
            self._colors[name] = value
            self.colorChanged.emit()

    traverseColor = _string_property("traverse")
    arcfeedColor = _string_property("arcfeed")
    feedColor = _string_property("feed")
    dwellColor = _string_property("dwell")
    userColor = _string_property("user")
    gridColor = _string_property("grid")
    axesXColor = _string_property("axesX")
    axesYColor = _string_property("axesY")
    axesZColor = _string_property("axesZ")
    boundsColor = _string_property("bounds")
    trailColor = _string_property("trail")
    highlightColor = _string_property("highlight")
    transitionColor = _string_property("transition")
    wcsOriginColor = _string_property("wcsOrigin")

    backgroundChanged = Signal()
    projectionChanged = Signal()
    interactionChanged = Signal()

    @Property(bool, notify=visibilityChanged)
    def wcsOriginsVisible(self):
        return self._wcs_origins_visible

    @wcsOriginsVisible.setter
    def wcsOriginsVisible(self, value):
        value = bool(value)
        if value != self._wcs_origins_visible:
            self._wcs_origins_visible = value
            self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def trailVisible(self):
        return self._trail_visible

    @trailVisible.setter
    def trailVisible(self, value):
        value = bool(value)
        if value != self._trail_visible:
            self._trail_visible = value
            self.visibilityChanged.emit()

    @Property(int, notify=qualityChanged)
    def antialiasing(self):
        """0 is off, then 2, 4 and 8 samples per pixel."""
        return self._antialiasing

    @antialiasing.setter
    def antialiasing(self, level):
        level = int(level)
        if level != self._antialiasing:
            self._antialiasing = level
            self.qualityChanged.emit()

    @Property(bool, notify=qualityChanged)
    def contactShading(self):
        return self._contact_shading

    @contactShading.setter
    def contactShading(self, value):
        value = bool(value)
        if value != self._contact_shading:
            self._contact_shading = value
            self.qualityChanged.emit()

    @Property(int, notify=endOnAxisChanged)
    def endOnAxis(self):
        """The machine axis (0 to 2) the view looks straight along, or -1."""
        return self._end_on_axis

    @endOnAxis.setter
    def endOnAxis(self, axis):
        if axis != self._end_on_axis:
            self._end_on_axis = axis
            self.endOnAxisChanged.emit()

    @Property(int, notify=cameraChanged)
    def cameraRevision(self):
        return self._camera_revision

    def touch_camera(self):
        """Notify QML overlays that the camera/viewport mapping changed."""
        self._camera_revision += 1
        self.cameraChanged.emit()

    @Property(str, notify=backgroundChanged)
    def backgroundColor(self):
        return self._background

    @backgroundColor.setter
    def backgroundColor(self, value):
        value = str(value)
        if value != self._background:
            self._background = value
            self.backgroundChanged.emit()

    @Property(str, notify=backgroundChanged)
    def backgroundColor2(self):
        return self._background2

    @backgroundColor2.setter
    def backgroundColor2(self, value):
        value = str(value)
        if value != self._background2:
            self._background2 = value
            self.backgroundChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def gridVisible(self):
        return self._grid_visible

    @gridVisible.setter
    def gridVisible(self, value):
        self._grid_visible = bool(value)
        self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def machineTicksVisible(self):
        return self._machine_ticks_visible

    @machineTicksVisible.setter
    def machineTicksVisible(self, value):
        value = bool(value)
        if value != self._machine_ticks_visible:
            self._machine_ticks_visible = value
            self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def machineLabelsVisible(self):
        return self._machine_labels_visible

    @machineLabelsVisible.setter
    def machineLabelsVisible(self, value):
        value = bool(value)
        if value != self._machine_labels_visible:
            self._machine_labels_visible = value
            self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def programTicksVisible(self):
        return self._program_ticks_visible

    @programTicksVisible.setter
    def programTicksVisible(self, value):
        value = bool(value)
        if value != self._program_ticks_visible:
            self._program_ticks_visible = value
            self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def programLabelsVisible(self):
        return self._program_labels_visible

    @programLabelsVisible.setter
    def programLabelsVisible(self, value):
        value = bool(value)
        if value != self._program_labels_visible:
            self._program_labels_visible = value
            self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def machineBoundsVisible(self):
        return self._machine_bounds_visible

    @machineBoundsVisible.setter
    def machineBoundsVisible(self, value):
        self._machine_bounds_visible = bool(value)
        self.visibilityChanged.emit()

    @Property(bool, notify=visibilityChanged)
    def programBoundsVisible(self):
        return self._program_bounds_visible

    @programBoundsVisible.setter
    def programBoundsVisible(self, value):
        self._program_bounds_visible = bool(value)
        self.visibilityChanged.emit()

    @Property(bool, notify=projectionChanged)
    def perspective(self):
        return self._perspective

    @perspective.setter
    def perspective(self, value):
        self._perspective = bool(value)
        self.projectionChanged.emit()

    @Property(QVector3D, notify=cameraChanged)
    def highlightOffset(self):
        return self._highlight_offset

    @Property(QVector3D, notify=cameraChanged)
    def highlightRight(self):
        return self._highlight_right

    @Property(QVector3D, notify=cameraChanged)
    def highlightUp(self):
        return self._highlight_up

    def set_highlight_offsets(self, toward, right, up):
        """Place the highlight copies; ``touch_camera`` announces the change.

        *toward* lifts them off the path line, *right* and *up* are one screen
        pixel each.
        """
        self._highlight_offset = toward
        self._highlight_right = right
        self._highlight_up = up

    @Property(bool, notify=interactionChanged)
    def panning(self):
        return self._panning

    @panning.setter
    def panning(self, value):
        self._panning = bool(value)
        self.interactionChanged.emit()

    @Property(float, notify=projectionChanged)
    def orthoMagnification(self):
        return self._ortho_magnification

    @orthoMagnification.setter
    def orthoMagnification(self, value):
        self._ortho_magnification = max(float(value), 1e-6)
        self.projectionChanged.emit()

    # -- active tool body -------------------------------------------------

    @Property(str, notify=toolChanged)
    def toolKind(self):
        return self._tool_kind

    @toolKind.setter
    def toolKind(self, value):
        value = str(value)
        if value != self._tool_kind:
            self._tool_kind = value
            self.toolChanged.emit()

    @Property(bool, notify=toolChanged)
    def toolVisible(self):
        return self._tool_visible

    @toolVisible.setter
    def toolVisible(self, value):
        value = bool(value)
        if value != self._tool_visible:
            self._tool_visible = value
            self.toolChanged.emit()

    @Property(str, notify=toolChanged)
    def toolColor(self):
        return self._tool_color

    @toolColor.setter
    def toolColor(self, value):
        value = str(value)
        if value != self._tool_color:
            self._tool_color = value
            self.toolChanged.emit()

    @Property(QVector3D, notify=toolMoved)
    def toolPosition(self):
        return self._tool_position

    @toolPosition.setter
    def toolPosition(self, value):
        self._tool_position = QVector3D(value.x(), value.y(), value.z())
        self.toolMoved.emit()

    @Property(QVector3D, notify=toolChanged)
    def toolScale(self):
        return self._tool_scale

    @toolScale.setter
    def toolScale(self, value):
        self._tool_scale = QVector3D(value.x(), value.y(), value.z())
        self.toolChanged.emit()

    @Property(QObject, notify=toolChanged)
    def toolMesh(self):
        """Custom mesh for the active cutter (lathe insert or per-tool STL)."""
        return self._tool_mesh

    @toolMesh.setter
    def toolMesh(self, value):
        if value is self._tool_mesh:
            return
        previous = self._tool_mesh
        if value is not None and isinstance(value, QObject):
            value.setParent(self)
        self._tool_mesh = value
        if previous is not None and previous is not value:
            # Replacing a tool mesh must not leak one geometry per tool change.
            previous.deleteLater()
        self.toolChanged.emit()

    # -- touch / camera-orientation gizmo ---------------------------------

    @Property(bool, notify=touchChanged)
    def touchEnabled(self):
        return self._touch_enabled

    @touchEnabled.setter
    def touchEnabled(self, value):
        value = bool(value)
        if value != self._touch_enabled:
            self._touch_enabled = value
            self.touchChanged.emit()

    @Property("QVariantList", notify=navHelperChanged)
    def navHelperAxes(self):
        return self._nav_axes

    @Property("QVariantMap", notify=navHelperChanged)
    def navHelperConfig(self):
        return self._nav_config

    @Property(int, notify=navHelperChanged)
    def navHelperRevision(self):
        return self._nav_revision

    def set_nav_helper(self, axes, config):
        """Update the 2D camera-orientation gizmo."""
        self._nav_axes = list(axes)
        self._nav_config = dict(config)
        self._nav_revision += 1
        self.navHelperChanged.emit()
