# coding=utf-8
"""LatheToolModel/LatheToolTable -- lathe flavor of the unified tool table
editor (see tool_table_editor.ToolTableEditorModel/ToolTableEditor for the
mechanism this configures).

Pairs with the ``lathe`` extras flavor ``qtpyvcp.plugins.db_tool_table``
already ships (``EXTRAS_TABLES['lathe'] -> ToolLathe``, the DB schema's
own first-class lathe columns) -- this is that schema's reference UI
presentation: labels, which columns are strict enums vs. open-vocabulary
vs. free text, and sensible default visibility, plus the insert-shape/
holder-style option lookups an open-vocabulary combo editor needs (see
ToolTableEditorModel.openVocabOptionsFor).

These are ratified defaults (built to cover real gaps the stock LinuxCNC
tool table has no data for -- insert geometry, holder identification,
threading parameters -- not arbitrary choices), not a hardcoded ceiling: a
VCP can hide any of these via the header's column-visibility menu, or add
its own columns entirely via the DB backend's custom-field support. Treat
this as a working starting point most lathe VCPs will want, override by
subclassing where it doesn't fit.

Core columns are the same letter-keyed data (T P X Z D I J Q R ...) served
by ``qtpyvcp.plugins.db_tool_table.DBToolTable``; extras are ``tool_lathe``
attribute names; custom fields are keyed ``custom:<name>``. All three groups
are staged in one in-memory dict per tool and committed together by
:meth:`saveToolTable` -- one widget, one Save action, single-store rule.
Every column (core, extras, custom) locks while a program is running -- not
just the ones LinuxCNC itself reads live: a custom/extras value could still
be referenced by a subroutine or some other mid-program logic, so editing
any of it while the machine is running is unsafe practice regardless of
whether LinuxCNC's own interpreter happens to consume that particular
column.
"""

from .tool_table_editor import ToolTableEditorModel, ToolTableEditor

# tool_lathe columns, in display order -- labels for the header and the
# column-visibility menu.
EXTRAS_LABELS = {
    'type': 'Type',
    'insert_shape': 'Insert Shape',
    'insert_size_mode': 'Size Mode',
    'insert_size': 'Insert Size',
    'insert_thickness': 'Insert Thk',
    'holder_style': 'Holder',
    'holder_hand': 'Hand',
    'holder_shank_width': 'Shank W',
    'holder_cut_width': 'Cut W',
    'holder_head_length': 'Head Length',
    'holder_oal': 'Holder OAL',
    'groove_width': 'Groove W',
    'max_depth_of_cut': 'Max DOC',
    'drill_point_angle': 'Point Angle',
    'flute_length': 'Flute Len',
    'length_below_holder': 'Len Below Holder',
    'overall_length': 'Overall Len',
    'shaft_diameter': 'Shaft Dia',
    'chamfer_threads': 'Chamfer Thds',
    'thread_pitch': 'Thread Pitch',
    'thread_pitch_min': 'Min Pitch',
    'thread_pitch_max': 'Max Pitch',
    'thread_angle': 'Thread Angle',
    'thread_tip_type': 'Tip Type',
    'spindle_direction': 'Spindle Dir',
    'surface_speed': 'Surface Speed',
    'feed_per_rev': 'Feed/Rev',
    'depth_of_cut': 'DOC',
    'notes': 'Notes',
}
EXTRAS_ORDER = list(EXTRAS_LABELS)  # dict preserves insertion order (py3.7+)

TEXT_EXTRAS = {'type', 'insert_shape', 'insert_size_mode', 'holder_style',
              'holder_hand', 'thread_tip_type', 'spindle_direction', 'notes'}

# Extras columns that feed real machine-facing behavior somewhere -- the
# VTK insert display and/or conversational-style turning operations (core
# columns cover LinuxCNC itself and are always default-visible) -- are all
# shown by default: a user setting up a tool should see every parameter
# something actually consumes without having to know to unhide it first.
# The others excluded here are reference-only (nothing reads them back --
# same-named values elsewhere are per-operation user inputs, not tool-table
# reads).
#
# holder_oal is reference-only: it is the holder's full physical length,
# most of which is clamped in the tool block. Reach and slenderness are
# calculated from Head Length instead, so OAL feeds nothing and showing it
# by default invited it being read as the stickout -- which is exactly the
# mistake it caused before.
#
# overall_length is the same trap one field along. It is the drill or tap's
# full length, and nothing calculates from it: reach for a round tool comes
# from Len Below Holder. Its only reader draws the tool body in the
# simulation, where a missing value falls back to a default. Shown beside
# Len Below Holder and Flute Len it reads like a third reach figure, so it
# is off by default and available for anyone who wants the drawn tool to
# match their real one.
# holder_hand is NOT reference-only: which way a tool is ground decides
# which way the work has to turn for it to cut, so it is load-bearing
# rather than a note about the tool.
# chamfer_threads is NOT reference-only either: a tap is drawn from it (the
# crest ramps to full height over that many threads), in the 3D display and
# in the lathe conversational's simulation, which requires it on a tap.
REFERENCE_ONLY_EXTRAS = ('surface_speed', 'feed_per_rev', 'depth_of_cut',
                         'notes', 'holder_oal', 'overall_length', 'groove_width')

# thread_tip_type is NOT reference-only: it decides whether the crest is a
# point, a flat or an arc, and D is read differently for each. Hidden by
# default it was unreachable for the one tool type that needs it.

DEFAULT_VISIBLE_EXTRAS = [c for c in EXTRAS_ORDER
                          if c not in REFERENCE_ONLY_EXTRAS]

# Strict, DB-enforced enums (CHECK constraints in migrations/001_initial.sql)
# -- these become non-editable combo pick-lists; the user literally cannot
# enter a value the database would reject.
TYPE_OPTIONS = ['turning', 'boring', 'grooving', 'parting', 'threading',
               'drill', 'tap', 'custom']
INSERT_SIZE_MODE_OPTIONS = ['IC', 'edge_length']
# N is a real answer, not a missing one: a neutral insert is symmetric and
# cuts either way, so its direction comes from the orientation instead.
HOLDER_HAND_OPTIONS = ['R', 'L', 'N']
# Not DB-enforced, but a documented closed convention:
# "D=0 remains for thread_tip_type='point' inserts and is valid data".
# Fusion's own three, spelled Fusion's way: an import writes 'round', so
# offering only 'radius' meant picking from the drop-down disagreed with every
# imported row. 'radius' stays accepted as a synonym by the geometry builder.
THREAD_TIP_TYPE_OPTIONS = ['point', 'flat', 'round']

# Which way the work turns for this tool to cut. Named the way the operation
# pages name it, so the tool table and the cutting column use one word and the
# check between them compares like with like.
SPINDLE_DIRECTION_OPTIONS = ['FWD', 'REV']

STRICT_ENUM_OPTIONS = {
    'type': TYPE_OPTIONS,
    'insert_size_mode': INSERT_SIZE_MODE_OPTIONS,
    'holder_hand': HOLDER_HAND_OPTIONS,
    'thread_tip_type': THREAD_TIP_TYPE_OPTIONS,
    'spindle_direction': SPINDLE_DIRECTION_OPTIONS,
}

# insert_shape and holder_style are open vocabularies in practice -- real
# data mixes plain ISO letters (turning: C/D/V/W) with descriptive codes for
# other tool families (grooving: "GROOVE SQUARE"; threading: "THREAD ISO
# TRIPLE"; holder_style: "GROOVE EXTERNAL", full ISO holder codes like
# "SCLCR", ...). These get an *editable* combo -- not a strict pick-list --
# but which choices are actually offered is discriminated by the row's own
# `type` (and, for holder_style, by the row's already-chosen `insert_shape`)
# rather than dumping every value ever used for any tool into one list --
# see LatheToolModel.insertShapeOptionsForType/holderStyleOptionsForRow.
OPEN_VOCAB_SEED_OPTIONS = {'insert_shape', 'holder_style'}

NO_INSERT_TYPES = {'drill', 'tap'}
GROOVING_TYPES = {'grooving', 'parting'}
THREADING_TYPES = {'threading'}

# turning/boring/custom insert shapes share one ISO-letter vocabulary.
GENERAL_INSERT_SHAPES = ['C', 'D', 'V', 'W', 'T', 'S', 'R']
GROOVING_INSERT_SHAPES = ['GROOVE SQUARE', 'GROOVE ROUND']
THREADING_INSERT_SHAPES = ['THREAD ISO TRIPLE', 'THREAD ISO DOUBLE']

# A tap has no insert, so its Insert Shape cell names the shape of its cutting
# end -- its style -- and picking one fills in Chamfer Thds: the middle of that
# style's range in Machinery's Handbook 28th ed., Table 18 (ASME B94.9-1999),
# in pitches. Only the drawn tap reads the number, and it stays editable for a
# tap whose exact count is known -- see LatheToolModel.setData.
TAP_STYLE_CHAMFER_THREADS = {
    'TAP BOTTOMING': 1.5,        # 1 - 2 pitches
    'TAP SEMI-BOTTOMING': 2.5,   # 2 - 3
    'TAP PLUG': 4.0,             # 3 - 5
    'TAP TAPER': 8.5,            # 7 - 10
    'TAP PIPE': 2.75,            # 2 - 3 1/2, taper and straight pipe taps
}
TAP_INSERT_SHAPES = list(TAP_STYLE_CHAMFER_THREADS)

# ISO shapes whose catalogue size is the cutting EDGE rather than the
# inscribed circle. A parallelogram has no single inscribed circle to quote,
# and a THREAD ISO DOUBLE is a bar quoted by its long edge. Everything else
# -- round, square, triangle, trigon, the diamonds, the regular polygons --
# is quoted by its inscribed circle.
EDGE_LENGTH_INSERT_SHAPES = frozenset(
    ['A', 'B', 'K', 'N', 'X', 'THREAD ISO DOUBLE'])


def size_mode_for_insert_shape(insert_shape):
    """'IC' or 'edge_length' for an insert shape. See EDGE_LENGTH_INSERT_SHAPES."""
    shape = str(insert_shape or '').strip().upper()
    return 'edge_length' if shape in EDGE_LENGTH_INSERT_SHAPES else 'IC'


GROOVING_HOLDER_STYLES = ['GROOVE EXTERNAL', 'GROOVE INTERNAL', 'GROOVE FACE']
THREADING_HOLDER_STYLES = ['THREAD EXTERNAL', 'THREAD INTERNAL', 'THREAD FACE']


class LatheToolModel(ToolTableEditorModel):

    EXTRAS_LABELS = EXTRAS_LABELS            # column key -> header label, in display order
    TEXT_EXTRAS = TEXT_EXTRAS                # extras rendered/edited as free text
    BOOL_EXTRAS = frozenset()                # extras rendered/edited as True/False
    EXTRAS_DEFAULTS = {}                     # value shown when a tool has no extras row
    DEFAULT_VISIBLE_EXTRAS = DEFAULT_VISIBLE_EXTRAS
    STRICT_ENUM_OPTIONS = STRICT_ENUM_OPTIONS
    OPEN_VOCAB_SEED_OPTIONS = OPEN_VOCAB_SEED_OPTIONS
    EXTRAS_GROUP_LABEL = 'Lathe Extras'      # header-menu section title
    # Core columns forced to render AFTER extras/custom instead of in their
    # normal core position -- empty by default (the lathe keeps Remark in
    # its ratified core position); the mill sets ('R',) so ATC lands just
    # before Remark. Membership only -- these stay 'core' for grouping;
    # only their column position moves.
    TRAILING_CORE_COLUMNS = ()
    DESIGNER_STUB_COLUMNS = ['T', 'P', 'X', 'Z', 'D', 'I', 'J', 'Q', 'R']
    # The number extras that take a unit (ToolTableEditorModel.UNIT_SCALES):
    # every length -- insert, holder and drill sizes, thread pitches, cuts,
    # the feed per rev -- and the surface speed. The angles (point, thread)
    # and the chamfer thread count take plain numbers.
    UNIT_SCALES = dict(ToolTableEditorModel.UNIT_SCALES, **{
        key: 'in_mm' for key in (
            'insert_size', 'insert_thickness', 'holder_shank_width', 'holder_cut_width',
            'holder_head_length', 'holder_oal', 'groove_width', 'max_depth_of_cut', 'flute_length',
            'length_below_holder', 'overall_length', 'shaft_diameter', 'thread_pitch',
            'thread_pitch_min', 'thread_pitch_max', 'feed_per_rev', 'depth_of_cut')},
        surface_speed='ft_m')

    # Shading rules -- REQUIRED_BY_TYPE / USED_BY_TYPE / REQUIRED_ALWAYS
    # and the internal-vs-external rule-key split -- are deliberately NOT
    # defined here. They encode which fields a *consumer* of the tool data
    # reads: a conversational addon's G-code builders and its collision
    # checks. This module cannot verify any of that, and a second copy of
    # rules that live somewhere else is a copy that drifts -- it did, twice,
    # in a single afternoon.
    #
    # The owner registers them instead:
    #
    #     LatheToolModel.registerRules(required_by_type=..., used_by_type=...,
    #                                  required_always=..., rule_key=...)
    #
    # Nothing registered means no shading, which is the correct behaviour for
    # a VCP with no such consumer -- see ToolTableEditorModel.registerRules().
    #
    # REQUIREMENT_KEY stays here: which column selects a rule set is a fact
    # about this schema, not about any consumer of it.
    REQUIREMENT_KEY = 'type'

    def storageKeyFor(self, row_data, key):
        """Insert Size shows the groove width on a blade.

        A grooving or parting blade has no inscribed circle and no edge length
        to quote -- the one size that describes it is the width it cuts. Rather
        than carry a second size column that is blank on every other tool type,
        the Insert Size cell reads and writes `groove_width` for those rows.

        Storage does not move: `groove_width` remains the single home for the
        value, so everything that already reads it -- the G-code builders, the
        simulation, the Fusion import -- is untouched.
        """
        if key == 'insert_size':
            tool_type = str(row_data.get('type') or '').strip().lower()
            if tool_type in GROOVING_TYPES:
                return 'groove_width'
        return key

    def isDerivedCell(self, row_data, key):
        """Size Mode is worked out from Type and Insert Shape, never typed.

        It was editable when it was a question. It is not one any more: the
        shape decides which measurement the size is, so a pick-list here would
        offer choices that the next Insert Shape edit overwrites -- and on a
        blade, one the schema cannot store at all.
        """
        if key != 'insert_size_mode':
            return False
        tool_type = str(row_data.get('type') or '').strip().lower()
        if tool_type in NO_INSERT_TYPES:
            return False              # blank and inert -- leave it alone
        if tool_type in GROOVING_TYPES:
            return True               # shows "Groove Width", nothing to pick
        return bool(str(row_data.get('insert_shape') or '').strip())

    def displayValueFor(self, row_data, key, value):
        """Size Mode reads "Groove Width" on a blade.

        Not stored: the schema's CHECK allows only IC and edge_length, and a
        blade needs neither -- nothing reads Size Mode for one. Rebuilding the
        table to store a value nothing consumes would be a migration in service
        of a label. So the label is all this is.
        """
        if key == 'insert_size_mode':
            tool_type = str(row_data.get('type') or '').strip().lower()
            if tool_type in GROOVING_TYPES:
                return 'Groove Width'
        return value

    def requirementCarriedElsewhere(self, row_data, key):
        """Groove W does not shade on a blade -- Insert Size shows it instead."""
        if key == 'groove_width':
            tool_type = str(row_data.get('type') or '').strip().lower()
            return tool_type in GROOVING_TYPES
        return False

    def deriveValuesForRow(self, row_data):
        """Size Mode, worked out from Type and Insert Shape.

        Insert Size is one number that can mean two different measurements,
        and which one it is has never been the operator's choice -- it is a
        property of the insert they already named. Left to be typed it is a
        blank cell with no clue what to put in it; derived, it reads back as
        an instruction: measure the inscribed circle, or measure the edge.

            parallelogram (A B K N X)  edge length -- a parallelogram has no
                                       single inscribed circle to quote
            THREAD ISO DOUBLE          edge length -- a bar is quoted by its
                                       long edge
            every other insert shape   inscribed circle

        Grooving and parting blades are left alone: nothing reads Size Mode
        for them, so writing one in would be inventing data.
        """
        tool_type = str(row_data.get('type') or '').strip().lower()
        if tool_type in NO_INSERT_TYPES or tool_type in GROOVING_TYPES:
            return {}

        shape = str(row_data.get('insert_shape') or '').strip()
        if not shape:
            return {}          # nothing to derive from yet

        return {'insert_size_mode': size_mode_for_insert_shape(shape)}


    # Dead for every tool type -- the same list the default column layout
    # leaves hidden. Tinted whenever they hold a value. A property of the
    # lathe extras schema rather than of any one consumer, so it keeps its
    # default here; registerRules() can still override it.
    UNUSED_COLUMNS = frozenset(REFERENCE_ONLY_EXTRAS)

    def openVocabOptionsFor(self, key, row_data):
        tool_type = row_data.get('type')
        if key == 'insert_shape':
            return self.insertShapeOptionsForType(tool_type)
        if key == 'holder_style':
            return self.holderStyleOptionsForRow(tool_type, row_data.get('insert_shape'))
        return []

    def insertShapeOptionsForType(self, tool_type):
        """insert_shape choices valid for a given tool `type`."""
        t = (tool_type or '').strip().lower()
        if t == 'tap':
            seed = list(TAP_INSERT_SHAPES)  # its style, which fills its chamfer threads
        elif t in NO_INSERT_TYPES:
            return []  # no insert-shape concept for drills
        elif t in GROOVING_TYPES:
            seed = list(GROOVING_INSERT_SHAPES)
        elif t in THREADING_TYPES:
            seed = list(THREADING_INSERT_SHAPES)
        else:
            return list(GENERAL_INSERT_SHAPES)  # turning/boring/custom

        for value in self.distinctColumnValuesForType('insert_shape', t):
            if value not in seed:
                seed.append(value)
        return seed

    def setData(self, index, value, role):
        """A tap's style, picked in its Insert Shape cell, fills its Chamfer Thds.

        Only when the style itself is the edit: deriveValuesForRow runs after
        every edit in the row, which would put the style's number back over a
        count typed in by hand the next time any other cell of that tap
        changed. Here a hand-typed count stays until the style is picked again.
        """
        done = super().setData(index, value, role)
        key = self._visible_columns[index.column()]
        tnum = self._tool_no_for_row(index.row())
        row_data = self._tool_table[tnum]
        if key == 'insert_shape' and str(row_data.get('type') or '').strip().lower() == 'tap':
            chamfer = TAP_STYLE_CHAMFER_THREADS.get(str(value or '').strip().upper())
            if chamfer is not None and row_data.get('chamfer_threads') != chamfer:
                row_data['chamfer_threads'] = chamfer
                if 'chamfer_threads' in self._visible_columns:
                    cell = self.index(index.row(), self._visible_columns.index('chamfer_threads'))
                    self.dataChanged.emit(cell, cell)
        return done

    def holderStyleOptionsForRow(self, tool_type, insert_shape):
        """holder_style choices valid for a given tool `type`, further
        narrowed by the row's already-chosen `insert_shape` for turning/
        boring/custom tools. Full ISO holder codes (e.g. "SCLCR") encode
        their compatible insert shape as the 2nd character of the code --
        insert_shape 'C' pairs only with holder codes like SCLCR/SCLCL/
        SCMCN, never SDJCR -- so an insert shape discriminates which holder
        codes make physical sense."""
        t = (tool_type or '').strip().lower()
        if t in NO_INSERT_TYPES:
            return []  # no holder concept for drills/taps

        if t in GROOVING_TYPES:
            seed = list(GROOVING_HOLDER_STYLES)
            for value in self.distinctColumnValuesForType('holder_style', t):
                if value not in seed:
                    seed.append(value)
            return seed

        if t in THREADING_TYPES:
            seed = list(THREADING_HOLDER_STYLES)
            for value in self.distinctColumnValuesForType('holder_style', t):
                if value not in seed:
                    seed.append(value)
            return seed

        # turning / boring / custom -- one shared pool of full ISO holder
        # codes; narrow to ones compatible with the chosen insert shape.
        shape = (insert_shape or '').strip().upper()
        all_values = self.distinctColumnValues('holder_style')
        if len(shape) == 1:
            matching = [v for v in all_values if len(v) >= 2 and v[1].upper() == shape]
            if matching:
                return matching
        return all_values


class LatheToolTable(ToolTableEditor):
    """Lathe Tool Table

    The tool table editor, ``ToolTableEditor``, with the lathe columns of the
    tool database: tool type, insert shape and size, holder, hand, threading
    values, spindle direction and more.

    It needs the ``DBToolTable`` plugin serving the lathe columns, which is
    its default. In the VCP's YAML config::

        data_plugins:
          tooltable:
            provider: qtpyvcp.plugins.db_tool_table:DBToolTable
            kwargs:
              extras: lathe

    If the plugin serves another machine's columns instead, the lathe columns
    are hidden and an error is logged. The standard and custom columns still
    work.

    * Type, Hand, Tip Type and Spindle Dir are pick-lists of the values the
      database accepts.
    * Insert Shape and Holder offer the choices that fit the tool's type, and
      accept other values too.
    * Size Mode is filled in from Type and Insert Shape.
    * On a tap, Insert Shape offers the tap's style (bottoming,
      semi-bottoming, plug, taper, pipe); picking one fills in Chamfer Thds,
      which stays editable.
    * On grooving and parting tools, Insert Size shows the groove width.
    * Columns nothing reads back, such as Notes and Holder OAL, are hidden by
      default. Show them from the column header menu.
    * Every length -- insert, holder and drill sizes, thread pitches, cuts,
      Feed/Rev -- and Surface Speed take a number with a unit, like X, Z and
      D: ``6.35mm`` or ``200m`` in an inch table. The angles and Chamfer Thds
      take plain numbers.
    """

    # Machine variants subclass and point this at their model (see
    # mill_tool_table.MillToolTable).
    MODEL_CLASS = LatheToolModel
