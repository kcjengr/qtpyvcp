"""Unit tests for the plasma G-code preprocessor.

The preprocessor is normally invoked by LinuxCNC as a program filter with a live
HAL connection and plasma process database. These tests drive its parser and
rewriting stages directly with injected fakes so they run headless.
"""

import io
from types import SimpleNamespace

import pytest

import qtpyvcp.tools.plasma_gcode_preprocessor as mod


class FakeIni:
    def __init__(self, linear_units='mm', machine='TestMachine'):
        self.values = {
            ('TRAJ', 'LINEAR_UNITS'): linear_units,
            ('PLASMAC', 'MACHINE'): machine,
        }

    def find(self, section, key):
        return self.values.get((section, key))


class FakeHal:
    def __init__(self, **overrides):
        self.values = {
            'qtpyvcp.column-separation.out': 0.0,
            'qtpyvcp.row-separation.out': 0.0,
            'qtpyvcp.tile-columns.out': 1,
            'qtpyvcp.tile-rows.out': 1,
            'qtpyvcp.gcode-scale.out': 1.0,
            'qtpyvcp.gcode-rotation.out': 0.0,
            'qtpyvcp.gcode-mirror.checked': False,
            'qtpyvcp.gcode-flip.checked': False,
            'qtpyvcp.cutchart-id': 0,
            'qtpyvcp.param-kerfwidth.out': 2.0,
            'qtpyvcp.plasma-hole-detect-enable.checked': False,
            'qtpyvcp.plasma-pierce-only-enable.checked': False,
            'qtpyvcp.plasma-hole-thickness-ratio.out': 5,
            'qtpyvcp.plasma-max-hole-size.out': 50.0,
            'qtpyvcp.plasma-leadin-radius.out': 2.0,
            'qtpyvcp.plasma-hole-kerf.out': 0.0,
            'qtpyvcp.plasma-small-hole-detect.checked': False,
            'qtpyvcp.plasma-small-hole-threshold.out': 0.0,
            'qtpyvcp.spot-delay.out': 0.0,
            'qtpyvcp.plasma-use-hidef.checked': False,
            'qtpyvcp.plasma-arc1-percent.out': 100.0,
            'qtpyvcp.plasma-arc2-percent.out': 100.0,
            'qtpyvcp.plasma-arc3-percent.out': 100.0,
            'qtpyvcp.plasma-overburn-percent.out': 100.0,
            'qtpyvcp.plasma-leadin-percent.out': 100.0,
            'qtpyvcp.plasma-overburn-adjustment.out': 0.0,
            'qtpyvcp.plasma-force-straight-leadin.checked': False,
            'qtpyvcp.plasma-is-kerf-compensated.checked': False,
        }
        self.values.update(overrides)
        self.set_calls = []

    def get_value(self, pin_name):
        return self.values.get(pin_name, 0)

    def set_p(self, pin_name, value):
        self.values[pin_name] = value
        self.set_calls.append((pin_name, value))


def _cut_process(tool_number=5, thickness=2.0, machineid=1, thicknessid=2,
                 materialid=3, cut_speed=1200.0, kerf_width=1.5):
    return SimpleNamespace(
        id=tool_number,
        tool_number=tool_number,
        thickness=SimpleNamespace(thickness=thickness, id=thicknessid),
        machineid=machineid,
        thicknessid=thicknessid,
        materialid=materialid,
        cut_speed=cut_speed,
        kerf_width=kerf_width,
    )


class FakeDB:
    def __init__(self):
        self.machines_list = [SimpleNamespace(id=1, name='TestMachine')]
        self.linear_systems = [
            SimpleNamespace(id=1, name='mm'),
            SimpleNamespace(id=2, name='inch'),
        ]
        self.thickness_list = [
            SimpleNamespace(id=7, name='3mm', thickness=3.0),
            SimpleNamespace(id=2, name='2mm', thickness=2.0),
        ]
        self.materials_list = [
            SimpleNamespace(id=4, code='ms'),
            SimpleNamespace(id=5, code='al'),
        ]
        self.tools = {
            5: [_cut_process(5)],
            99999: [_cut_process(99999, thickness=3.0, cut_speed=800.0)],
        }
        self.updated = None

    def machines(self):
        return self.machines_list

    def linearsystems(self):
        return self.linear_systems

    def thicknesses(self, measureid=None):
        return self.thickness_list

    def materials(self):
        return self.materials_list

    def tool_id(self, tool):
        return self.tools.get(tool, [])

    def hidef_holes(self, machineid, materialid, thicknessid):
        return []

    def updateCut(self, q, **kwargs):
        self.updated = (q, kwargs)

    def terminate(self):
        pass


class ParentStub:
    def __init__(self, active_feedrate=None, out=None, err=None):
        self.active_feedrate = active_feedrate
        self.out = out if out is not None else io.StringIO()
        self.err = err if err is not None else io.StringIO()
        self.modal_calls = []

    def set_active_g_modal(self, gcode):
        self.modal_calls.append(gcode)


@pytest.fixture
def configured(monkeypatch):
    """Inject a metric machine, fake HAL and fake process DB for a test."""
    saved = {
        name: getattr(mod, name)
        for name in ('INI', 'UNITS', 'PRECISION', 'UNITS_PER_MM',
                     'MACHINE_TO_ACTIVE_UNITS', 'PLASMADB', 'hal',
                     'DEBUG_COMMENTS')
    }
    fake_hal = FakeHal()
    fake_db = FakeDB()
    mod.configure_units(FakeIni('mm'))
    mod.configure(db=fake_db, hal_module=fake_hal)
    yield mod, fake_hal, fake_db
    for name, value in saved.items():
        setattr(mod, name, value)


def _make_preprocessor(configured, tmp_path, text, linear_units='mm'):
    _, fake_hal, fake_db = configured
    mod.configure_units(FakeIni(linear_units))
    mod.configure(db=fake_db, hal_module=fake_hal)
    src = tmp_path / 'input.ngc'
    src.write_text(text)
    out = io.StringIO()
    err = io.StringIO()
    proc = mod.PreProcessor(str(src), out=out, err=err)
    return proc, out, err


# -- Parsing helpers ---------------------------------------------------------

def test_code_only_strips_comments_spaces_and_line_numbers():
    assert mod.code_only('N10 G01 X10.0 (inline) ; comment') == 'G1X10.0'
    assert mod.code_only('(whole line comment)') == ''
    assert mod.code_only('F#<_hal[plasmac.cut-feed-rate]>') == 'F#<_hal[plasmac.cut-feed-rate]>'
    assert mod.code_only('g41.1 X1') == 'G41.1X1'


def test_read_words_parses_numbers_formulas_and_named_variables():
    assert mod.read_words('G1X[#1+5]Y#<name>') == [
        ('G', '1'), ('X', '[#1+5]'), ('Y', '#<name>')]
    assert mod.read_words('G2X10Y20I[-#1]J#2') == [
        ('G', '2'), ('X', '10'), ('Y', '20'), ('I', '[-#1]'), ('J', '#2')]
    assert mod.read_words('#1=5') is None


def test_parse_move_reads_linear_move_and_feed():
    line = mod.CodeLine('G1 X10 Y20 F100', parent=ParentStub())
    assert line.type is mod.Commands.MOVE_LINEAR
    assert line.command == ('G', 1)
    assert line.token == 'G1'
    assert line.params == {'X': 10.0, 'Y': 20.0, 'F': 100.0}


def test_parse_move_reads_arc_and_skips_plain_z():
    line = mod.CodeLine('G2 X20 Y10 I10 J0 Z5', parent=ParentStub())
    assert line.type is mod.Commands.MOVE_ARC
    assert line.command == ('G', 2)
    assert 'Z' not in line.params
    assert line.params['I'] == 10.0 and line.params['J'] == 0.0


def test_parse_move_keeps_named_variable_z_and_words():
    line = mod.CodeLine('G1 X#<x> Z#<top>', parent=ParentStub())
    assert line.params['X'] == '#<x>'
    assert line.params['Z'] == '#<top>'


def test_own_factor_line_is_passed_through_unchanged(configured, tmp_path):
    text = 'G21 G90\nG1 X[1.0*#<blk_scale>*#<shape_mirror>] Y1\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    assert 'G1 X[1.0*#<blk_scale>*#<shape_mirror>] Y1' in out.getvalue()


# -- Spindle / tool / material parsing --------------------------------------

def test_spindle_on_parses_selector_and_speed_independently():
    line = mod.CodeLine('M3 $1 S2 (scribe start)', parent=ParentStub())
    assert line.type is mod.Commands.SPINDLE_ON
    assert line.command == ('M', 3)
    assert line.params == {'$': 1, 'S': '2'}

    default = mod.CodeLine('M3 S1', parent=ParentStub())
    assert default.params['$'] == 0
    assert default.params['S'] == '1'


def test_spindle_off_handles_selector_and_backup_stop():
    line = mod.CodeLine('M5 $0 (plasma end)', parent=ParentStub())
    assert line.type is mod.Commands.SPINDLE_OFF
    assert line.command == ('M', 5)
    assert line.params == {'$': 0}

    backup = mod.CodeLine('M5 $-1 (backup stop)', parent=ParentStub())
    assert backup.params == {'$': -1}

    bare = mod.CodeLine('M5', parent=ParentStub())
    assert bare.params == {'$': -1}


def test_magic_material_sets_process_fields(configured, tmp_path):
    text = (
        'G21 G90\n'
        '(o=0, kw=2, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, cv=40, '
        'pe=0, mc=ms, na=MyProc, jh=1, jd=0.2)\n'
        'G1 X0 Y0\nM2\n'
    )
    proc, _, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    assert proc.active_cutchart == 99999
    assert proc.pierce_height == 5.0
    assert proc.pierce_delay == 0.5
    assert proc.cut_height == 1.5
    assert proc.cut_speed == 900.0
    assert proc.active_feedrate == 900.0
    assert proc.active_thickness == 3.0
    assert proc.active_thicknessid == 7
    assert proc.active_materialid == 4
    assert proc.process_name == 'MyProc'
    assert proc.kerf_width == 2.0
    assert proc.amps == 80
    assert proc.volts == 40.0


def test_magic_material_nonzero_o_is_passthrough(configured, tmp_path):
    text = 'G21 G90\n(o=1, ph=5, pd=0.5, ch=1.5, fr=900)\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    material_lines = [
        line for line in proc._parsed
        if line.raw.startswith('(o=1')
    ]
    assert len(material_lines) == 1
    assert material_lines[0].type is mod.Commands.PASSTHROUGH
    # The line remains in the output rather than selecting the magic process.
    proc.dump_parsed()
    assert '(o=1, ph=5, pd=0.5, ch=1.5, fr=900)' in out.getvalue()
    assert proc.active_cutchart is None


def test_tool_change_selects_known_process(configured, tmp_path):
    proc, _, _ = _make_preprocessor(configured, tmp_path, 'G21 G90\nT5\nM2\n')
    proc.parse()
    assert proc.active_cutchart == 5
    assert proc.active_feedrate == 1200.0
    assert proc.active_kerf == 1.5
    assert proc.active_thickness == 2.0
    assert proc.active_machineid == 1
    assert proc.active_thicknessid == 2
    assert proc.active_materialid == 3


def test_tool_change_with_m6_is_passthrough_but_selects_process(configured, tmp_path):
    proc, out, _ = _make_preprocessor(configured, tmp_path, 'T5 M6\nM2\n')
    proc.parse()
    assert proc.active_cutchart == 5
    proc.dump_parsed()
    assert 'T5 M6' in out.getvalue()


def test_invalid_tool_change_becomes_error_comment(configured, tmp_path):
    proc, out, _ = _make_preprocessor(configured, tmp_path, 'T99\nM2\n')
    proc.parse()
    assert proc.active_cutchart is None
    proc.dump_parsed()
    assert '; ERROR: Invalid Cutchart ID in Tx. Check CAM Tools: T99' in out.getvalue()


def test_cutter_compensation_is_removed_and_reported(configured, tmp_path):
    proc, out, err = _make_preprocessor(
        configured, tmp_path, 'G21 G90\nG41 X1\nG1 X2 Y0\nM2\n')
    proc.parse()
    proc.dump_parsed()
    assert 'G41' not in out.getvalue()
    assert 'ERROR:CUTTER_COMP:INVALID GCODE FOUND' in err.getvalue()
    assert any('compError' in line.errors for line in proc._parsed)


def test_set_ui_hal_cutchart_pin_uses_active_tool(configured, tmp_path):
    _, fake_hal, _ = configured
    proc, _, _ = _make_preprocessor(configured, tmp_path, 'T5\nM2\n')
    proc.parse()
    proc.set_ui_hal_cutchart_pin()
    assert ('qtpyvcp.cutchart-id', '5') in fake_hal.set_calls


def test_set_ui_hal_cutchart_pin_updates_magic_tool(configured, tmp_path):
    _, fake_hal, fake_db = configured
    text = (
        '(o=0, kw=2, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, cv=40, '
        'pe=0, mc=ms, na=MyProc)\n'
        'M2\n'
    )
    proc, _, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.set_ui_hal_cutchart_pin()
    assert fake_db.updated is not None
    _, kwargs = fake_db.updated
    assert kwargs['name'] == 'Auto Material 3mm'
    assert kwargs['thicknessid'] == 7
    assert kwargs['pierce_height'] == 5.0
    assert ('qtpyvcp.cutchart-id', '99999') in fake_hal.set_calls
    assert ('qtpyvcp.cutchart-reload', '1') in fake_hal.set_calls


# -- Rewriting and loop wrapping --------------------------------------------

def test_dump_parsed_rewrites_coordinates_with_named_factors(configured, tmp_path):
    text = 'G21 G90\nG0 X10 Y20\nG1 X20 Y20 F500\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert 'X[10.000*#<blk_scale>*#<shape_mirror>]' in filtered
    assert 'Y[20.000*#<blk_scale>*#<shape_flip>]' in filtered
    assert 'F500.0' in filtered


def test_mirror_flips_arc_direction_and_header(configured, tmp_path):
    _, fake_hal, _ = configured
    fake_hal.values['qtpyvcp.gcode-mirror.checked'] = True
    text = 'G21 G90\nG2 X10 Y0 I5 J0\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert '#<shape_mirror> = -1' in filtered
    assert 'G3 ' in filtered


def test_full_circle_is_split_into_two_halves(configured, tmp_path):
    text = 'G21 G90\nG0 X0 Y0\nG1 X10 Y0\nG2 X10 Y0 I-10 J0\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.flag_full_circles()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert 'G2 X[-10.000000*#<blk_scale>*#<shape_mirror>]' in filtered
    assert 'G2 X[10.000000*#<blk_scale>*#<shape_mirror>]' in filtered
    # Both halves carry the matching centre offsets.
    assert filtered.count('I[-10.000000*#<blk_scale>*#<shape_mirror>]') >= 1
    assert filtered.count('I[10.000000*#<blk_scale>*#<shape_mirror>]') >= 1


def test_full_circle_not_split_when_arc_centre_is_absolute(configured, tmp_path):
    text = 'G21 G90 G90.1\nG0 X0 Y0\nG1 X10 Y0\nG2 X10 Y0 I0 J0\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.flag_full_circles()
    proc.dump_parsed()
    assert 'G2 X[-10.000' not in out.getvalue()


def test_smart_hole_replaces_g3_circle(configured, tmp_path):
    text = (
        'G21 G90\n'
        'M3 $0 S1\n'
        'G0 X0 Y10\n'
        'G1 X0 Y10\n'
        'G3 X0 Y10 I0 J-10\n'
        'M5 $0\n'
        'M2\n'
    )
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.active_thickness = 2.0
    proc.active_feedrate = 900.0
    proc.flag_holes()
    hole_lines = [line for line in proc._parsed if line.is_hole]
    assert len(hole_lines) == 1
    proc.dump_parsed()
    filtered = out.getvalue()
    assert '(---- Smart Hole Start ----)' in filtered
    assert '(---- Smart Hole End ----)' in filtered


def test_smart_hole_skipped_without_cut_process(configured, tmp_path):
    text = (
        'G21 G90\n'
        'M3 $0 S1\n'
        'G0 X0 Y10\n'
        'G1 X0 Y10\n'
        'G3 X0 Y10 I0 J-10\n'
        'M5 $0\n'
        'M2\n'
    )
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.active_thickness = None
    proc.active_feedrate = None
    proc.flag_holes()
    assert not any(line.is_hole for line in proc._parsed)
    assert any('Smart Hole processing skipped' in line.comment
               for line in proc._parsed)
    proc.dump_parsed()
    assert '(---- Smart Hole Start ----)' not in out.getvalue()


def test_smart_hole_ignores_cw_arc(configured, tmp_path):
    text = (
        'G21 G90\n'
        'M3 $0 S1\n'
        'G0 X0 Y10\n'
        'G1 X0 Y10\n'
        'G2 X0 Y10 I0 J-10\n'
        'M5 $0\n'
        'M2\n'
    )
    proc, _, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.active_thickness = 2.0
    proc.active_feedrate = 900.0
    proc.flag_holes()
    assert not any(line.is_hole for line in proc._parsed)


def test_smart_hole_ignored_in_relative_distance_mode(configured, tmp_path):
    text = (
        'G21 G90\n'
        'G91\n'
        'M3 $0 S1\n'
        'G0 X0 Y10\n'
        'G1 X0 Y0\n'
        'G3 I0 J-10\n'
        'M5 $0\n'
        'G90\n'
        'M2\n'
    )
    proc, _, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.active_thickness = 2.0
    proc.active_feedrate = 900.0
    proc.flag_holes()
    assert not any(line.is_hole for line in proc._parsed)


def test_loop_trailer_restores_wcs_when_tiling(configured, tmp_path):
    _, fake_hal, _ = configured
    fake_hal.values['qtpyvcp.tile-columns.out'] = 2
    text = 'G21 G90\nG0 X1 Y1\nM2\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    filtered = out.getvalue()
    trailer = filtered.split('o<loop> endwhile\n', 1)[1]
    assert 'G10 L2 P#<ucs_index>' in trailer
    assert trailer.index('G10 L2 P#<ucs_index>') < trailer.index('M2')


def test_pierce_mode_replaces_cut_with_wiggle(configured, tmp_path):
    text = (
        'G21 G90\n'
        'M3 $0 S1\n'
        'G1 X1 Y1\n'
        'G0 X2 Y2\n'
        'M5 $0\n'
        'M2\n'
    )
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.flag_pierce()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert '(---- Pierce ----)' in filtered
    assert 'M3 $0\n' in filtered
    assert 'G91\nG1 X0.0001\nG90\n' in filtered
    assert 'G1 X1 Y1' not in filtered


def test_loop_trailer_emitted_at_postamble_marker(configured, tmp_path):
    text = 'G21 G90\nG0 X1 Y1\n;end post-amble\nM30\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert filtered.count('o<loop> endwhile') == 1
    assert filtered.index('o<loop> endwhile') < filtered.index('M30')
    assert 'G10 L2 P#<ucs_index>' in filtered.split(';end post-amble')[1]


def test_loop_trailer_emitted_before_program_end_without_postamble(configured, tmp_path):
    text = 'G21 G90\nG0 X1 Y1\nM30\n'
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    proc.parse()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert filtered.count('o<loop> endwhile') == 1
    assert filtered.index('M5 $-1') < filtered.index('M30')
    assert filtered.index('o<loop> endwhile') < filtered.index('M30')


def test_preparsed_file_is_detected_and_dumped_raw(configured, tmp_path):
    text = (
        '(--------------------------------------------------)\n'
        '(            Plasma G-Code Preprocessor            )\n'
        '(                 00.34                            )\n'
        '(--------------------------------------------------)\n'
        'G21 G90\nM2\n'
    )
    proc, out, _ = _make_preprocessor(configured, tmp_path, text)
    assert proc.preparsed
    proc.dump_raw()
    assert out.getvalue() == text


def test_init_hal_keeps_component_reference(configured, monkeypatch):
    class ComponentHal:
        def __init__(self):
            self.components = []

        def component(self, name):
            component = SimpleNamespace(name=name)
            self.components.append(component)
            return component

    fake = ComponentHal()
    monkeypatch.setattr(mod, 'hal', fake)
    monkeypatch.setattr(mod, '_hal_component', None)
    mod.init_hal()
    assert len(fake.components) == 1
    assert mod._hal_component is fake.components[0]


@pytest.mark.parametrize("linear_units",
                         ["inch", "in", "imperial", "INCH", " Imperial "])
def test_configure_units_switches_to_inch(linear_units):
    mod.configure_units(FakeIni(linear_units))
    try:
        assert mod.UNITS == 'inch'
        assert mod.PRECISION == 6
        assert mod.UNITS_PER_MM == 25.4
        assert mod.MACHINE_TO_ACTIVE_UNITS == '[#<_imperial> + #<_metric> * 25.4]'
    finally:
        mod.configure_units(FakeIni('mm'))


@pytest.mark.parametrize("linear_units",
                         ["mm", "metric", "MM", " Metric ", None])
def test_configure_units_keeps_metric(linear_units):
    mod.configure_units(FakeIni(linear_units))
    try:
        assert mod.UNITS == 'mm'
        assert mod.PRECISION == 4
        assert mod.UNITS_PER_MM == 1
        assert mod.MACHINE_TO_ACTIVE_UNITS == '[#<_metric> + #<_imperial> / 25.4]'
    finally:
        mod.configure_units(FakeIni('mm'))


def test_magic_material_resolves_linear_system_in_inch(configured, tmp_path):
    text = (
        '(o=0, kw=2, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, cv=40, '
        'pe=0, mc=ms, na=MyProc)\n'
        'M2\n'
    )
    proc, _, _ = _make_preprocessor(
        configured, tmp_path, text, linear_units='inch')
    proc.parse()
    assert proc.active_thicknessid == 7
    assert proc.active_materialid == 4


def test_set_ui_hal_cutchart_pin_updates_magic_tool_in_inch(configured, tmp_path):
    _, fake_hal, fake_db = configured
    text = (
        '(o=0, kw=2, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, cv=40, '
        'pe=0, mc=ms, na=MyProc)\n'
        'M2\n'
    )
    proc, _, _ = _make_preprocessor(
        configured, tmp_path, text, linear_units='inch')
    proc.parse()
    proc.set_ui_hal_cutchart_pin()
    assert fake_db.updated is not None
    assert fake_db.updated[1]['thicknessid'] == 7
    assert ('qtpyvcp.cutchart-id', '99999') in fake_hal.set_calls


@pytest.mark.parametrize(
    "unit, unit_code, g10_expr, precision",
    [
        ("mm", "G21", "[#<_metric> + #<_imperial> / 25.4]", 4),
        ("inch", "G20", "[#<_imperial> + #<_metric> * 25.4]", 6),
    ],
    ids=["mm", "inch"],
)
def test_full_file_inch_and_mm(configured, tmp_path, unit, unit_code,
                               g10_expr, precision):
    text = (
        ";begin pre-amble\n"
        f"{unit_code}\n"
        "G40\n"
        "G90\n"
        "M52 P1\n"
        "M65 P2\n"
        "M65 P3\n"
        "M68 E3 Q0\n"
        "G64 P0.025 Q0.025\n"
        ";end pre-amble\n"
        ";\n"
        ";begin material setup\n"
        "(o=0, kw=2, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, cv=40, "
        "pe=0, jh=0, jd=0, na=UnitTest, mc=ms)\n"
        "F#<_hal[plasmac.cut-feed-rate]>\n"
        ";end material setup\n"
        "G0 X0 Y0\n"
        "M3 $0 S1\n"
        "G1 X0 Y10\n"
        "G3 X0 Y10 I0 J-10\n"
        "M5 $0\n"
        ";begin post-amble\n"
        "G40\n"
        "G90\n"
        "M65 P2\n"
        "M65 P3\n"
        "M68 E3 Q0\n"
        "M5 $-1\n"
        "M159 P601 Q0\n"
        ";end post-amble\n"
        "M30\n"
    )
    proc, out, _ = _make_preprocessor(
        configured, tmp_path, text, linear_units=unit)
    proc.parse()
    assert mod.UNITS == unit
    assert mod.PRECISION == precision
    assert proc.active_thicknessid == 7
    assert proc.active_materialid == 4

    proc.flag_full_circles()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert unit_code in filtered
    assert f"X[#<shape_x_start> * {g10_expr}]" in filtered
    assert f"Y[#<shape_y_start> * {g10_expr}]" in filtered
    assert 'o<loop> endwhile' in filtered
    arc_lines = [
        line for line in filtered.splitlines() if line.startswith("G3 ")
    ]
    assert len(arc_lines) == 2


# -- Kerf-compensated DXF programs ------------------------------------------

def _compensated_hole_text(kcomp=1, kw=2):
    line = (
        f'(o=0, kw={kw}, ph=5, pd=0.5, ch=1.5, fr=900, mt=3, ca=80, '
        f'cv=40, pe=0, mc=ms, na=MyProc, jh=1, jd=0.2'
    )
    if kcomp is not None:
        line += f', kcomp={kcomp}'
    line += ')\n'
    return (
        'G21 G90\n'
        + line
        + 'M3 $0 S1\n'
        'G0 X0 Y4\n'
        'G1 X0 Y4\n'
        'G3 X0 Y4 I0 J-4\n'
        'M5 $0\n'
        'M2\n'
    )


def _hole_arc_radii(text):
    import re
    radii = []
    in_hole = False
    for line in text.splitlines():
        if '(Hole...)' in line:
            in_hole = True
            continue
        if not in_hole:
            continue
        if 'Smart Hole End' in line or line.startswith('M5'):
            break
        match = re.match(r'\s*G[23]\s+x(-?[\d.]+)\s+y(-?[\d.]+)', line)
        if match:
            x, y = float(match.group(1)), float(match.group(2))
            radii.append((x * x + y * y) ** 0.5)
    return radii


def test_kcomp_marker_is_authoritative_over_checkbox(configured, tmp_path):
    mod_, fake_hal, _ = configured
    fake_hal.values['qtpyvcp.plasma-is-kerf-compensated.checked'] = False
    proc, _, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text(kcomp=1))
    proc.parse()
    assert proc.program_kerf_compensated is True
    assert proc.is_kerf_compensated() is True

    proc2, _, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text(kcomp=0))
    proc2.parse()
    assert proc2.program_kerf_compensated is False
    assert proc2.is_kerf_compensated() is False

    fake_hal.values['qtpyvcp.plasma-is-kerf-compensated.checked'] = True
    proc3, _, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text(kcomp=None))
    proc3.parse()
    assert proc3.program_kerf_compensated is None
    assert proc3.is_kerf_compensated() is True


def test_compensated_smart_hole_keeps_toolpath_radius(configured, tmp_path):
    proc, out, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text())
    proc.parse()
    proc.flag_holes()
    assert any(line.is_hole for line in proc._parsed if getattr(line, 'command', None) == ('G', 3))
    proc.dump_parsed()
    radii = _hole_arc_radii(out.getvalue())
    assert radii
    assert max(radii) == pytest.approx(4.0, abs=1e-3)
    assert min(radii) == pytest.approx(4.0, abs=1e-3)


def test_compensated_smart_hole_threshold_uses_nominal_diameter(configured, tmp_path):
    mod_, fake_hal, _ = configured
    fake_hal.values['qtpyvcp.plasma-hole-thickness-ratio.out'] = 2  # 2 * 3mm = 6
    fake_hal.values['qtpyvcp.plasma-max-hole-size.out'] = 9
    proc, _, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text())
    proc.parse()
    proc.flag_holes()
    # Toolpath diameter is 8 (<= 9) but nominal diameter is 10, so not a hole.
    assert not any(line.is_hole for line in proc._parsed)

    fake_hal.values['qtpyvcp.plasma-max-hole-size.out'] = 11
    proc2, _, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text())
    proc2.parse()
    proc2.flag_holes()
    assert any(line.is_hole for line in proc2._parsed)


def test_compensated_hole_applies_hole_kerf_target(configured, tmp_path):
    mod_, fake_hal, _ = configured
    fake_hal.values['qtpyvcp.plasma-hole-kerf.out'] = 1.0
    proc, out, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text())
    proc.parse()
    proc.flag_holes()
    proc.dump_parsed()
    radii = _hole_arc_radii(out.getvalue())
    assert radii
    # Nominal radius 5, hole kerf 1 -> target toolpath radius 4.5.
    assert max(radii) == pytest.approx(4.5, abs=1e-3)


def test_compensated_hole_hidef_uses_nominal_lookup_and_hidef_kerf(configured, tmp_path):
    mod_, fake_hal, fake_db = configured
    fake_hal.values['qtpyvcp.plasma-use-hidef.checked'] = True

    def hole(diameter):
        return SimpleNamespace(
            hole_size=diameter,
            leadin_radius=1.5,
            kerf=1.1,
            cut_height=1.0,
            leadin_speed=500.0,
            speed1=800.0,
            speed2=700.0,
            speed3=600.0,
            overburn_speed=500.0,
            overburn_adjust=0.0,
            straight_leadin=False,
            amps=40,
        )

    fake_db.hidef_holes = lambda machineid, materialid, thicknessid: [hole(8), hole(12)]
    proc, out, _ = _make_preprocessor(configured, tmp_path, _compensated_hole_text())
    proc.parse()
    proc.flag_holes()
    proc.dump_parsed()
    filtered = out.getvalue()
    assert '(---- HiDef Hole ----)' in filtered
    radii = _hole_arc_radii(filtered)
    assert radii
    # Nominal radius 5, HiDef kerf 1.1 -> target toolpath radius 4.45.
    assert max(radii) == pytest.approx(4.45, abs=1e-3)
