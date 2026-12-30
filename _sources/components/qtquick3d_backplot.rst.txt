====================
Qt Quick 3D Backplot
====================

Qt Quick 3D is the Qt-based backplot renderer. It is hosted in the existing
QWidget panels through ``QQuickWidget`` and uses a QML ``View3D`` for the
camera, scene, and materials. The widget is named ``Qt3D0`` in Python, Qt
Designer, and ``.ui`` files. The earlier Qt 3D entity/buffer implementation has
been removed; ``Qt3D0`` now always means the Qt Quick 3D renderer.

Architecture
------------

The G-code parser and CNC coordinate calculations are renderer-independent in
``display_widgets/backplot_common``. Programs are parsed by the native C++
canon (``native/backplot_cpp``) when available, with the Python canon as a
fallback for table-rotary machines, foam/jet machines, or a missing build.

The shared layer produces geometry in **WCS-local machine coordinates**. The
renderer keeps it that way:

* ``qtquick3d_backplot/paths.py`` builds one ``Model`` per
  (work-offset, motion-role) pair. The row holds a ``QQuick3DGeometry`` in the
  local frame plus a scene transform. Editing a G54..G59 offset, changing the
  active WCS, or editing the offset table only emits ``dataChanged`` for the
  transform roles. The program is read again half a second later, or when the
  machine stands still, because moves to a machine position (G53, G28, G30, a
  tool change) do not move with the work offset.
* Motion-role colours are material properties of those rows, so changing a
  path colour is also a material update rather than a reload.
* Incremental-only programs (G91 with no absolute move) are *floating*: the
  shared layer reports the affected WCS indices and the widget anchors them to
  the live machine position (latched while a program is running), matching the
  historical renderer instead of drawing them at WCS zero.

The CNC's Z-up points are converted to Qt Quick 3D's Y-up scene coordinates at
the renderer boundary. A work-offset rotation is mapped to a rotation about the
scene's +Y axis.

Picking
-------

A left click is unprojected by ``View3D.mapTo3DScene`` into a scene-space ray
and handed to Python. The ray is transformed into each row's local frame and
tested against the segment endpoints; the nearest segment within a small
world-space tolerance wins, and ties are resolved by distance along the ray.
This is independent of Qt Quick 3D's mesh picking support for line primitives.
``programLineSelected`` / ``programLinesSelected`` are emitted with the G-code
line, and the status channels ``selected_program_line`` /
``selected_program_lines`` are set so the G-code editor moves to it. Shift or
Ctrl adds the line to the selection. The editor's selected line(s) are
highlighted in the plot. Releasing the mouse after turning or panning the view
does not select a line, and nothing is selected in pan mode.

Features
--------

* Coloured rapid/feed/arc/dwell/user paths, per-WCS placement, offset
  transitions between WCS paths.
* Program and machine bounds, gridlines on the sides of the machine box behind
  the work, axis indicators, and the live cutter-tip trail. The trail is
  snapped to the active G-code segment and is sampled at 60 Hz independently
  of the status plugin.
* The path, the tool and the trail are drawn at the tip of the tool in the
  spindle. A move in machine coordinates (G53) ends one tool length below the
  commanded position. After a tool change the path goes on from the tip of the
  new tool; without a G43 for that tool, its length comes from the tool table.
  G49 does not shorten the tool. A G43 with another tool's H number is drawn
  with that number's length.
* Rapids are drawn from the first position the program states. The first move
  of a program starts wherever the machine is, so it is not drawn. The same
  holds for the first moves after a tool change done by an M6 macro or at a
  ``TOOL_CHANGE_POSITION``, which the preview does not see.
* The program is read again when a work offset, G92, G28, G30 or the tool table
  has changed.
* The path is drawn where the program will run with the G92 offset in effect.
  Changing G92 moves the drawing; it stays put while a program is running.
* The program is drawn again whenever LinuxCNC loads a file, also when the name
  has not changed, for example after saving it in the G-code editor. The drawing
  is cleared when a file cannot be parsed.
* View presets, orthographic/perspective projection, zoom/orbit/pan with the
  classic mouse model (left orbit, middle pan, right dolly, wheel zoom,
  pan-mode swap).
* The view turns about the point under the mouse pointer, which stays there
  while dragging. The nearest cutting move or the tool gives its distance; a
  rapid does so only without a cutting move nearby. A two-finger twist turns
  about the point between the fingers.
* Two-colour background (``backgroundColor`` at the bottom,
  ``backgroundColor2`` at the top; the background is solid until
  ``backgroundColor2`` is set),
  MSAA, optional screen-space ambient occlusion, and a low-intensity camera-follow fill
  light so front-facing model surfaces are not left unlit.
* Active tool bit sized from the QtPyVCP tool table, following the live
  position with the runtime tool-length offset applied. Lathes draw the DB
  insert silhouette (``insert_profile.compute_insert_profile()``), or a plain
  outline from the tool-table orientation and angles for a tool without insert
  data; plasma, laser and waterjet machines draw no tool; mills draw
  a diameter/Z-offset cylinder, or a cone marker when no tool is loaded. A
  tool-table row (or its DB extras) may also set ``model``/``stl``/``mesh`` to
  an STL/glTF file for a per-tool model. The bit is drawn independently of the
  spindle: ``backplot.show-spindle`` only controls the ``[VTK] SPINDLE``
  machine model, which follows the live machine position so the bit protrudes
  below it.
* ``[VTK] TABLE`` and ``[VTK] SPINDLE`` models, with or without a
  ``MACHINE_PARTS`` file, and the isometric view direction from ``[VTK]``
  ``VIEW_X``, ``VIEW_Y`` and ``VIEW_Z``. See :doc:`/configuration/ini_options`.
* STL models are drawn Z up, like the machine. glTF models are Y up in the file
  and are turned upright.
* ``MACHINE_PARTS`` YAML: STL and glTF/GLB parts are parsed in Python and loaded
  as custom ``QQuick3DGeometry`` (Qt Quick 3D resolves ``Model.source`` only to
  ``.mesh`` at runtime), with node world transforms baked in for glTF. Each part
  is a ``Model`` fed by a list model, with the nested hierarchy composed into a
  world transform in Python; ``showMachine`` toggles the whole assembly.
* A ``linear`` or ``angular`` part follows the axis named by its ``axis`` entry
  (``x``, ``-x``, ``a``, ``-a``) and carries the parts nested in it. An angular
  part turns about its ``origin``, or about its ``position`` when it has no
  ``origin``.
* ``[VTK]`` ``X`` to ``C`` set to ``head`` or ``table`` say which side of the
  machine an axis moves. A table axis moves its parts the opposite way and takes
  the toolpath, the trail and the work offset origins along, turned about the
  part of that axis. A head axis moves the tool. The machine box and the grid
  shift with a sliding table and do not turn. When X, Y or Z is on the table,
  the three are drawn from the joint positions, so the table is also right with
  kinematics that hold the tool point.
* Robot-arm ``MACHINE_PARTS`` (parts with ``mount`` DH fields) are animated with
  modified-DH forward kinematics, driven by live joint feedback, so the arm
  follows the tool path.
* ``[VTK] SPINDLE`` replaces any ``spindle``-named machine-parts entry and is
  attached to the deepest joint's DH frame.
* Solid meshes are lit by a key and fill ``DirectionalLight`` (flat normals for
  STL, vertex-averaged for glTF). Path lines stay unlit so colours remain exact.
* Settings: grid, program/machine bounds, program/machine ticks and labels, WCS
  origins, rapids, G53 moves, machine, spindle, multi-colour path, points surface, FPS, view,
  perspective, antialiasing and contact shading.
* Work-offset origins: a small amber square (aligned with the WCS rotation) and
  a ``G54`` .. ``G59.3`` label at every work offset the loaded program actually
  uses. An empty (or unloaded) program draws no part origins, and configured
  offsets that the program does not use are ignored. Labels are 2D overlays
  projected from the 3D scene, so they stay readable at any zoom. Toggle with
  the ``backplot.show-wcs-origins`` setting.
* ``backplot.show-g53-moves`` turned off hides the rapids to a position in
  machine coordinates (G53, G28, G30 and LinuxCNC's own move to the tool change
  height) and the rapids that lead from there back to the work.
  ``backplot.show-rapids`` turned off hides all rapids. Cutting moves are always
  drawn. The program box and the fitted view use the lines that are shown. The
  live trail is still drawn on hidden moves, and a hidden line selected in the
  G-code editor is still highlighted. Both settings are on again after a
  restart.
* ``backplot.antialiasing`` smooths the edges of lines and models: 0 is off, 1
  is 2 samples per pixel, 2 is 4 (the default) and 3 is 8. A level the graphics
  hardware does not have is drawn with another level it has.
  ``backplot.contact-shading`` turns the ambient occlusion on; it is off by
  default. It darkens the places where solid parts meet, does not change the
  path lines, and can double the time to draw a picture. Both settings are kept
  after a restart.
* Machine and program bounds can show cube-edge tick marks and numeric labels.
  Gridlines, ticks and numbers share the same spacing. A machine whose INI file
  leaves out an axis limit has no machine box, gridlines or machine numbers.
  The numbers on the machine box are machine positions; the numbers on the
  program box are its size, counted from its low corner. The program box shows
  its ticks and numbers with it; ``backplot.show-program-ticks`` and
  ``backplot.show-program-labels`` show them without the box.
  ``backplot.show-machine-ticks`` and ``backplot.show-machine-labels`` apply
  while the machine box is shown. ``enableProgramTicks`` turned off hides the
  program's ticks and numbers altogether. Labels are kept inside the window and pushed
  apart when they collide, and an axis that points straight at the viewer shows
  none.
* Camera navigation includes a 2D orientation gizmo ("nav helper"). Enable it
  with ``navHelperEnabled``; ``navHelperAnchor``, ``navHelperSize``,
  ``navHelperPadding``, ``navHelperLabels``, ``navHelperLabelsVisible``,
  ``navHelperPickable`` and the X/Y/Z colours are honoured. Click an axis to
  snap to that view.
* ``enableMultiTouch`` enables pinch zoom, two-finger pan and two-finger twist
  orbit on touch screens. ``enableBreadcrumbs`` toggles the live trail, and
  ``setProgramViewWhenLoadingProgram(enabled, view)`` chooses whether (and
  which) program view is fitted after a load.

Known limitations
-----------------

* A linear axis on the table (``X = table`` in ``[VTK]``) does not move the
  drawn path or the machine model.
* Qt Quick 3D custom line geometry is always one pixel wide; there is no
  line-width control for it. MSAA keeps it crisp, but a thicker
  path option is still to be designed. This affects paths, grid, axes, bounds,
  ticks, origins, trail and highlight equally.
* ``showSurface`` is retained as a setting/slot for configuration
  compatibility, but the legacy VTK implementation was a hard-coded probe demo
  rather than a data-driven height field, so it is not drawn. Use a
  ``MACHINE_PARTS`` model for a real surface.
* The nav-helper gizmo is a 2D projection: it has no depth handles and cannot
  be dragged/rolled like the VTK manipulator. ``navHelperAnimate``,
  ``navHelperDragable``, ``navHelperHandle*`` and the container/animator knobs
  are accepted but have no visual effect.
* Multi-touch is gestures only (pinch/pan/twist); it does not implement a
  separate touch cursor or long-press menu.

Migrating from VTKBackPlot
--------------------------

The existing ``Qt3D0`` widget can be dropped into a panel exactly like the old
VTK widget. Screens that still name ``VTKBackPlot``, in a ``.ui`` file or in
Python (``qtpyvcp.widgets.display_widgets.vtk_backplot.vtk_backplot``), open
with the same ``Qt3D0`` widget. Under the old name, ``active_wcs_index``,
``program_bounds_actors`` and ``machine_actor`` can still be read, and their
entries answer ``GetBounds()`` and ``GetXAxisVisibility()``. Panel code that
reaches any other VTK object of the old widget (cameras, actors, renderers) must
be changed. Keeping the historical
object name (for example ``vtkbackplot``) is fine and keeps existing signal/slot
wiring working.

Packaging
---------

Qt Quick 3D is provided by the PySide6 Qt Quick 3D modules. Runtime packages
must include ``python3-pyside6.qtquickwidgets``,
``python3-pyside6.qtquick3d`` and the ``qml6-module-qtquick3d`` QML module (see
``debian/control``). The QML scene is installed alongside the Python package.
The Designer custom widget is named ``Qt3D0``; its object name is ``qt3d0``.
