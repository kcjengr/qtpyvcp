#!/usr/bin/env python3

"""Plasma GCode Preprocessor - process gcode files for qtpyvcp plasma_db usage

    Using the 'filter' program model of linuxcnc,
    processes the raw gcode file coming from a sheetcam
    or similar to a gcode file with material and path
    substitutions needed to support plasma_db plugin
    cut/material/process configs.
    The results are printed to standard-out. Other
    special case data (e.g. progress) is sent to
    standard-error

Usage:
  plasma_gcode_preprocessor <gcode-file>
  plasma_gcode_preprocessor -h

"""

import os
import sys
import re
# import math
from math import sqrt, radians, degrees, pi, fabs, cos, sin, atan2
import logging
# import time
from enum import Enum, auto
# from typing import List, Dict, Tuple, Union

try:
    import hal
except ImportError:  # pragma: no cover - allows headless imports/tests
    hal = None
try:
    import linuxcnc
except ImportError:  # pragma: no cover - allows headless imports/tests
    linuxcnc = None
from qtpyvcp.plugins.plasma_processes import PlasmaProcesses
from qtpyvcp.utilities.misc import normalizePath
from qtpyvcp.utilities.config_loader import load_config_files

# import pydevd;pydevd.settrace()

PREPROC_VERSION = '00.34'

# Filled in by configure_units()/configure() at startup. Defaults keep the
# module importable without LinuxCNC, HAL, a DB or environment variables.
INI = None
# Set over arching converstion fact. All thinking and calcs are in mm so need
# convert and arbirary values to bannas when they are in use
UNITS, PRECISION, UNITS_PER_MM = 'mm', 4, 1
# LinuxCNC keeps the work offsets (#5221...) in machine units, but G10 reads its
# numbers in the units that are active when it runs, G20 or G21. That can differ
# from the machine units, before the loaded program as well as after it. This
# G-code expression is the factor from the one to the other.
MACHINE_TO_ACTIVE_UNITS = '[#<_metric> + #<_imperial> / 25.4]'
# The values LinuxCNC accepts for [TRAJ] LINEAR_UNITS that mean inch.
IMPERIAL_LINEAR_UNITS = ('in', 'inch', 'imperial')
PLASMADB = None
DEBUG_COMMENTS = True
LOG = logging.getLogger(__name__)
_UNSET = object()
# Must stay referenced: the HAL component has to outlive init_hal() so the
# python HAL wrapper can read and write pins later.
_hal_component = None


def configure_units(ini):
    """Read units from *ini* and set the unit globals used by the filter."""
    global INI, UNITS, PRECISION, UNITS_PER_MM, MACHINE_TO_ACTIVE_UNITS
    INI = ini
    linear_units = (ini.find('TRAJ', 'LINEAR_UNITS') or '').strip().lower()
    if linear_units in IMPERIAL_LINEAR_UNITS:
        # The process database names the linear system 'inch'.
        UNITS, PRECISION, UNITS_PER_MM = 'inch', 6, 25.4
        MACHINE_TO_ACTIVE_UNITS = '[#<_imperial> + #<_metric> * 25.4]'
    else:
        UNITS, PRECISION, UNITS_PER_MM = 'mm', 4, 1
        MACHINE_TO_ACTIVE_UNITS = '[#<_metric> + #<_imperial> / 25.4]'


def configure(ini=None, db=_UNSET, hal_module=_UNSET):
    """Inject the runtime dependencies (used by main() and the tests)."""
    global PLASMADB, hal
    if ini is not None:
        configure_units(ini)
    if db is not _UNSET:
        PLASMADB = db
    if hal_module is not _UNSET:
        hal = hal_module


# Catch unhandled exceptions
def excepthook(exc_type, exc_msg, exc_tb):
    try:
        LOG.debug(exc_type)
        LOG.debug(exc_msg)
        LOG.debug(exc_tb)
    except Exception as e:
        LOG.info(f"Exception hook: {e}")


def init_logging():
    """Configure the file logger and exception hook for the CLI filter."""
    preprocessor_log_name = normalizePath(
        path='gcode_preprocessor.log', base=os.getenv('CONFIG_DIR', '~/'))
    formatter = "%(asctime)s; %(levelname)s; %(message)s"
    logging.basicConfig(filename=preprocessor_log_name, level=logging.DEBUG,
                        format=formatter)
    LOG.info('---------------------------------------------------')
    LOG.info('------------- Initialising log system -------------')
    LOG.info('---------------------------------------------------')
    sys.excepthook = excepthook
    LOG.info("Initialising ExceptionHook.")


def init_hal():
    """Force the Python HAL library to load; without it setting pins crashes."""
    global hal, _hal_component
    if hal is None:
        try:
            import hal as _hal
            hal = _hal
        except ImportError as e:
            LOG.warning(f'Python HAL is NOT available: {e}')
            return
    try:
        _hal_component = hal.component('dummy')
        LOG.debug('Python HAL is available')
    except Exception as e:
        LOG.warning(f'Python HAL is NOT available: {e}')

# The comments of a line: in parentheses, or from a semicolon to the end.
COMMENTS = re.compile(r"\([^)]*\)?|;.*")
# The codes that can be on a line together with the X and Y of a move
MOVE_CODES = ('G0', 'G1', 'G2', 'G3')
CODES_WITH_MOVE = MOVE_CODES + (
    'G7', 'G8', 'G17', 'G18', 'G19', 'G20', 'G21', 'G40', 'G43', 'G49',
    'G54', 'G55', 'G56', 'G57', 'G58', 'G59', 'G59.1', 'G59.2', 'G59.3',
    'G61', 'G61.1', 'G64', 'G80', 'G90', 'G91', 'G90.1', 'G91.1',
    'G93', 'G94', 'G95', 'G96', 'G97', 'G98', 'G99')
# With these X and Y are in the coordinates of the program too, but the line does
# not end there. With any other code, such as G10 or G53, X and Y are something else.
CODES_WITH_POINT = ('G28', 'G30', 'G52', 'G92')
# What the words of a move are multiplied with
WORD_FACTORS = {
    'X': '#<blk_scale>*#<shape_mirror>',
    'Y': '#<blk_scale>*#<shape_flip>',
    'I': '#<blk_scale>*#<shape_mirror>',
    'J': '#<blk_scale>*#<shape_flip>',
    'R': '#<blk_scale>',
}


def code_only(line):
    """The G-code of a line in upper case, as LinuxCNC reads it: without comments,
    spaces and line number, and with G1 for G01. Names, such as #<_hal[pin]>, stay
    as they are."""
    parts = re.split(r"(<[^>]*>)", re.sub(r"\s", "", COMMENTS.sub("", line)))
    parts[::2] = [re.sub(r"(?<![A-Z])([GM])0+(?=\d)", r"\1", part.upper())
                  for part in parts[::2]]
    return re.sub(r"^N\d+(\.\d+)?", "", "".join(parts))


def without_names(code):
    """The code with #<> for each #<name>, as a name can hold any letters."""
    return re.sub(r"<[^>]*>", "<>", code)


def bracket_end(code, start):
    """Where the [..] that begins at *start* ends. None when there is none."""
    depth = 0
    for i in range(start, len(code)):
        depth += {'[': 1, ']': -1}.get(code[i], 0)
        if depth == 0:
            return i + 1 if i > start else None
    return None


def value_end(code, start):
    """Where the value that begins at *start* ends. None when there is none.

    A value is a number or a formula: [#1+5], #1, #<name>, #[#1+1], -#1, SIN[30]
    or ATAN[1]/[2].
    """
    start = re.compile(r"[-+#]*").match(code, start).end()
    number = re.compile(r"\d+\.?\d*|\.\d+|(?<=#)<[^>]+>").match(code, start)
    if number:
        return number.end()
    function = re.compile(r"[A-Z]*").match(code, start)
    end = bracket_end(code, function.end())
    if end and function.group() == 'ATAN':
        end = bracket_end(code, end + 1) if code[end:end + 1] == '/' else None
    return end


def read_words(code):
    """The words of a line, such as [('G', '1'), ('X', '[#1+5]')].

    None when the line holds anything else, such as #1=5 or an O-word.
    """
    words = []
    start = 0
    while start < len(code):
        end = value_end(code, start + 1) if re.match(r"[A-NP-Z$]", code[start]) else None
        if end is None:
            return None
        words.append((code[start], code[start + 1:end]))
        start = end
    return words


def number_or_formula(text):
    """A number as float. A formula stays the text that it is."""
    return float(text) if re.fullmatch(r"[-+]?(\d+\.?\d*|\.\d+)", text) else text


G_MODAL_GROUPS = {
    1: ('G0','G1','G2','G3','G33','G38.n','G73','G76','G80','G81',\
        'G82','G83','G84','G85','G86','G87','G88','G89'),
    2: ('G17','G18','G19','G17.1','G18.1','G19.1'),
    3: ('G90','G91'),
    4: ('G90.1','G91.1'),
    5: ('G93','G94','G95'),
    6: ('G20','G21'),
    7: ('G40','G41','G42','G41.1','G42.1'),
    8: ('G43','G43.1','G49'),
    10: ('G98','G99'),
    12: ('G54','G55','G56','G57','G58','G59','G59.1','G59.2','G59.3'),
    13: ('G61','G61.1','G64'),
    14: ('G96','G97'),
    15: ('G7','G8')}

M_MODAL_GROUPS = {
    4: ('M0','M1','M2','M30','M60'),
    7: ('M3','M4','M5'),
    9: ('M48','M49')}


# Enum for line type
class Commands(Enum):
    COMMENT                     = auto()
    CONTAINS_COMMENT            = auto()
    ABSOLUTE                    = auto()
    RELATIVE                    = auto()
    MOVE_LINEAR                 = auto()
    MOVE_ARC                    = auto()
    ARC_RELATIVE                = auto()
    ARC_ABSOLUTE                = auto()
    TOOLCHANGE                  = auto()
    PASSTHROUGH                 = auto()
    OTHER                       = auto()
    XY                          = auto()
    MAGIC_MATERIAL              = auto()
    MATERIAL_CHANGE             = auto()
    BEGIN_CUT                   = auto()
    END_CUT                     = auto()
    BEGIN_SCRIBE                = auto()
    END_SCRIBE                  = auto()
    BEGIN_SPOT                  = auto()
    END_SPOT                    = auto()
    BEGIN_MARK                  = auto()
    END_MARK                    = auto()
    END_ALL                     = auto()
    SELECT_PROCESS              = auto()
    WAIT_PROCESS                = auto()
    FEEDRATE_MATERIAL           = auto()
    FEEDRATE_LINE               = auto()
    ENABLE_IGNORE_ARC_OK_SYNCH  = auto()
    ENABLE_IGNORE_ARC_OK_IMMED  = auto()
    DISABLE_IGNORE_ARC_OK_SYNCH = auto()
    DISABLE_IGNORE_ARC_OK_IMMED = auto()
    DISABLE_THC_SYNCH           = auto()
    DISABLE_THC_IMMED           = auto()
    ENABLE_THC_SYNCH            = auto()
    ENABLE_THC_IMMED            = auto()
    DISABLE_TORCH_SYNCH         = auto()
    DISABLE_TORCH_IMMED         = auto()
    ENABLE_TORCH_SYNCH          = auto()
    ENABLE_TORCH_IMMED          = auto()
    FEED_VEL_PERCENT_SYNCH      = auto()
    FEED_VEL_PERCENT_IMMED      = auto()
    CUTTER_COMP_LEFT            = auto()
    CUTTER_COMP_RIGHT           = auto()
    CUTTER_COMP_OFF             = auto()
    HOLE_MODE                   = auto()
    HOLE_DIAM                   = auto()
    HOLE_VEL                    = auto()
    HOLE_OVERCUT                = auto()
    PIERCE_MODE                 = auto()
    KEEP_Z                      = auto()
    UNITS                       = auto()
    PATH_BLENDING               = auto()
    ADAPTIVE_FEED               = auto()
    SPINDLE_ON                  = auto()
    SPINDLE_OFF                 = auto()
    PROGRAM_END                 = auto()
    DIGITAL_IN                  = auto()
    DIGITAL_OUT                 = auto()
    ANALOG_IN                   = auto()
    ANALOG_OUT                  = auto()
    OWORD                       = auto()
    VARIABLE                    = auto()
    REMOVE                      = auto()
    RAW                         = auto()



class CodeLine:
# Class to represent a single line of gcode

    def __init__(self, line, parent = None, g2g3flip = False):
        """args:
        line:  the gcode line to be parsed
        mode: the model state. i.e. what G state has been set
        """
        self._parent = parent
        self.arc_flip = g2g3flip
        self.command = ()
        self.params = {}
        self.comment = ''
        # The line number has no use after this. In front of a code it hides it.
        self.raw = line = re.sub(r"^\s*[Nn]\s*\d+(\.\d+)?\s*", "", line)
        self.code = code_only(line)
        # A line that has the scale, mirror or flip in it already is passed through
        # as it is. With another factor it would be scaled or mirrored twice.
        own_factors = re.search(r"#<(blk_scale|shape_mirror|shape_flip)>", self.code, re.I)
        self.words = None if own_factors else read_words(self.code.lstrip('/'))
        # What is written for a line that is passed through, if that is not the line
        self.output = None
        self.errors = {}
        self.type = None
        self.is_hole = False
        self.is_pierce = False
        self.token = ''
        self.active_g_modal_groups = {}
        self.cutchart_id = None
        self.hole_builder = None
        self.pierce_builder = None
        # where a full circle starts, when it is to be written as two halves
        self.circle_start = None


        # token mapping for line commands. The moves, G0 to G3, are read by parse_move.
        tokens = {
            'G10':(Commands.PASSTHROUGH, self.parse_raw),
            'G20':(Commands.UNITS, self.set_inches),
            'G21':(Commands.UNITS, self.set_mms),
            #'M3$0':Commands.BEGIN_CUT,
            #'M5$0':Commands.END_CUT,
            #'M3$1':Commands.BEGIN_SCRIBE,
            #'M5$1':Commands.END_SCRIBE,
            #'M3$2':Commands.BEGIN_SPOT,
            #'M5$2':Commands.END_SPOT,
            #'M5$-1':Commands.END_ALL,
            #'M190':(Commands.SELECT_PROCESS, self.placeholder),
            #'M66P3L3':(Commands.WAIT_PROCESS, self.placeholder),
            #'F#<_hal[plasmac.cut-feed-rate]>':Commands.FEEDRATE_MATERIAL,
            #'M62P1':Commands.ENABLE_IGNORE_ARC_OK_SYNCH,
            #'M64P1':Commands.ENABLE_IGNORE_ARC_OK_IMMED,
            #'M63P1':Commands.DISABLE_IGNORE_ARC_OK_SYNCH,
            #'M65P1':Commands.DISABLE_IGNORE_ARC_OK_IMMED,
            #'M62P2':Commands.DISABLE_THC_SYNCH,
            #'M64P2':Commands.DISABLE_THC_IMMED,
            #'M63P2':Commands.ENABLE_THC_SYNCH,
            #'M65P2':Commands.ENABLE_THC_IMMED,
            #'M62P3':Commands.DISABLE_TORCH_SYNCH,
            #'M64P3':Commands.DISABLE_TORCH_IMMED,
            #'M63P3':Commands.ENABLE_TORCH_SYNCH,
            #'M65P3':Commands.ENABLE_TORCH_IMMED,
            #'M67E3':Commands.FEED_VEL_PERCENT_SYNCH,
            #'M68E3':Commands.FEED_VEL_PERCENT_IMMED,
            'G41':(Commands.CUTTER_COMP_LEFT, self.cutter_comp_error),
            'G42':(Commands.CUTTER_COMP_RIGHT, self.cutter_comp_error),
            'G41.1':(Commands.CUTTER_COMP_LEFT, self.cutter_comp_error),
            'G42.1':(Commands.CUTTER_COMP_RIGHT, self.cutter_comp_error),
            'G40':(Commands.CUTTER_COMP_OFF, self.parse_passthrough),
            'G64':(Commands.PATH_BLENDING, self.parse_passthrough),
            'M52':(Commands.ADAPTIVE_FEED, self.parse_passthrough),
            'M2':(Commands.PROGRAM_END, self.parse_passthrough),
            'M30':(Commands.PROGRAM_END, self.parse_passthrough),
            'M3':(Commands.SPINDLE_ON, self.parse_spindle_on),
            'M5':(Commands.SPINDLE_OFF, self.parse_spindle_off),
            'M190':(Commands.MATERIAL_CHANGE, self.parse_passthrough),
            'M62':(Commands.DIGITAL_OUT, self.parse_passthrough),
            'M63':(Commands.DIGITAL_OUT, self.parse_passthrough),
            'M64':(Commands.DIGITAL_OUT, self.parse_passthrough),
            'M65':(Commands.DIGITAL_OUT, self.parse_passthrough),
            'M66':(Commands.WAIT_PROCESS, self.parse_passthrough),
            'M67':(Commands.ANALOG_OUT, self.parse_passthrough),
            'M68':(Commands.ANALOG_OUT, self.parse_passthrough),
            'G90':(Commands.ABSOLUTE, self.parse_passthrough),
            'G91':(Commands.RELATIVE, self.parse_passthrough),
            'G91.1':(Commands.ARC_RELATIVE, self.parse_passthrough),
            'G90.1':(Commands.ARC_ABSOLUTE, self.parse_passthrough),
            'F#':(Commands.FEEDRATE_MATERIAL, self.parse_passthrough),
            'F':(Commands.FEEDRATE_LINE, self.parse_feedrate),
            'O':(Commands.OWORD, self.parse_raw),
            '#<holes>':(Commands.HOLE_MODE, self.placeholder),
            '#<h_diameter>':(Commands.HOLE_DIAM, self.placeholder),
            '#<h_velocity>':(Commands.HOLE_VEL, self.placeholder),
            '#<oclength>':(Commands.HOLE_OVERCUT, self.placeholder),
            '#<pierce-only>':(Commands.PIERCE_MODE, self.placeholder),
            #'#<keep-z-motion>':Commands.KEEP_Z,
            '#<':(Commands.VARIABLE, self.parse_raw),
            ';':(Commands.COMMENT, self.parse_comment),
            '(o=':(Commands.MAGIC_MATERIAL, self.parse_material),
            '(':(Commands.COMMENT, self.parse_comment),
            'T':(Commands.TOOLCHANGE, self.parse_toolchange)
            }

        # a line could have multiple Gcodes on it. This is typical of the
        # preamble set by many CAM packages.  The processor should not need
        # to change any of this. It should be 'correct'.  So all we need
        # to do is
        # [1] Recognise it is there
        # [2] Scan for any illegal codes, set any error codes if needed
        # [3] Mark line for pass through
        multi_codes = re.findall(r"G\d+(?:\.\d+)?|T\d+|M\d+", without_names(self.code))
        if self.parse_move():
            # A line with nothing but one move
            LOG.debug(f'Codeline: Move: {line}')
        elif len(multi_codes) > 1 or self.has_coordinates():
            LOG.debug(f'Codeline: Multi codes on line detected: {line}')
            # we have multiple codes on the line
            self.type = Commands.PASSTHROUGH
            # scan for possible 'bad' codes
            for code in multi_codes:
                if code in ('G41','G42','G41.1','G42.1'):
                    # we have an error state
                    self.cutter_comp_error()
                # remember G90, G91, G0, G1 ...
                self._parent.set_active_g_modal(code)
            # look for Tx M6 combo
            if re.fullmatch(r"T\d+M6", self.code):
                # we have a tool change combo. Assume in form Tx M6
                self.parse_toolchange(combo=True)
            self.parse_coordinates()
        else:
            # not a multi code on single line situation so process line
            # to set line type
            LOG.debug(f'Codeline: Non-Multi code: Scan tokens on line. {line}')
            for k in tokens:
                # do regex searches to find exact matches of the token patterns
                # magic = False
                if k == '(':
                    # deal with escaping the '(' which is special char in regex
                    pattern = r"^\({1}"
                    r = re.search(pattern, line.strip()) if not self.code else None
                elif k == '(o=':
                    pattern = r"^\(o={1}"
                    # magic = True
                    r = re.search(pattern, line.lower().strip()) if not self.code else None
                elif k == ';':
                    r = re.search(r"^;", line.strip())
                elif re.match(r"[GM]\d", k):
                    # The whole code: G1 is not G17, and M5 is not M53
                    r = re.search(r"^" + re.escape(k) + r"(?![\d.])", self.code)
                else:
                    pattern = r"^"+k + r"{1}"
                    r = re.search(pattern, self.code)
                
                # we need to do an over ride check for a line that has gcode
                # variables in it.  Other than the moves, these lines need to be
                # passed through with no further processing else the intent of
                # the gcode progam could be ruined.
                override = re.search('#<', self.code)
                if override is not None:
                    # found gcode variables, force r to None
                    r = None
                
                if r is not None:
                    # since r is NOT None we must have found something
                    self.type = tokens[k][0]
                    self.token = k
                    LOG.debug(f'Non-Multi: token type = {self.type} token = {self.token}')
                    # call the parser method bound to this key
                    tokens[k][1]()
                    # check for an inline comment if the entire line is not a comment
                    if self.type not in [Commands.COMMENT, Commands.MAGIC_MATERIAL]:
                        self.parse_inline_comment()
                    # break out of the loop, we found a match
                    break
                else:
                    # nothing of interest just mark the line for pass through processing
                    self.type = Commands.PASSTHROUGH
            if self.type in (Commands.PASSTHROUGH, Commands.RAW):
                self.parse_coordinates()


    def save_g_modal_group(self, grp):
        self.active_g_modal_groups = grp.copy()


    def parse_comment(self):
        self.comment = self.raw
        self.command = (';', None)
        self.params = {}


    def parse_inline_comment(self):
        # all comments of the line, also those between the words
        self.comment = ' '.join(COMMENTS.findall(self.raw))


    def parse_other(self):
        LOG.debug(f'Type OTHER -- {self.token} -- found - this code is not handled or considered')
        self.type = Commands.OTHER

    def parse_raw(self):
        self.type = Commands.RAW

    def parse_passthrough(self):
        self.type = Commands.PASSTHROUGH

    def parse_remove(self):
        self.type = Commands.REMOVE

    def has_coordinates(self):
        """Whether the line has X, Y, I, J or R words."""
        return any(letter in WORD_FACTORS for letter, _ in self.words or ())

    def parse_move(self):
        """Read a line that is one move: G0, G1, G2 or G3 with its words, or only the
        words. False when it is not. A line that can not be read here is passed
        through, so that LinuxCNC tells what is wrong with it."""
        if self.code.startswith('/'):
            # may be skipped, and then where it leads to does not count
            return False
        letters = [letter for letter, _ in self.words or ()]
        codes = [letter + value for letter, value in self.words or () if letter in 'GMT']
        if not (len(codes) == 1 and codes[0] in MOVE_CODES
                or not codes and self.has_coordinates()):
            return False
        if len(set(letters)) != len(letters):
            return False
        if codes:
            self.token = codes[0]
            self.command = ('G', int(self.flip_arc(codes[0])[1:]))
            self.type = Commands.MOVE_LINEAR if self.token in ('G0', 'G1') else Commands.MOVE_ARC
        else:
            self.type = Commands.XY
        for letter, value in self.words:
            if letter == 'G' or letter == 'Z' and '#<' not in value:
                # The height of the torch is not set by the numbers of a program
                continue
            self.params[letter] = number_or_formula(value) if letter in WORD_FACTORS else value
        if 'F' in self.params:
            self.params['F'] = self.feed_value(self.params['F'])
        self.parse_inline_comment()
        return True

    def parse_coordinates(self):
        """The X and Y of a line that is passed through.

        Next to other codes the words of a move are scaled and mirrored as well.
        Where the line leads to is None when that is not known here.
        """
        code = re.sub(r"EXISTS|EXP|FIX|XOR", "", without_names(self.code))
        for axis in 'XY':
            if code.startswith('O') or axis in code:
                self.params[axis] = None
        codes = [letter + value for letter, value in self.words or () if letter == 'G']
        if not self.has_coordinates() \
                or any(code not in CODES_WITH_MOVE + CODES_WITH_POINT for code in codes):
            return
        optional = self.code.startswith('/')
        is_move = all(code in CODES_WITH_MOVE for code in codes) and not optional
        out = ['/'] if optional else []
        for letter, value in self.words:
            value = number_or_formula(value) if letter in WORD_FACTORS else value
            if letter in ('X', 'Y') and is_move:
                self.params[letter] = value
            word = self.word_text(letter, value)
            out.append(self.flip_arc(word) if letter == 'G' else word)
        self.output = ' '.join(out + COMMENTS.findall(self.raw))

    def flip_arc(self, code):
        """G2 for G3 and the other way round, when the part is mirrored or flipped."""
        return {'G2': 'G3', 'G3': 'G2'}.get(code, code) if self.arc_flip else code

    @staticmethod
    def number_text(value):
        """A number the way it is written to the parsed program."""
        return f'{value:.6f}' if value < 0.001 else f'{value:.3f}'

    @classmethod
    def word_text(cls, letter, value):
        """A word the way it is written to the parsed program."""
        if letter not in WORD_FACTORS:
            return f'{letter}{value}'
        if isinstance(value, float):
            value = cls.number_text(value)
        return f'{letter}[{value}*{WORD_FACTORS[letter]}]'

    def parse_spindle_on(self):
        self.type = Commands.SPINDLE_ON
        self.command = ('M', int(self.token[1:]))
        # split the raw line at the token
        line = self.code.split(self.token, 1)[1]
        # Both words are optional and can come in either order. Without $ it is
        # spindle 0, the torch, also when there is an S.
        spindle = re.search(r"\$\s*(\d+)", line)
        speed = re.search(r"S\s*(\d*\.?\d+)", line)
        self.params['$'] = int(spindle.group(1)) if spindle else 0
        self.params['S'] = speed.group(1) if speed else 1
    
    def parse_spindle_off(self):
        self.type = Commands.SPINDLE_OFF
        self.command = ('M', int(self.token[1:]))
        # split the raw line at the token
        line = self.code.split(self.token, 1)[1]
        params = re.findall(r"\$\d+", line)
        if len(params) == 1:
            self.params['$'] = int(params[0][1:])
        elif len(params) == 0:
            # no spindle reference found so assume $-1
            self.params['$'] = int(-1)

    def parse_material(self):
        # Using the an enhanced version of the magic material
        # format used in qtplasmac we support
        # the dynamic creation of a cut material/process.
        # At this point only dynamic materials are supported with the
        # intention that a tool like SheetCam can hold all the material
        # data and thus not require syncing of data back to the plasma
        # processes database. Only valid for o=0 at the moment.
        # Used params:
        # o=0,
        # na=the material name/description
        # ph=pierce height
        # pd=pierce delay
        # ch=cut height
        # fr=feed rate
        # kw=kerf width
        # th=thc on (1) or off (0) 
        # ca=cut amps
        # cv=cut voltage
        # pe=pause at end
        # jh=puddle jump height
        # jd=puddle jump delay
        # mt=material thickness
        # mc=material type code
        #    Valid codes are:
        #    al -- aluminium
        #    ms -- steel
        #    ss -- stainless steel
        #    cp -- copper
        #    br -- brass
        self.comment = self.raw
        LOG.debug("Magic comment material parsing")
        line = self.raw.strip(" ()")
        # clean the line for processing.  It needs to be very specific
        line = re.sub(r",\s*", ",", line)
        parts = dict(item.split("=") for item in line.split(","))
        if int(parts['o']) != 0:
            LOG.debug("Magic comment material parsing - type set as PASSTHROUGH")
            self.type = Commands.PASSTHROUGH
        else:
            # mandatory
            LOG.debug("Magic comment material parsing - building out details to parent object")
            self._parent.pierce_height = float(parts['ph'])
            self._parent.pierce_delay = float(parts['pd'])
            self._parent.cut_height  = float(parts['ch'])
            self._parent.active_feedrate = self._parent.cut_speed = float(parts['fr'])
            # optional
            self._parent.active_thickness = float(parts.get('mt', 8/UNITS_PER_MM))
            LOG.debug(f"material parsing - thickness = {self._parent.active_thickness}")
            self._parent.process_name = parts.get('na', 'Automatic Process')
            self._parent.thc = int(parts.get('th', 0))
            self._parent.volts = float(parts.get('cv', 99))
            self._parent.active_kerf = self._parent.kerf_width = float(parts.get('kw', 1.5/UNITS_PER_MM))
            if 'kcomp' in parts:
                self._parent.program_kerf_compensated = str(parts['kcomp']).strip() == '1'
            self._parent.plunge_rate = 100
            self._parent.puddle_height = float(parts.get('jh', 0))
            self._parent.puddle_delay = float(parts.get('jd', 0))
            self._parent.amps = int(parts.get('ca', 40))
            self._parent.pressure = 90
            self._parent.pause_at_end = float(parts.get('pe', 0))
            self._parent.active_cutchart = 99999
            # now determine and set materialID and thicknessID from DB
            linear_system_list = PLASMADB.linearsystems()
            for linear_system in linear_system_list:
                if linear_system.name == UNITS:
                    linear_system_id = linear_system.id
            thickness_list = PLASMADB.thicknesses(linear_system_id)
            for thickness in thickness_list:
                if thickness.thickness == self._parent.active_thickness:
                    self._parent.active_thicknessid = thickness.id
            mat_code = parts.get('mc', None)
            if mat_code is not None:
                material_list = PLASMADB.materials()
                for mat in material_list:
                    if mat.code == mat_code:
                        self._parent.active_materialid = mat.id
            


    def parse_toolchange(self, combo=False):
        # A tool change is deemed a process change.
        # The Tool Number is to be the unique ID of a Process combination from
        # the CutChart table. This will need to be supported by the
        # CAM having a loading of tools where the tool #  is the
        # tool_number from this table but filtered by machine/units/pressure
        # so that tool_number is unique
        # Param: combo - if True then line has both Tx and M6
        number = re.fullmatch(r"T(\d+)(M6)?", self.code)
        if number is None:
            # a tool number that is calculated by the program
            self.type = Commands.PASSTHROUGH
            return
        tool = int(number.group(1))
        if combo:
            self.type = Commands.PASSTHROUGH
        else:
            self.command = ('T',tool)
            self.type = Commands.TOOLCHANGE
        # test if this process ID is known about
        cut_process = PLASMADB.tool_id(tool)
        LOG.debug(f"parse toolchange - tool = {tool}")
        if len(cut_process) == 0:
            # rewrite the raw line as an error comment
            self.raw = f"; ERROR: Invalid Cutchart ID in Tx. Check CAM Tools: {self.raw}"
            LOG.warning(f'Tool {tool} not a valid cut process in DB')
        else:
            self.cutchart_id = tool
            self._parent.active_cutchart = tool
            if tool == 99999 and self._parent.cut_speed is not None:
                # The values of the magic comment are not in the DB yet, it still
                # has those of the last program with such a comment.
                self._parent.active_feedrate = self._parent.cut_speed
                self._parent.active_kerf = self._parent.kerf_width
            else:
                self._parent.active_feedrate = cut_process[0].cut_speed
                self._parent.active_kerf = cut_process[0].kerf_width
            if tool != 99999:
                # only change tool if not magic tool as already set as part of magic comment
                self._parent.active_thickness = cut_process[0].thickness.thickness
            self._parent.active_machineid = cut_process[0].machineid
            self._parent.active_thicknessid = cut_process[0].thicknessid
            self._parent.active_materialid = cut_process[0].materialid
            

    def parse_feedrate(self):
        # a feed on its own line
        if self.words is None or len(self.words) != 1:
            self.type = Commands.PASSTHROUGH
            return
        self.command = ('F', self.feed_value(self.words[0][1]))

    def feed_value(self, text):
        """The feed for an F word: that of the cut process, if one is selected.
        A feed that the program calculates stays as it is."""
        feed = number_or_formula(text)
        if isinstance(feed, float) and self._parent.active_feedrate is not None:
            feed = self._parent.active_feedrate
        return feed


    def set_inches(self):
        global UNITS_PER_MM
        UNITS_PER_MM = 25.4
        self.command = ('G', 20)


    def set_mms(self):
        global UNITS_PER_MM
        UNITS_PER_MM = 1
        self.command = ('G', 21)


    def cutter_comp_error(self):
        # cutter compensation detected.  Not supported by processor
        self.errors['compError'] = "Cutter compensation detected. \
                                    Ensure all compensation is baked into the tool path."
        err = getattr(self._parent, 'err', None) or sys.stderr
        print('ERROR:CUTTER_COMP:INVALID GCODE FOUND', file=err)
        err.flush()
        self.type = Commands.REMOVE

    def get_active_feedrate(self):
        return self._parent.active_feedrate

    def placeholder(self):
        LOG.debug(f'Type PLACEHOLDER -- {self.token} -- found - this code is not handled or considered')
        pass


class HoleBuilder:
    def __init__(self, out=None):
        self.out = out if out is not None else sys.stdout
        self.torch_on = False
        self.elements = []

    # def degrees(self, rad):
    #     #convert radians to degrees to help decipher the angles
    #     return(rad *(180/pi))

    def line_length(self, x1, y1, x2, y2):
        a = (x2 - x1)**2
        b = (y2 - y1)**2
        s = a + b
        rtn = sqrt(s)
        return rtn

    def create_ccw_arc_gcode(self, x, y, rx, ry):
        return {
            "code": "G3",
            "x": x,
            "y": y,
            "i": rx,
            "j": ry
        }

    def create_cw_arc_gcode(self, x, y, rx, ry):
        return {
            "code": "G2",
            "x": x,
            "y": y,
            "i": rx,
            "j": ry
        }

    def create_line_gcode(self, x, y, rapid):
        return {
            "code": "G0" if rapid else "G1",
            "x": x,
            "y": y
        }

    def create_cut_on_off_gcode(self, cut_on, spindle=0):
        self.torch_on = cut_on
        return {
            "code": f"M3 ${spindle}" if cut_on else "M5 $-1"
        }

    def create_kerf_off_gcode(self):
        return {
            "code": "G40"
        }

    def create_comment(self, txt):
        return {
            "code": f"({txt})"
        }
        
    def create_debug_comment(self, txt):
        return {
            "code": f"({txt})" if DEBUG_COMMENTS else None
        }

    def create_dwell(self, t):
        # add a G4 Pn dwell between segments
        return {
             "code": f"G4 P{t}"
        }
        
    def create_feed(self, r):
        return {
            "code": f"F{r}"
        }
    
    def create_absolute_arc(self):
        return {
            "code": "G90.1"
        }

    def create_relative_arc(self):
        return {
            "code": "G91.1"
        }

    def create_thc_off_synch(self):
        return {
            "code": "M62 P2"
        }

    def create_thc_on_synch(self):
        return {
            "code": "M63 P2"
        }
        
    def create_relative(self):
        return {
            "code": "G91"
        }
    
    def create_absolute(self):
        return {
            "code": "G90"
        }
    
    def reset_feed(self):
        return {
            "code": "F#<_hal[plasmac.cut-feed-rate]>"}

    def element_to_gcode_line(self, e):
        if PRECISION == 4:
            xy = '{} x{:.4f} y{:.4f}'
            ij = ' i{:.4f} j{:.4f}'
        else:
            xy = '{} x{:.6f} y{:.6f}'
            ij = ' i{:.6f} j{:.6f}'
        
        if 'i' in e:
            line = (xy + ij).format(e['code'], e['x'], e['y'], e['i'], e['j'])
        elif 'x' in e:
            line = xy.format(e['code'], e['x'], e['y'])
        else:
            line = e['code']
        return line

    def plasma_mark(self, line, x, y, delay):
        self.elements=[]
        # feed_rate = line.get_active_feedrate()
        self.elements.append(self.create_comment('---- Marking/Spotting Start ----'))
        #self.elements.append(self.create_feed(feed_rate))
        self.elements.append(self.create_line_gcode(x, y, True))
        self.elements.append(self.create_cut_on_off_gcode(True, 2))
        self.elements.append(self.create_relative())
        self.elements.append(self.create_line_gcode((0.001/UNITS_PER_MM), 0, False))
        self.elements.append(self.create_absolute())
        #self.elements.append(self.create_dwell(delay *1.2))
        self.elements.append(self.create_cut_on_off_gcode(False))
        self.elements.append(self.create_comment('---- Marking/Spotting End ----'))

    def plasma_hole(self, line, x, y, d, kerf, leadin_radius, hidef_settings=None, hidef=False):
        # Params:
        # x:              Hole Centre X position
        # y:              Hole Centre y position
        # d:              Hole diameter
        # kerf:           Kerf width for cut
        # leadin_radius:  Radius for the lead in arc
        # splits[]:       List of length segments. Segments will support different speeds
        #                 and starting positions of the circle. Including overburn
        
        # Arc intersect calculation
        def arc_intersect(h1, k1, h2, k2, r1, r2):
            # h1,k1 = center of circle/arc 1
            # h2,k2 = center of circle/arc 2
            # r1 = radius of circle/arc 1
            # r2 = radius of circle/arc 2
            # distance between centres as L
            L = sqrt((h2-h1)**2 + (k2-k1)**2)
            # Calculate the distance 'a' from the center of the first circle
            # to the point between intersection points
            a = (r1**2 - r2**2 + L**2) / (2*L)
            # Calculate the distance 'b' from the line joining the centers
            # to the intersection points
            b = sqrt(r1**2 - a**2)
            x = h1 + (a*(h2-h1))/L + (b*(k2-k1))/L
            y = k1 + (a*(k2-k1))/L - (b*(h2-h1))/L
            return (x,y)

        
        LOG.debug('Build smart hole')
        #kerf compensation
        # often code is already compensated. We need to be able to tell the script if it is
        #changed the radius parameter to be ad diameter which is more in keeping with the hole data methodology
        feed_rate = line.get_active_feedrate()
        arc1_feed = feed_rate * hal.get_value('qtpyvcp.plasma-arc1-percent.out')/100
        arc2_feed = feed_rate * hal.get_value('qtpyvcp.plasma-arc2-percent.out')/100
        arc3_feed = feed_rate * hal.get_value('qtpyvcp.plasma-arc3-percent.out')/100
        overburn_feed = feed_rate * hal.get_value('qtpyvcp.plasma-overburn-percent.out')/100
        leadin_feed = feed_rate * hal.get_value('qtpyvcp.plasma-leadin-percent.out')/100

        straight_leadin = hal.get_value('qtpyvcp.plasma-force-straight-leadin.checked')
        overburn_adjustment = hal.get_value('qtpyvcp.plasma-overburn-adjustment.out')/100

        if hidef and hidef_settings is not None:
            # over ride all the UI settings with the hidef data for hole build
            # "hidef_leadin_radius": hidef_leadin_radius,
            # "hidef_kerf": hidef_kerf,
            # "hidef_cutheight": hidef_cutheight,
            # "hidef_leadin_speed": hidef_leadin_speed,
            # "hidef_speed1": hidef_speed1,
            # "hidef_speed2": hidef_speed2,
            # "hidef_speed3": hidef_speed3,
            # "hidef_overburn_speed": hidef_overburn_speed,
            # "hidef_overburn_adjust": hidef_overburn_adjust,
            # "hidef_straight_leadin": hidef_straight_leadin
            leadin_feed = hidef_settings["hidef_leadin_speed"]
            arc1_feed = hidef_settings["hidef_speed1"]
            arc2_feed = hidef_settings["hidef_speed2"]
            arc3_feed = hidef_settings["hidef_speed3"]
            overburn_feed = hidef_settings["hidef_overburn_speed"]
            overburn_adjustment = hidef_settings["hidef_overburn_adjust"]
            straight_leadin = hidef_settings["hidef_straight_leadin"]
            LOG.debug(f"HiDef settings applied to hole: {leadin_radius}")
            

        LOG.debug(f"Key params: kerf={kerf}, leadin_radius={leadin_radius}")

        r = float(d) / 2.00
        kc = float(kerf) / 2.00
        # kerf larger than hole -> hole disappears
        # Mark that hole has been ignored with a comment.
        if kc > r:
            self.elements = []
            self.elements.append(self.create_comment('1/2 Kerf > Hole Radius.  Smart Hole processing skipped.'))
            return

        # convert split distances to angles (in radians)
        split_angles = []
        full_circle = pi * 2  # 360 degrees. We need to use this for a segment moving to 12 O'clock
        degs90 = pi / 2
        # crossed_origin = False
        # for spt in splits:
            # using the relationship of arc_length/circumfrance = angle/360 if you work the algebra you find:
            # angle = arc_length/radius (in radians)
            # tmp_ang = float(spt) / float(r)     # need to typecast to prevent Python from truncating to whole values, maybe should be double?
            # this_ang = tmp_ang    # Accoding to Juha, all angles are from 0 degrees, -ve angles to the right, +ve angles to the left
            # this_ang = full_circle + tmp_ang    # Accoding to Juha, all angles are from 0 degrees, -ve angles to the right, +ve angles to the left
            # if (this_ang > full_circle) and (crossed_origin == False):
            #     # Has this split got to the 0deg/360 deg  origin?
            #     # when we cross the origin, add a 360 degree keep it in the correct order
            #     split_angles.append(full_circle)
            #     this_ang = tmp_ang
            #     crossed_origin = True
            # split_angles.append(this_ang)
            # LOG.debug(f"Splits to angles: Split = {spt}, Angle = {this_ang} rad, {degrees(this_ang)} deg")
        #Sorting is not helpful with splits becasue the smaller values come before the first segment.
        #We need to keep segments in order

        # d and leadin_radius are nominal geometry parameters. The caller
        # normalises compensated input back to nominal diameter, so the target
        # kerf is always applied exactly once here.
        r = r - kc
        leadin_radius = leadin_radius - kc
        LOG.debug(f"Adjusted leadin_radius={leadin_radius}")

        # the first real point of the hole (after leadin)
        arc_x0 = x
        arc_y0 = y + r
        # center for the final arc in an arc lead in
        leadin_arc_cx = None
        leadin_arc_cy = None
        # flag for leadin type
        is_straight_leadin = False

        # make sure gcode elements list is empty
        self.elements = []

        if line.active_g_modal_groups[4] == 'G91.1':
            self.elements.append(self.create_absolute_arc())
        if hidef:
            self.elements.append(self.create_comment('---- HiDef Hole ----'))
        self.elements.append(self.create_debug_comment(f'Hole Center x={x} y={y} r={r} leadin_r={leadin_radius}'))
        self.elements.append(self.create_debug_comment(f'First point on hole: x={arc_x0} y={arc_y0}'))
        self.elements.append(self.create_debug_comment(f'Leadin... Forced Straight = {straight_leadin}'))

        centre_to_leadin_diam_gap = fabs(arc_y0 - (2 * leadin_radius) - y)
        
        # set the lead in speed
        self.elements.append(self.create_feed(leadin_feed))
        # turn off the THC
        self.elements.append(self.create_thc_off_synch())

        # leadin radius too small or greater (or equal) than r.
        # --> use straight leadin from the hole center.
        if leadin_radius < 0 or leadin_radius >= r-kc or straight_leadin:
            LOG.debug("Build straight leadin")
            if straight_leadin:
                self.elements.append(self.create_debug_comment('forced straight leadin'))
            else:
                self.elements.append(self.create_debug_comment('too small'))
            self.elements.append(self.create_line_gcode(x, y, True))
            self.elements.append(self.create_kerf_off_gcode())
            # TORCH ON
            self.elements.append(self.create_cut_on_off_gcode(True))
            self.elements.append(self.create_line_gcode(arc_x0, arc_y0, False))
            is_straight_leadin = True

        # leadin radius <= r / 2.
        # --> use half circle leadin
        # done nothing here
        elif leadin_radius <= (r / 2):
            LOG.debug("Build radius leadin where leadin_radius <= r/2")
            self.elements.append(self.create_debug_comment('Half circle radius'))
            # rapid to hole centre
            self.elements.append(self.create_debug_comment(f'Half circle radius. Centre-to-Leadin-Gap={centre_to_leadin_diam_gap}'))
            if centre_to_leadin_diam_gap < kerf:
                LOG.debug("... single arc")
                self.elements.append(self.create_debug_comment('... single arc'))
                self.elements.append(self.create_line_gcode(x, y, True))
                self.elements.append(self.create_kerf_off_gcode())
                # TORCH ON
                self.elements.append(self.create_cut_on_off_gcode(True))
                self.elements.append(self.create_line_gcode(x, arc_y0 - 2 * leadin_radius, False))
                self.elements.append(self.create_ccw_arc_gcode(arc_x0, arc_y0, x, arc_y0 - leadin_radius))
            else:
                LOG.debug("... double back arc")
                self.elements.append(self.create_debug_comment('... double back arc'))
                self.elements.append(self.create_line_gcode(x, y, True))
                self.elements.append(self.create_kerf_off_gcode())
                # TORCH ON
                self.elements.append(self.create_cut_on_off_gcode(True))
                self.elements.append(self.create_cw_arc_gcode(x, y + centre_to_leadin_diam_gap, \
                                                              x, y + centre_to_leadin_diam_gap/2))
                self.elements.append(self.create_ccw_arc_gcode(arc_x0, arc_y0, x, arc_y0 - leadin_radius))
            leadin_arc_cx = x
            leadin_arc_cy = arc_y0 - leadin_radius
            LOG.debug(f"Half circle radius leading arc centre: {leadin_arc_cx} , {leadin_arc_cy}")

        # r/2 < leadin radius < r.
        # --> use combination of leadin arc and a smaller arc from the hole center
        else:
            # TODO:
            LOG.debug("Build radius leadin where leadin_radius > r/2")
            self.elements.append(self.create_debug_comment('Greater than Half circle radius'))
            self.elements.append(self.create_debug_comment(f'Half circle radius. Centre-to-Leadin-Gap={centre_to_leadin_diam_gap}'))

            if centre_to_leadin_diam_gap < kerf:
                LOG.debug("... single arc")
                self.elements.append(self.create_debug_comment('... single arc'))
                self.elements.append(self.create_line_gcode(x, y, True))
                self.elements.append(self.create_kerf_off_gcode())
                # TORCH ON
                self.elements.append(self.create_cut_on_off_gcode(True))
                self.elements.append(self.create_line_gcode(x, y - centre_to_leadin_diam_gap, False))
                self.elements.append(self.create_ccw_arc_gcode(arc_x0, arc_y0, x, arc_y0 - leadin_radius))
            else:
                LOG.debug("... double back arc")
                self.elements.append(self.create_debug_comment('... double back arc'))
                self.elements.append(self.create_line_gcode(x, y, True))
                self.elements.append(self.create_kerf_off_gcode())
                # TORCH ON
                self.elements.append(self.create_cut_on_off_gcode(True))
                self.elements.append(self.create_ccw_arc_gcode(x, y - centre_to_leadin_diam_gap, \
                                                              x, y - centre_to_leadin_diam_gap/2))
                self.elements.append(self.create_ccw_arc_gcode(arc_x0, arc_y0, x, arc_y0 - leadin_radius))
            leadin_arc_cx = x
            leadin_arc_cy = arc_y0 - leadin_radius
            LOG.debug(f"Greater than half circle radius leading arc centre: {leadin_arc_cx} , {leadin_arc_cy}")


            
            
            #leadin_diameter =  (leadin_radius + kc) * 2
            #from_centre = leadin_diameter - (r + kc)  # distance from centre
            # always start from centre of the hole
            #start1_x = x
            #startl_y = y
            #start1_y = r + from_centre  + kc # Y coordinate of start position
            
            # rapid to hole centre
            #self.elements.append(self.create_line_gcode(x, y , True))
            
            # self.elements.append(self.create_line_gcode(x, y-d/2 , True))
            # if abs(from_centre) < (kerf * 2):
            #      # no room for arc, use straight segment from hole centre
            #     self.elements.append(self.create_comment('no room for arc, use straight segment from hole centre...'))
            #     self.elements.append(self.create_line_gcode(start1_x, start1_y, False))
            # elif start1_y < r:
            #     # leadin diameter is shorter than hole radius, Use G2 for first arc
            #     self.elements.append(self.create_comment('leadin diameter is shorter than hole radius, Use G2 for first arc...'))
            #     self.elements.append(self.create_cw_arc_gcode(start1_x , start1_y, x, start1_y - from_centre))
            # else:
            #     #leadin diameter is longer than hole radius, Use G3 for first arc
            #     self.elements.append(self.create_comment('leadin diameter is longer than hole radius, Use G3 for first arc...'))
            #     self.elements.append(self.create_ccw_arc_gcode(x , -(leadin_diameter) , x, -(start1_y - from_centre/2)))
            # self.elements.append(self.create_ccw_arc_gcode(x , y - kc, x, -(leadin_diameter-(leadin_diameter - kc)/2)))

        self.elements.append(self.create_comment('Hole...'))
        #this has been reworked quite a bit. The original code was referring to the cursor X & Y positions and they needed to be the hole centre
        # TODO: not happy with this as it only works where x = 0 I think. Nees to be more robust
        cx = x
        cy = y
        # build the split angles
        inner_cut_radius = r - kc
        leadin_outer_cut_radius = leadin_radius + kc
        cut_end_angle = full_circle - kc/r + overburn_adjustment
        if is_straight_leadin:
            arc3_end_angle = full_circle - kerf/r
        else:
            arc3_end_x, arc3_end_y = \
                          arc_intersect(x, y, \
                                  leadin_arc_cx, leadin_arc_cy, \
                                  inner_cut_radius, leadin_outer_cut_radius)
            # calc arc3 end angle from x,y points, against hole centre
            arc3_end_angle = full_circle - atan2(arc3_end_y, arc3_end_x)
            LOG.debug(f"arc3 end x,y: {(arc3_end_x, arc3_end_y)}")
            
        if cut_end_angle <= arc3_end_angle:
            cut_end_angle = arc3_end_angle + radians(0.5)

        split_angles = \
            [radians(60), \
            arc3_end_angle - radians(60), \
            arc3_end_angle, \
            cut_end_angle]

        LOG.debug(f"arc3 end angle: {arc3_end_angle} rads,  {degrees(arc3_end_angle)} degs")
        LOG.debug(f"split angle list = {split_angles}")
        
        if len(split_angles) > 0:
            sector_num = 0
            prev_angle = 0.0
            for sang in split_angles:
                end_angle = sang
                end_x = ( cx + r * cos(end_angle + degs90))
                end_y = ( cy + r * sin(end_angle + degs90))
                if sang == full_circle or sang == 0:
                    #reset coordinates to 0,0 if angle = 360 degrees. We want the next segments to refer to 0 degrees
                    end_x = x
                    end_y = y + r
                # if sang < split_angles[0] and sang > 0.00:
                #     #conditional to coordinate positive angles
                #     end_x = (cx - r * math.cos(end_angle + degs90))
                #     end_y = (cy - r * math.sin(end_angle + degs90))
                #comment the code
                self.elements.append(self.create_debug_comment(f'Settings: end_angle {str(end_angle)} radians {str(degrees(end_angle))} degrees'))
                self.elements.append(self.create_comment(f'Sector number: {sector_num}'))
                # only process a sector if the angle is different from the previous sector.
                # same angle means 0 length sector and creating arc will generate odd behaviour
                if sang > prev_angle:
                    if sector_num == 0:
                        self.elements.append(self.create_feed(arc1_feed))
                    elif sector_num == 1:
                        self.elements.append(self.create_feed(arc2_feed))
                    elif sector_num == 2:
                        self.elements.append(self.create_feed(arc3_feed))
                    elif sector_num == 3:
                        self.elements.append(self.create_feed(overburn_feed))
                    self.elements.append(self.create_ccw_arc_gcode(end_x, end_y, cx, cy))
                else:
                    self.elements.append(self.create_comment(f'Sector number: {sector_num} collapased as angle smaller than previous sector'))
                    
                # if (end_x == 0.00 and end_y == 0.00) == False:
                #     #if not 12 O'clock, dwell for 0.5 sec so we have a visual indicator of each segment
                #     # we need to insert a call to a procedure that creates the required gcode actions at the end of each segment
                #     self.elements.append(self.create_dwell('0.5'))
                sector_num += 1
                prev_angle = sang
        else:
            # create hole as four arcs. no overburn or anything special.
            self.elements.append(self.create_ccw_arc_gcode(x-r, y, x, y))
            self.elements.append(self.create_ccw_arc_gcode(x, y-r, x, y))
            self.elements.append(self.create_ccw_arc_gcode(x+r, y, x, y))
            self.elements.append(self.create_ccw_arc_gcode(x, y+r, x, y))

        # TORCH OFF
        if self.torch_on:
            self.elements.append(self.create_cut_on_off_gcode(False))
        # turn on the THC
        self.elements.append(self.create_thc_on_synch())
        # reset feed rate
        # self.elements.append(self.create_feed(feed_rate))
        self.elements.append(self.reset_feed())
        if line.active_g_modal_groups[4] == 'G91.1':
            self.elements.append(self.create_relative_arc())

    def generate_hole_gcode(self):
        for e in self.elements:
            if e['code'] is not None:
                self.out.write(self.element_to_gcode_line(e) + '\n')
                self.out.flush()


class PierceBuilder:
    def __init__(self, out=None):
        self.out = out if out is not None else sys.stdout

    def generate_pierce_gcode(self, line):
        self.out.write('M3 $0\n')
        if line.active_g_modal_groups[3] == 'G90':
            # shift from absolute to relative
            self.out.write('G91\n')
        # small wiggle
        self.out.write('G1 X0.0001\n')
        if line.active_g_modal_groups[3] == 'G90':
            # shift back to absolute
            self.out.write('G90\n')
        self.out.write('M5 $0\n')
        self.out.flush()


class HiDefHole:
    def __init__(self, data_list):
        self.hole_list = []
        for d in data_list:
            LOG.debug(f'HiDefHole init: data_list={data_list}')
            self.hole_list.append({'hole': d.hole_size, \
                                   'leadinradius': d.leadin_radius, \
                                   'kerf': d.kerf, \
                                   'cutheight': d.cut_height, \
                                   'leadin_speed': d.leadin_speed, \
                                   'speed1': d.speed1, \
                                   'speed2': d.speed2, \
                                   'speed3': d.speed3, \
                                   'overburn_speed': d.overburn_speed, \
                                   'overburn_adjust': d.overburn_adjust, \
                                   'straight_leadin': d.straight_leadin, \
                                   'amps': d.amps
                                   })
        # for i in range(len(self.hole_list)):
        #     # calculate the scale factors to use.
        #     # Factors are scaled over the diameter range of the hole
        #     if i > 0:
        #         delta = self.hole_list[i]['hole'] - self.hole_list[i-1]['hole']
        #         LOG.debug(f"HiDefHole init: delta calc.  i={i}, delta={delta}: {self.hole_list[i]['hole']} - {self.hole_list[i-1]['hole']}")
        #         self.hole_list[i]['scale_leadinradius'] = self.hole_list[i]['leadinradius']/delta
        #         self.hole_list[i]['scale_kerf'] = self.hole_list[i]['kerf']/delta       # why would kerf scale?
        #         self.hole_list[i]['scale_cutheight'] = self.hole_list[i]['cutheight']/delta
        #         self.hole_list[i]['scale_leadin_speed'] = self.hole_list[i]['leadin_speed']/delta
        #         self.hole_list[i]['scale_speed1'] = self.hole_list[i]['speed1']/delta
        #         self.hole_list[i]['scale_speed2'] = self.hole_list[i]['speed2']/delta
        #         self.hole_list[i]['scale_speed3'] = self.hole_list[i]['speed3']/delta
        #         self.hole_list[i]['scale_overburn_speed'] = self.hole_list[i]['overburn_speed']/delta
        #         self.hole_list[i]['scale_overburn_adjust'] = self.hole_list[i]['overburn_adjust']/delta

    def get_attribute(self, attribute, holesize):
        """
        Valid attributes:
            leadinradius
            kerf
            cutheight
            speed1
            speed2
            speed3
            overburn_speed
            overburn_adjust
            straight_leadin
        """
        for i in range(1, len(self.hole_list)):
            # exact matches so no need for scaling
            if self.hole_list[i-1]['hole'] == holesize:
                lr = self.hole_list[i-1][f'{attribute}']
                LOG.debug(f'HiDefHole get_attribute: holesize={holesize}, attribute={attribute}, lr={lr}')
                return lr

            if self.hole_list[i]['hole'] == holesize:
                lr = self.hole_list[i][f'{attribute}']
                LOG.debug(f'HiDefHole get_attribute: holesize={holesize}, attribute={attribute}, lr={lr}')
                return lr

            # hole is somwehere in a band between two sizes.  So need to scale some of the parameters
            # Scaling process for those attributes that do scale:
            # 1. get the bottom boundary metric
            # 2. get the delta of the metric and divide by the hole size delta. This give a scale per hole size unit
            # 3. test if metric changes between hole bounds.  If not then no scaling and use bottom value. Else do #4
            # 4. result:  (target_hole_size - bottom_boundry_hole_size) x metric_delta + bottom_boundary_metric             
            if self.hole_list[i-1]['hole'] <= holesize and holesize <= self.hole_list[i]['hole']:
                if attribute == 'straight_leadin':
                    lr = self.hole_list[i][f'{attribute}']
                    LOG.debug(f'HiDefHole get_attribute: holesize={holesize}, attribute={attribute}, lr={lr}')
                    return lr

                # test if there is a scaling task to be done or not
                if self.hole_list[i-1][f'{attribute}'] == self.hole_list[i][f'{attribute}']:
                    lr = self.hole_list[i-1][f'{attribute}']
                    LOG.debug(f'HiDefHole get_attribute: no scaling needed >> holesize={holesize}, attribute={attribute}, lr={lr}')
                    return lr

                bottom_boundary_metric = self.hole_list[i-1][f'{attribute}']
                top_boundary_metric = self.hole_list[i][f'{attribute}']
                metric_delta = top_boundary_metric - bottom_boundary_metric
                target_hole_size_delta = holesize - self.hole_list[i-1]['hole']
                hole_size_delta = self.hole_list[i]['hole'] - self.hole_list[i-1]['hole']
                metric_delta_scale = metric_delta / hole_size_delta

                # there is scaling to be done so calc this
                lr = target_hole_size_delta * metric_delta_scale + bottom_boundary_metric
                LOG.debug(f'HiDefHole get_attribute: scaled attribute >> holesize={holesize}, attribute={attribute}, lr={lr}')
                LOG.debug('HiDefHole get_attribute: scaling calc data:')
                LOG.debug(f'    >>  bottom_boundary_metric={bottom_boundary_metric}')
                LOG.debug(f'    >>  top_boundary_metric={top_boundary_metric}')
                LOG.debug(f'    >>  metric_delta={metric_delta}')
                LOG.debug(f'    >>  hole_size_delta={hole_size_delta}')
                LOG.debug(f'    >>  target_hole_size_delta={target_hole_size_delta}')
                LOG.debug(f'    >>  metric_delta_scale={metric_delta_scale}')
                return lr
            
        # catch all return in case its all fallen through
        LOG.debug('HiDefHole get_attribute: Return NONE')
        return None


    def leadin_radius(self, holesize):
        return self.get_attribute('leadinradius', holesize)
    
    def kerf(self, holesize):
        return self.get_attribute('kerf', holesize)
    
    def cut_height(self, holesize):
        return self.get_attribute('cutheight', holesize)

    def leadin_speed(self, holesize):
        return self.get_attribute('leadin_speed', holesize)
    
    def speed1(self, holesize):
        return self.get_attribute('speed1', holesize)
    
    def speed2(self, holesize):
        return self.get_attribute('speed2', holesize)
    
    def speed3(self, holesize):
        return self.get_attribute('speed3', holesize)
    
    def overburn_speed(self, holesize):
        return self.get_attribute('overburn_speed', holesize)
    
    def overburn_adjust(self, holesize):
        return self.get_attribute('overburn_adjust', holesize)
    
    def straight_leadin(self, holesize):
        return self.get_attribute('straight_leadin', holesize)
    

class PreProcessor:
    def __init__(self, inCode, out=None, err=None):
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self._new_gcode = []
        self._parsed = []
        self.preparsed = False
        self._line = ''
        self._line_num = 0
        self._line_type = 0
        self._orig_gcode = None
        self.active_g_modal_grps = {}
        self.active_m_modal_grps = {}
        self.active_cutchart = None
        self.active_feedrate = None
        self.active_thickness = None
        self.active_kerf = None
        self.active_machineid = None
        self.active_thicknessid = None
        # self.active_materialid = hal.get_value('qtpyvcp.material-id')
        self.active_materialid = None
        # used for Magic material/process system
        self.process_name = None
        self.program_kerf_compensated = None  # set by the kcomp magic field
        self.pierce_height = None
        self.pierce_delay = None
        self.cut_height  = None
        self.cut_speed = None
        self.volts = None
        self.kerf_width = None
        self.plunge_rate = None
        self.puddle_height = None
        self.puddle_delay = None
        self.amps = None
        self.pressure = None
        self.pause_at_end = None
        self.thc = None
        # track if flip or mirror is active
        self.g2g3_flip = False

        # find the active machine from the ini string
        machine_name = INI.find('PLASMAC', 'MACHINE')
        machine_list = PLASMADB.machines()
        for machine in machine_list:
            LOG.debug(f"machines in machine_list:{machine}")
            if machine.name == machine_name:
                self.active_machineid = machine.id

        openfile= open(inCode, 'r')
        self._orig_gcode = openfile.readlines()
        openfile.close()
        
        # Test to see if the file has been previously parsed by this processor
        # This test is agnostic of the version of the preprocessor
        # A % in front of the program is not a part of it.
        first_lines = [line.strip() for line in self._orig_gcode if line.strip()]
        self.percent_first = first_lines[:1] == ['%']
        line1, line2 = (first_lines[self.percent_first:] + ['', ''])[:2]
        
        if line1 == '(--------------------------------------------------)':
            LOG.debug("Line1 HAS pre parse match")
            if line2 == '(            Plasma G-Code Preprocessor            )':
                LOG.debug("Line2 HAS pre parse match")
                self.preparsed = True
            else:
                LOG.debug("Line2 not have pre parse match")
        else:
            LOG.debug("Line1 not have pre parse match")


    def set_active_g_modal(self, gcode):
        # get the modal grp for the code and set things
        # if a code is not found then nothing will be set
        for g_modal_grp in G_MODAL_GROUPS:
            if gcode in G_MODAL_GROUPS[g_modal_grp]:
                self.active_g_modal_grps[g_modal_grp] = gcode
                break


    def active_motion_code(self):
        try:
            return self.active_g_modal_grps[1]
        except Exception as e:
            LOG.info(f'Active motion code issue: {e}')
            return None


    def is_kerf_compensated(self):
        """Whether the program geometry is already kerf compensated.

        A kcomp=1/0 field in the magic material comment is authoritative for
        the program. Without it, fall back to the global HAL checkbox used for
        external G-code.
        """
        if self.program_kerf_compensated is not None:
            return self.program_kerf_compensated
        return bool(hal.get_value('qtpyvcp.plasma-is-kerf-compensated.checked'))

    def flag_holes(self):
        LOG.debug("Start Gather info from HAL pins")
        # connect to HAL and collect the data we need to determine what holes
        # should be processes and what are too large
        thickness_ratio = hal.get_value('qtpyvcp.plasma-hole-thickness-ratio.out')
        max_hole_size = hal.get_value('qtpyvcp.plasma-max-hole-size.out')
        
        # arc1_feed_percent = hal.get_value('qtpyvcp.plasma-arc1-percent.out')/100
        
        # arc2_distance = hal.get_value('qtpyvcp.plasma-arc2-distance.out')
        # arc2_feed_percent = hal.get_value('qtpyvcp.plasma-arc2-percent.out')/100
        
        # arc3_distance = hal.get_value('qtpyvcp.plasma-arc3-distance.out')
        # arc3_feed_percent = hal.get_value('qtpyvcp.plasma-arc3-percent.out')/100

        # overburn_adjustment = hal.get_value('qtpyvcp.plasma-overburn-distance.out')
        # overburn_distance = hal.get_value('qtpyvcp.plasma-overburn-distance.out')
        # arc3_feed_percent = hal.get_value('qtpyvcp.plasma-arc3-percent.out')/100
        
        # leadin_feed_percent = hal.get_value('qtpyvcp.plasma-leadin-percent.out')/100
        leadin_radius = hal.get_value('qtpyvcp.plasma-leadin-radius.out')
        
        # The kerf on the screen belongs to this program only if the screen already
        # has its cut process, and then it can be a value the operator has set. The
        # screen gets a new process, or the values of a magic comment, after the
        # holes are built, so until then the kerf comes from the process itself.
        if self.active_cutchart is None or \
           (self.active_cutchart != 99999 and self.active_cutchart == hal.get_value('qtpyvcp.cutchart-id')):
            kerf_width = hal.get_value('qtpyvcp.param-kerfwidth.out')
        else:
            kerf_width = self.active_kerf
            LOG.debug(f"Kerf from cut process {self.active_cutchart}.  Kerf={kerf_width}")
        # The kerf used to generate the incoming geometry; the hole kerf
        # override below is the target kerf for the smart-hole toolpath.
        geometry_kerf = kerf_width
        hole_kerf = hal.get_value('qtpyvcp.plasma-hole-kerf.out')
        if hole_kerf != 0:
            kerf_width = hole_kerf
            LOG.debug(f"Hole Kerf is non Zero [{hole_kerf}].  Kerf aligned to Hole Kerh.  Kerf={kerf_width}")


        # overburn_start_distance_before_zero = hal.get_value('qtpyvcp.plasma-overburn-start-distance.out')
                
        small_hole_size = 0
        small_hole_detect = hal.get_value('qtpyvcp.plasma-small-hole-detect.checked')
        if small_hole_detect:
            small_hole_size = hal.get_value('qtpyvcp.plasma-small-hole-threshold.out')
            
        # marking_voltage = hal.get_value('qtpyvcp.spot-threshold.out')
        marking_delay = hal.get_value('qtpyvcp.spot-delay.out')
        
        # only look for hidef if qtpyvcp.plasma-use-hidef.checked is true
        use_hidef = hal.get_value('qtpyvcp.plasma-use-hidef.checked')
        
        LOG.debug("Got all info from HAL pins")
        
        # old school loop so we can easily peek forward or back of the current
        # record being processed.
        LOG.debug("Start scanning loop")
        i = 0
        while i < len(self._parsed):
            line = self._parsed[i]
            if len(line.command) == 2 and line.type is not Commands.REMOVE:
                if line.command[0] == 'G' and line.command[1] == 3:
                    # this could be a hole, test for it.
                    # NB: Only circles that are defined as cww are deemed to be
                    # a hole.  cw (G2) cuts are deemed as an outer edge not inner.
                                        
                    #[1] find the last X and Y position while grp 1 was either G0 or G1
                    lastx = lasty = None
                    j = i-1
                    for j in range(j, -1, -1):
                        prev = self._parsed[j]
                        # is there an X or Y in the line
                        if 'X' in prev.params.keys():
                            lastx = prev.params['X']
                            break
                    j = i-1
                    for j in range(j, -1, -1):
                        prev = self._parsed[j]
                        # is there an X or Y in the line
                        if 'Y' in prev.params.keys():
                            lasty = prev.params['Y']
                            break
                    endx = line.params['X'] if 'X' in line.params.keys() else lastx
                    endy = line.params['Y'] if 'Y' in line.params.keys() else lasty
                    arc_i = line.params.get('I', 0.0)
                    arc_j = line.params.get('J', 0.0)
                    # With a formula, incremental moves or absolute arc centers, or
                    # after a line of which the end is not known, there is no
                    # telling where the hole is. It is cut the way the program has it.
                    known = (all(isinstance(value, float) for value in
                                 (lastx, lasty, endx, endy, arc_i, arc_j))
                             and line.active_g_modal_groups.get(3) != 'G91'
                             and line.active_g_modal_groups.get(4) != 'G90.1')
                    # The lines that a smart hole takes the place of
                    cut = self.cut_lines(i)
                    # Only the torch cuts smart holes. $1 is the scribe, $2 the spotting.
                    if (known and cut and self._parsed[cut[0]].params['$'] == 0
                            and endx == lastx and endy == lasty):
                        line.is_hole = True
                    else:
                        line.is_hole = False

                    # if line is a hole then prepare to replace
                    # with "smart" holes IF it is within the upper params of a
                    # hole definition.  Nomally <= 5 * thickness
                    if line.is_hole:
                        LOG.debug("Found a Hole. Start HoleBuilder")
                        line.hole_builder = HoleBuilder(out=self.out)
                        centre_x = endx + arc_i
                        centre_y = endy + arc_j
                        radius = line.hole_builder.line_length(centre_x, centre_y,endx, endy)
                        if self.is_kerf_compensated():
                            # The incoming circle is the toolpath; reconstruct
                            # the nominal radius for thresholds and HiDef lookup.
                            radius = radius + geometry_kerf / 2.0
                        diameter = 2 * fabs(radius)
                        circumferance = diameter * pi
                        
                        # see if can find hidef data for this hole scenario
                        if self.active_materialid is not None and use_hidef:
                            LOG.debug(f"Look for HiDef data on this machine/material/thickness {(self.active_machineid, self.active_materialid, self.active_thicknessid)}")
                            hidef_data = PLASMADB.hidef_holes(self.active_machineid, self.active_materialid, self.active_thicknessid)
                        else:
                            hidef_data = []
                        hidef = False
                        LOG.debug(f"Finished hidef data look. Found {len(hidef_data)}")
                        if len(hidef_data) > 0:
                            LOG.debug("Building up hidef hole defintion")
                            # leadin_radius = Column(Float)
                            # kerf = Column(Float)
                            # cut_height = Column(Float)
                            # leadin_speed = Column(Float)
                            # speed1 = Column(Float)
                            # speed2 = Column(Float)
                            # speed3 = Column(Float)
                            # overburn_speed = Column(Float)
                            # overburn_adjust = Column(Float)
                            # straight_leadin = Column(Boolean)

                            hidef_hole = HiDefHole(hidef_data)
                            hidef_leadin_radius = hidef_hole.leadin_radius(diameter)
                            hidef_kerf = hidef_hole.kerf(diameter)
                            hidef_cutheight = hidef_hole.cut_height(diameter)
                            hidef_leadin_speed = hidef_hole.leadin_speed(diameter)
                            hidef_speed1 = hidef_hole.speed1(diameter)
                            hidef_speed2 = hidef_hole.speed2(diameter)
                            hidef_speed3 = hidef_hole.speed3(diameter)
                            hidef_overburn_speed = hidef_hole.overburn_speed(diameter)
                            hidef_overburn_adjust = hidef_hole.overburn_adjust(diameter)
                            hidef_straight_leadin = hidef_hole.straight_leadin(diameter)
                            if None not in (hidef_leadin_radius, hidef_kerf, \
                                            hidef_cutheight, hidef_leadin_speed, hidef_speed1, \
                                            hidef_speed2, hidef_speed3, \
                                            hidef_overburn_speed, hidef_overburn_adjust, \
                                            hidef_straight_leadin):
                                hidef = True
                            LOG.debug(f"HiDef status is {hidef}")
                        
                        if diameter < small_hole_size and small_hole_detect:
                            # removde the hole and replace with a pulse
                            LOG.debug("Hole diamter smaller the small-hole.  Remove hole and replace with pulse")
                            line.hole_builder.\
                                plasma_mark(line, centre_x, centre_y, marking_delay)
                            self.remove_cut(cut, line)
                        elif hidef:
                            LOG.debug("Build a hole using hidef data")
                            #TODO: fix for 3 segments and overburn
                            # hidef_leadin_radius = hidef_hole.leadin_radius(diameter)
                            # hidef_kerf = hidef_hole.kerf(diameter)
                            # hidef_cutheight = hidef_hole.cut_height(diameter)
                            # hidef_leadin_speed = hidef_hole.leadin_speed(diameter)
                            # hidef_speed1 = hidef_hole.speed1(diameter)
                            # hidef_speed2 = hidef_hole.speed2(diameter)
                            # hidef_speed3 = hidef_hole.speed3(diameter)
                            # hidef_overburn_speed = hidef_hole.overburn_speed(diameter)
                            # hidef_overburn_adjust = hidef_hole.overburn_adjust(diameter)
                            # hidef_straight_leadin = hidef_hole.straight_leadin(diameter)
                            hidef_settings = {
                                "hidef_leadin_radius": hidef_leadin_radius,
                                "hidef_kerf": hidef_kerf,
                                "hidef_cutheight": hidef_cutheight,
                                "hidef_leadin_speed": hidef_leadin_speed,
                                "hidef_speed1": hidef_speed1,
                                "hidef_speed2": hidef_speed2,
                                "hidef_speed3": hidef_speed3,
                                "hidef_overburn_speed": hidef_overburn_speed,
                                "hidef_overburn_adjust": hidef_overburn_adjust,
                                "hidef_straight_leadin": hidef_straight_leadin
                                }
                            line.hole_builder.\
                                plasma_hole(line, centre_x, centre_y, diameter, \
                                            hidef_kerf, hidef_leadin_radius, \
                                            hidef_settings, hidef)
                            
                            self.remove_cut(cut, line)
                            
                        elif None in (self.active_thickness, self.active_feedrate):
                            # The material thickness and the cut feed of a smart
                            # hole come from the cut process. Without one, the
                            # hole is cut the way the program has it.
                            LOG.warning("No cut process selected in the program. Smart Hole processing skipped.")
                            line.is_hole = False
                            line.hole_builder = None
                            line.comment = f'{line.comment} (No cut process selected.  Smart Hole processing skipped.)'.strip()
                        elif (diameter <= self.active_thickness * thickness_ratio) or \
                           (diameter <= max_hole_size):
                            LOG.debug("Build a normal hole using UI params")
                            # Only build the hole of within a certain size of
                            # Params:
                            # x:              Hole Centre X position
                            # y:              Hole Centre y position
                            # d:              Hole diameter
                            # kerf:           Kerf width for cut
                            # leadin_radius:  Radius for the lead in arc
                            # splits[]:       List of length segments. Segments will support different speeds. +ve is left of 12 o'clock
                            #                 -ve is right of 12 o'clock
                            #                 and starting positions of the circle. Including overburn
                            if leadin_radius == 0:
                                this_hole_leadin_radius = radius-(radius/4)-(kerf_width/2)
                            else:
                                this_hole_leadin_radius = leadin_radius
                                
                            # arc1_distance = circumferance - arc2_distance - arc3_distance - overburn_start_distance_before_zero
                            # arc2_from_zero = arc1_distance + arc2_distance
                            # arc3_from_zero = arc2_from_zero + arc3_distance
                            # overburn_from_zero = arc3_from_zero + overburn_distance - circumferance
                            # overburn_from_zero = arc3_from_zero + overburn_distance
                            line.hole_builder.\
                                plasma_hole(line, centre_x, centre_y, diameter, \
                                            kerf_width, this_hole_leadin_radius)
                            
                            self.remove_cut(cut, line)
                        else:
                            line.is_hole = False
                            line.hole_builder = None
            i += 1

    def cut_lines(self, index):
        """The first and the last line of the cut that a line is in, its M3 and its M5.
        None when one of them can not be taken out, for there is more on that line."""
        ends = []
        for step in (-1, 1):
            i = index
            while 0 <= i < len(self._parsed) and not re.search(
                    r"^O|M[35](?![\d.])", without_names(self._parsed[i].code)):
                i += step
            token = 'M3' if step < 0 else 'M5'
            if not 0 <= i < len(self._parsed) or self._parsed[i].token != token:
                return None
            ends.append(i)
        return ends

    def remove_cut(self, cut, hole):
        """Take out the cut that a smart hole takes the place of, and the rapid moves
        that lead to it."""
        first, last = cut
        for line in self._parsed[first:last + 1]:
            if line is not hole:
                line.type = Commands.REMOVE
        for line in reversed(self._parsed[:first]):
            if not line.code:
                continue
            if (line.type not in (Commands.MOVE_LINEAR, Commands.XY)
                    or line.active_g_modal_groups.get(1) != 'G0'):
                break
            line.type = Commands.REMOVE

    def flag_pierce(self):
        # old school loop so we can easily peek forward or back of the current
        # record being processed.
        i = 0
        while i < len(self._parsed):
            line = self._parsed[i]
            if len(line.command) == 2:
                if line.command[0] == 'M' and line.command[1] == 3:
                    # this is a torce start so must be a pierce.
                    line.is_pierce = True
                    line.pierce_builder = PierceBuilder(out=self.out)
                            
                    # scan forward to find the M5 and remove all the 
                    # stuff in the moddle using Coammands.REMOVE
                    # Aadd in a wiggle for the pierce 
                    j = i+1
                    for j in range(j, len(self._parsed)):
                        next = self._parsed[j]
                        # mark all lines for removal until find M5
                        next.type = Commands.REMOVE
                        if next.token.startswith('M5'):
                            next.type = Commands.REMOVE
                            break
            i += 1
        

    def parse(self):
        if self.percent_first:
            # LinuxCNC only takes a % that comes before anything else
            self._parsed.append(CodeLine('%', parent=self))
            index = next(i for i, line in enumerate(self._orig_gcode) if line.strip())
            self._orig_gcode[index] = ''
        # Build Header for parsed file
        self._parsed.append(CodeLine( '(--------------------------------------------------)', parent=self))
        self._parsed.append(CodeLine( '(            Plasma G-Code Preprocessor            )', parent=self))
        self._parsed.append(CodeLine(f'(                 {PREPROC_VERSION}                            )', parent=self))
        self._parsed.append(CodeLine( '(--------------------------------------------------)', parent=self))
        # Build inputs for scale, tiles, flip, mirror and rotation
        self._parsed.append(CodeLine( ';inputs', parent=self))
        # The work offset that is active when the program starts, 1 for G54 to 9 for
        # G59.3. The offsets of each one are 20 parameters after those of the last.
        self._parsed.append(CodeLine( '#<ucs_index> = #5220', parent=self))
        self._parsed.append(CodeLine( '#<ucs_x_offset> = #[5221 + [[#<ucs_index>-1] * 20]]', parent=self))
        self._parsed.append(CodeLine( '#<ucs_y_offset> = #[5222 + [[#<ucs_index>-1] * 20]]', parent=self))
        self._parsed.append(CodeLine( '#<ucs_r_offset> = #[5230 + [[#<ucs_index>-1] * 20]]', parent=self))
        self._parsed.append(CodeLine( f'#<array_x_offset> = {hal.get_value("qtpyvcp.column-separation.out")}', parent=self))
        self._parsed.append(CodeLine( f'#<array_y_offset> = {hal.get_value("qtpyvcp.row-separation.out")}', parent=self))
        self._parsed.append(CodeLine( f'#<array_columns> = {hal.get_value("qtpyvcp.tile-columns.out")}', parent=self))
        self._parsed.append(CodeLine( f'#<array_rows> = {hal.get_value("qtpyvcp.tile-rows.out")}', parent=self))
        self._parsed.append(CodeLine( '#<origin_x_offset> = 0.0', parent=self))
        self._parsed.append(CodeLine( '#<origin_y_offset> = 0.0', parent=self))
        self._parsed.append(CodeLine( '#<array_angle> = 0.0', parent=self))
        self._parsed.append(CodeLine( f'#<blk_scale> = {hal.get_value("qtpyvcp.gcode-scale.out")}', parent=self))
        self._parsed.append(CodeLine( f'#<shape_angle> = {hal.get_value("qtpyvcp.gcode-rotation.out")}', parent=self))

        if hal.get_value("qtpyvcp.gcode-mirror.checked"):
            self._parsed.append(CodeLine( '#<shape_mirror> = -1', parent=self))
            self.g2g3_flip = not self.g2g3_flip
        else:
            self._parsed.append(CodeLine( '#<shape_mirror> = 1', parent=self))

        if hal.get_value("qtpyvcp.gcode-flip.checked"):
            self._parsed.append(CodeLine( '#<shape_flip> = -1', parent=self))
            self.g2g3_flip = not self.g2g3_flip
        else:
            self._parsed.append(CodeLine( '#<shape_flip> = 1', parent=self))
        
        self._parsed.append(CodeLine( ';calculations', parent=self))
        self._parsed.append(CodeLine( '#<this_col> = 0', parent=self))
        self._parsed.append(CodeLine( '#<this_row> = 0', parent=self))
        self._parsed.append(CodeLine( '#<array_rot> = [#<array_angle> + #<ucs_r_offset>]', parent=self))
        self._parsed.append(CodeLine( '#<blk_x_offset> = [#<origin_x_offset> + [#<ucs_x_offset> * 1]]', parent=self))
        self._parsed.append(CodeLine( '#<blk_y_offset> = [#<origin_y_offset> + [#<ucs_y_offset> * 1]]', parent=self))
        self._parsed.append(CodeLine( '#<x_sin> = [[#<array_x_offset> * #<blk_scale>] * SIN[#<array_rot>]]', parent=self))
        self._parsed.append(CodeLine( '#<x_cos> = [[#<array_x_offset> * #<blk_scale>] * COS[#<array_rot>]]', parent=self))
        self._parsed.append(CodeLine( '#<y_sin> = [[#<array_y_offset> * #<blk_scale>] * SIN[#<array_rot>]]', parent=self))
        self._parsed.append(CodeLine( '#<y_cos> = [[#<array_y_offset> * #<blk_scale>] * COS[#<array_rot>]]', parent=self))
        self._parsed.append(CodeLine( '', parent=self))

        self._parsed.append(CodeLine( ';main loop', parent=self))
        self._parsed.append(CodeLine( 'o<loop> while [#<this_row> LT #<array_rows>]', parent=self))
        self._parsed.append(CodeLine( '#<shape_x_start> = [[#<this_col> * #<x_cos>] - [#<this_row> * #<y_sin>] + #<blk_x_offset>]', parent=self))
        self._parsed.append(CodeLine( '#<shape_y_start> = [[#<this_row> * #<y_cos>] + [#<this_col> * #<x_sin>] + #<blk_y_offset>]', parent=self))
        self._parsed.append(CodeLine( '#<blk_angle> = [#<shape_angle> + #<array_rot>]', parent=self))
        self._parsed.append(CodeLine( f'G10 L2 P#<ucs_index> X[#<shape_x_start> * {MACHINE_TO_ACTIVE_UNITS}] Y[#<shape_y_start> * {MACHINE_TO_ACTIVE_UNITS}] R#<blk_angle>', parent=self))
        
        # A subroutine does not see the values of the program, so it gets its own.
        self.shape_values = [line.raw for line in self._parsed if line.raw.startswith(
            ('#<blk_scale> =', '#<shape_mirror> =', '#<shape_flip> ='))]

        # setup any global default modal groups that we need to be aware of
        self.set_active_g_modal('G91.1')
        self.set_active_g_modal('G40')
        # start parsing through the loaded file
        for line in self._orig_gcode:
            self._line_num += 1
            self._line = line.strip()
            LOG.debug('Parse: Build gcode line.')
            cline = CodeLine(self._line, parent=self, g2g3flip=self.g2g3_flip)
            # try:
            #     gcode = f'{cline.command[0]}{cline.command[1]}'
            # except Exception as e:
            #     LOG.info(f'Gcode command parse issue: {e}')
            #     gcode = ''
            self.set_active_g_modal(cline.token)
            cline.save_g_modal_group(self.active_g_modal_grps)
            self._parsed.append(cline)

    def flag_full_circles(self):
        """Mark the full circles that are written as two half circles.

        LinuxCNC can stop a fraction of a micron short after a very short move,
        such as the "tiny extension" some post processors add to a cut. When the
        next cut is a full circle, its start is then no longer exactly its end,
        and LinuxCNC can take it for an arc of that fraction: the hole is not cut.
        A half circle does not end near its start, so it is always cut.
        """
        x = y = None
        absolute = arc_relative = xy_plane = blending = True
        for line in self._parsed:
            code = self.code_of(line)
            if not code or code.startswith(('#', '%')):
                continue
            if line.type is Commands.REMOVE or line.is_hole or code.startswith('O'):
                # Other moves take the place of this line, or it can hold any move.
                x = y = None
                continue
            g_codes = re.findall(r"G\s*0*(\d+(?:\.\d+)?)", code)
            for g in g_codes:
                if g in ('90', '91'):
                    absolute = g == '90'
                elif g in ('90.1', '91.1'):
                    arc_relative = g == '91.1'
                elif g in ('17', '18', '19', '17.1', '18.1', '19.1'):
                    xy_plane = g == '17'
                elif g in ('61', '61.1', '64'):
                    # With an exact stop the torch would stop between the halves.
                    blending = g == '64'
            words = {}
            for axis in 'XY':
                if axis in code:
                    number = re.search(axis + r"\s*([-+]?(?:\d+\.?\d*|\.\d+))(?=\s|[A-Z]|$)", code)
                    words[axis] = float(number.group(1)) if number else None
            if (not absolute
                    or any(re.fullmatch(r"28|30|5[3-9](\.\d)?", g) for g in g_codes)
                    or (any(g in ('10', '52', '92') for g in g_codes)
                        and re.search(r"[XYR]", code))):
                # The program position after this line is not known here.
                x = y = None
                continue
            end_x, end_y = words.get('X', x), words.get('Y', y)
            if (line.type is Commands.MOVE_ARC and None not in (x, y)
                    and (end_x, end_y) == (x, y)
                    and (line.params.get('I') or line.params.get('J'))
                    and all(isinstance(line.params.get(p, 0.0), float) for p in 'IJ')
                    and 'P' not in line.params
                    and arc_relative and xy_plane and blending):
                line.circle_start = (x, y)
            x, y = end_x, end_y

    @staticmethod
    def code_of(line):
        """The G-code of a line in upper case, without comments."""
        return line.code.upper()

    def array_loop_end_index(self):
        """The line that the end of the array loop goes in front of.

        None when the program has the ;end post-amble comment of the Monokrom
        post processor, which marks the place. In any other program that is
        before its M2 or M30: nothing after those is run.
        """
        if any(line.type is Commands.COMMENT and line.comment == ';end post-amble'
               for line in self._parsed):
            return None
        # The first O-word is the array loop itself. An M2 or M30 inside a further
        # one, such as an if, is not the end of the program.
        open_blocks = []
        last = None
        for i, line in enumerate(self._parsed):
            code = self.code_of(line)
            if not code:
                continue
            last = i
            o_word = re.match(r"O\s*(<[^>]*>|\d+)\s*([A-Z]+)", code)
            if o_word:
                label, word = o_word.groups()
                if word.startswith('END') or (word == 'WHILE' and (label, 'DO') in open_blocks):
                    if open_blocks:
                        open_blocks.pop()
                elif word in ('SUB', 'IF', 'WHILE', 'DO', 'REPEAT'):
                    open_blocks.append((label, word))
            elif len(open_blocks) == 1 and re.search(r"M\s*0*(?:2|30)(?!\d)", code):
                return i
        if last is not None and self._parsed[last].raw.strip() == '%':
            return last
        return len(self._parsed)

    def array_loop_end(self, marked=True):
        """The G-code that ends the array loop and puts the work offset back.

        *marked* is False for a program without the ;end post-amble comment. Such a
        program can set its own work offset, so that is only put back when the loop
        has moved or turned it.
        """
        # An M2 or M30 would have stopped the torch where this is written.
        loop_end = '' if marked else 'M5 $-1'
        loop_end += """
                    
#<this_col> = [#<this_col> + 1]
o<count> if [#<this_col> EQ #<array_columns>]
    #<this_col> = 0
    #<this_row> = [#<this_row> + 1]
o<count> endif
o<loop> endwhile
"""
        if (marked or hal.get_value("qtpyvcp.tile-columns.out") > 1
                or hal.get_value("qtpyvcp.tile-rows.out") > 1
                or hal.get_value("qtpyvcp.gcode-rotation.out") != 0):
            loop_end += f"""
G10 L2 P#<ucs_index> X[#<ucs_x_offset> * {MACHINE_TO_ACTIVE_UNITS}] Y[#<ucs_y_offset> * {MACHINE_TO_ACTIVE_UNITS}] R#<ucs_r_offset>
                    """
        return loop_end

    def half_circles(self, line):
        """The parameters of the two halves of a full circle."""
        # From the numbers as they are written, so that both halves have
        # exactly the center and the radius of the circle.
        x, y, i, j = (float(line.number_text(value)) for value in
                      (*line.circle_start, line.params.get('I', 0.0), line.params.get('J', 0.0)))
        return ({'X': x + 2 * i, 'Y': y + 2 * j, 'I': i, 'J': j},
                {'X': x, 'Y': y, 'I': -i, 'J': -j})

    def dump_raw(self):
        LOG.debug('Dump raw gcode to stdio')
        for line in self._orig_gcode:
            self.out.write(line)
            self.out.flush()
            

    def dump_parsed(self):
        LOG.debug('Dump parsed gcode to stdio')
        loop_end = self.array_loop_end_index()
        for index, line in enumerate(self._parsed):
            if index == loop_end:
                self.out.write(self.array_loop_end(marked=False) + '\n')
            #print(f'{l.type}\t\t -- {l.command} \
            #    {l.params} {l.comment}')
            # build up line to go to stdout
            if line.is_hole:
                self.out.write('(---- Smart Hole Start ----)\n')
                line.hole_builder.generate_hole_gcode()
                self.out.write('(---- Smart Hole End ----)\n')
                self.out.write('\n')
                continue
            if line.is_pierce:
                self.out.write('(---- Pierce ----)\n')
                line.pierce_builder.generate_pierce_gcode(line)
                continue
            if line.type in [Commands.COMMENT, Commands.MAGIC_MATERIAL]:
                out = line.comment
                if out == ';end post-amble':
                    out += self.array_loop_end()
            elif line.type is Commands.OTHER:
                # Other at the moment means not recognised
                out = "; >>  "+line.raw
            elif line.type in [Commands.PASSTHROUGH, Commands.RAW]:
                out = line.raw if line.output is None else line.output
                if re.fullmatch(r"O(<[^>]*>|\d+)SUB", line.code):
                    out = '\n'.join([out] + self.shape_values)
            elif line.type is Commands.REMOVE:
                # skip line as not to be used
                out = ''
                continue
            elif line.circle_start is not None:
                # The other words, such as a feed, go with the first half.
                others = [line.word_text(p, value) for p, value in line.params.items()
                          if p not in 'XYIJ']
                halves = []
                for half in self.half_circles(line):
                    words = [f'{p}[{value:.6f}*{WORD_FACTORS[p]}]' for p, value in half.items()]
                    halves.append(' '.join([f"{line.command[0]}{line.command[1]}"] + words + others))
                    others = []
                out = '\n'.join(halves)
                out = f'{out} {line.comment}'.strip()
            else:
                try:
                    out = f"{line.command[0]}{line.command[1]}"
                except Exception as e:
                    LOG.info(f'Gcode parse issue: {e}')
                    out = ''
                try:
                    for p in line.params:
                        out += f' {line.word_text(p, line.params[p])}'
                    out += f' {line.comment}'
                    out = out.strip()
                except Exception as e:
                    LOG.info(f'GCode parse issue: {e}')
                    out = ''
            #LOG.debug(f"Dump line >>> {out}")
            self.out.write(out + '\n')
            self.out.flush()
        if loop_end == len(self._parsed):
            self.out.write(self.array_loop_end(marked=False) + '\n')

    def set_ui_hal_cutchart_pin(self):
        if self.active_cutchart is not None and self.active_cutchart != 99999:
            hal.set_p("qtpyvcp.cutchart-id", f"{self.active_cutchart}")
            LOG.debug(f'Set hal cutchart-id pin: {self.active_cutchart}')
        elif self.active_cutchart == 99999:
            # custom material type has been set via magic comment, configure
            # the DB entry and save, then update the cutchard ID pin to activate
            LOG.debug("Process for magic process tool 99999")
            q = PLASMADB.tool_id(99999)
            if q is not None:
                LOG.debug("Magic tool 99999 found. Updating")
                # find the linera system ID
                linear_systems = PLASMADB.linearsystems()
                for lsys in linear_systems:
                    if lsys.name == UNITS:
                        linear_sys_id = lsys.id
                        break
                    else:
                        linear_sys_id = None
                LOG.debug(f"Linear System ID = {linear_sys_id}")
                thicknesses_list = PLASMADB.thicknesses(measureid=linear_sys_id)
                LOG.debug(f"active thickness = {self.active_thickness}")
                for thick in thicknesses_list:
                    LOG.debug(f"thick.name: {thick.name}   thick.thickness: {thick.thickness}")
                    if thick.thickness == self.active_thickness:
                        thickness_id = thick.id
                        thickness_name = thick.name
                        break
                    else:
                        thickness_id = None
                        thickness_name = None
                LOG.debug(f"Thickness ID = {thickness_id}")
                # def updateCut(self, q, **args):
                #     Cutchart.update(self._session, q, \
                #             pierce_height = args['pierce_height'], \
                #             pierce_delay = args['pierce_delay'], \
                #             cut_height = args['cut_height'], 
                #             cut_speed = args['cut_speed'], \
                #             volts = args['volts'], \
                #             kerf_width = args['kerf_width'], \
                #             plunge_rate = args['plunge_rate'], \
                #             puddle_height = args['puddle_height'], \
                #             puddle_delay = args['puddle_delay'], \
                #             amps = args['amps'], \
                #             pressure = args['pressure'], \
                #             pause_at_end = args['pause_at_end'])
                PLASMADB.updateCut(q,
                                   name=f'Auto Material {thickness_name}',
                                   thicknessid=thickness_id,
                                   pierce_height=self.pierce_height,
                                   pierce_delay=self.pierce_delay,
                                   cut_height=self.cut_height,
                                   cut_speed=self.cut_speed,
                                   volts=self.volts,
                                   kerf_width=self.kerf_width,
                                   plunge_rate=self.plunge_rate,
                                   puddle_height=self.puddle_height,
                                   puddle_delay=self.puddle_delay,
                                   amps=self.amps,
                                   pressure=self.pressure,
                                   pause_at_end=self.pause_at_end)
                LOG.debug("Magic tool 99999 Updated.")
            else:
                # query for tool was empty so we need to create the magic
                LOG.debug("ISSUE: The Magic tool 99999 does not exist!")
            
            hal.set_p("qtpyvcp.cutchart-id", "99999")
            LOG.debug('Set hal cutchart-id pin: 99999')
            hal.set_p("qtpyvcp.cutchart-reload", "1")
        else:
            LOG.debug('No active cutchart')


def main():
    global PLASMADB

    try:
        inCode = sys.argv[1]
    except Exception as e:
        # no arg found, probably being run from command line and someone forgot a file
        print(__doc__)
        return

    if len(inCode) == 0 or '-h' == inCode:
        print(__doc__)
        return

    init_logging()
    LOG.debug(f'File to process: {inCode}')
    configure_units(linuxcnc.ini(os.environ['INI_FILE_NAME']))
    init_hal()

    custom_config_yaml_file_name = normalizePath(path='custom_config.yml', base=os.getenv('CONFIG_DIR', '~/'))
    cfg_dic = load_config_files(custom_config_yaml_file_name)
    LOG.debug(f'Log custom config yaml file: {custom_config_yaml_file_name}')
    
    # we assume that things are sqlite unless we find custom_config.yml
    # pointing to different type of DB
    try:
        db_connect_str = cfg_dic['data_plugins']['plasmaprocesses']['kwargs']['connect_string']
        # if no error then we found a db connection string. Use it.
        PLASMADB = PlasmaProcesses(connect_string=db_connect_str)
        LOG.debug(f'Connected to NON SQLite DB: {db_connect_str}')
    except Exception as e:
        # no connect string found OR can't connect so assume sqlite on local machine
        LOG.debug(f'Connection issue to SQL DB: {e}')
        PLASMADB = PlasmaProcesses(db_type='sqlite')
        LOG.debug('Connected to SQLite DB')

    # Start cycling through each line of the file and processing it
    LOG.debug('Build preprocessor object and process gcode')
    p = PreProcessor(inCode)
    if not p.preparsed:
        p.parse()
        LOG.debug('Parsing done.')
    else:
        LOG.debug('File is Preparsed.')

    if not p.preparsed:
        # Holes flag
        try:
            do_holes = hal.get_value('qtpyvcp.plasma-hole-detect-enable.checked')
        except Exception as e:
            LOG.debug(f'Hal pin query issue: {e}')
            do_holes = False
        
        # Pierce only flag
        try:
            do_pierce = hal.get_value('qtpyvcp.plasma-pierce-only-enable.checked')
        except Exception as e:
            LOG.debug(f'Hal pin query issue: {e}')
            do_pierce = False
        
        if do_holes and not do_pierce:
            LOG.debug('Flag holes ...')
            p.flag_holes()
            LOG.debug('... Flag holes done')
        elif do_pierce:
            LOG.debug('Flag piercing ...')
            p.flag_pierce()
            LOG.debug('... Flag piercing done')
    
        # Full circles that are still cut as the program has them
        p.flag_full_circles()

        # Set hal pin on UI for cutchart.id
        LOG.debug('Set UI param data via cutchart pin')
        p.set_ui_hal_cutchart_pin()
        # pass file to stdio
        LOG.debug('Dump parsed file')
        p.dump_parsed()
    else:
        p.dump_raw()
    
    # Close out DB
    PLASMADB.terminate()
    LOG.debug('Plasma DB closed and end.')


if __name__ == '__main__':
    # to run from command line for debug purposes
    # must [1] start up an insitance of monokrom plasma
    # [2] set following env variables from the command line
    # where you plan to run the parse from:
    # export CONFIG_DIR=
    # export INIFILE_NAME=
    #
    # The easy way if using the monokrom sim is to cd to
    # the ~/linuxcnc/configs/sim.monokrom/plasmac/ and perform
    # export CONFIG_DIR=`pwd`
    # export INI_FILE_NAME=`pwd`/xyz.ini
    main()
