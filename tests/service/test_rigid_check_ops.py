"""Rigid Body Check as the shell reaches it: the geometry with each
channel's arrow colored by its score, the singular values with the band,
the picked channel's two traces, the score table and what was judged."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_motion_geometry import Layout

from hertzforge import Project
from hertzforge.core.data import TimeHistory
from hertzforge.drawing import theme
from hertzforge.drawing.theme import VIRIDIS
from hertzforge.service import projects, verbs
from hertzforge.service.action_table import action_table
from hertzforge.service.ops_rigid_check import OPERATIONS, PICKED_LONGER
from hertzforge.service.ops_time_compare import UNSCORED
from hertzforge.service.protocol import ProtocolError

from .conftest import wire_views

(OP,) = OPERATIONS


@pytest.fixture(scope='module')
def layout():
    return Layout()


@pytest.fixture(scope='module')
def measured(layout):
    return layout.history()


def project_of(layout, rows, abscissa):
    out = Project()
    out.add('Run', TimeHistory(abscissa, rows, response_dof=list(layout.dofs),
                               ordinate_dim='acceleration', ordinate_unit='m/s**2'))
    out.add('Layout', layout.geometry())
    return out


@pytest.fixture
def project(layout, measured):
    return project_of(layout, np.array(measured.ordinate, dtype=float), measured.abscissa)


@pytest.fixture
def spoiled(layout, measured):
    """Channel 4 a fifth high, channel 8 reversed, channel 1 dead."""
    rows = np.array(measured.ordinate, dtype=float)
    rows[3] *= 1.2
    rows[7] *= -1.0
    rows[0] = 0.0
    return project_of(layout, rows, measured.abscissa)


def run(project, **given):
    values = OP.resolve({'source': 'Run', 'geometry': 'Layout', 'low': 8.0, 'high': 60.0,
                         **given},
                        objects={name: projects.kind_of(obj) for name, obj in project.items()},
                        verbs={name: projects.verbs_of(project, name) for name in project})
    return OP.run(project, values)


def _rows(reading):
    return {row['label']: (row['value'], row['status']) for row in reading['rows']}


def _arrow(stage, dof):
    return stage['arrows']['labels'].index(dof)


def _lengths(stage):
    return np.asarray(stage['arrows']['lengths'])


def test_the_reading_draws_the_scores_on_the_geometry_and_changes_nothing(project, layout,
                                                                          validate):
    journal = list(project.journal)
    views = run(project)
    wire_views(views, validate)
    stage, plot, overlay, table, reading = views
    assert list(project) == ['Run', 'Layout'] and project.journal == journal
    assert [param.name for param in OP.params] == ['source', 'geometry', 'low', 'high', 'color',
                                                   'records', 'station']
    assert OP.commits is None and not OP.edits, 'a reading: nothing to apply'
    # colored by what is not given unless asked otherwise
    assert stage['view'] == 'shape3d' and stage['title'] == 'Run on Layout, colored by Not given [%]'
    arrows = stage['arrows']
    assert arrows['labels'] == layout.dofs and arrows['colors'].shape == (24, 3)
    assert stage['legend']['title'] == 'Not given [%]'
    assert (stage['legend']['low'], stage['legend']['high']) == (0.0, 20.0)
    assert run(project, color='strac')[0]['legend']['high'] == pytest.approx(0.05)
    assert stage['pick']['target'] == 'arrows' and stage['pick']['param'] == 'station'
    assert stage['pick']['values'] == list(range(1, 25))
    assert stage['pick']['params']['station'] == 1
    assert stage['pick']['params']['color'] == 'residual'
    # the picked channel's arrow is the long one
    lengths = _lengths(stage)
    assert lengths[0] == pytest.approx(PICKED_LONGER * lengths[1])
    assert np.allclose(lengths[1:], lengths[1])
    assert plot['title'] == 'Singular values of Run'
    assert [line['name'] for line in plot['series']] == [f'Singular value {k}'
                                                         for k in range(1, 9)]
    assert [line['role'] for line in plot['series']] == ['measured'] * 6 + ['other'] * 2
    (band,) = plot['regions']
    assert (band['x0'], band['x1'], band['label']) == (8.0, 60.0, 'Band')
    assert band['drag']['op'] == OP.id and 'only' not in band['drag']
    # an edge let go is held where the filter settles in a quarter of the 24 s record
    assert band['between']['low'] == pytest.approx(8.0 / (0.25 * (24.0 - 1 / 1024)))
    assert band['between']['high'] == plot['series'][0]['edges'][-1]
    assert overlay['title'].startswith('10X+: TRAC 1.000, sTRAC 1.00')
    # the rigid-body trace follows the measured one, so the shell draws the two in the
    # comparison pair of colors
    assert [(line.get('color'), line.get('follows')) for line in overlay['series']] == [
        (None, None), (None, 0)]
    # drawn over the scored window alone
    for line in overlay['series']:
        assert (line['x'][0], line['x'][-1]) == pytest.approx((1.0, 23.0), abs=2e-3)
    assert table['columns'] == ['Channel', 'DOF', 'TRAC', 'sTRAC', 'Not given [%]', 'Level [%]',
                                'Leverage', 'In the fit', 'Note']
    assert [row[1] for row in table['rows']] == layout.dofs
    assert table['select']['param'] == 'station' and table['select']['column'] == 0
    assert table['select']['current'] == '1'
    said = _rows(reading)
    assert said['Geometry'] == ('Layout', 'info') and said['Band'] == ('8 to 60 Hz', 'info')
    assert said['Scored'][0].endswith('the ends, where the filter settles, are left out')
    assert said['Channels'] == ('24 judged of 24 on Layout', 'info')
    assert said['Rigid motions read'] == ('6 of 6', 'info')
    assert said['Rotation'][1] == 'info'
    assert said['Result'] == (('24 of 24 channels judged move with the others and read what '
                              'they give: TRAC at least 0.9, sTRAC within 0.1 of 1'), 'pass')


def test_an_arrow_clicked_or_a_row_picked_draws_that_channel(project, layout):
    stage = run(project)[0]
    pick = stage['pick']
    at = _arrow(stage, layout.dofs[5])
    # what the shell sends for a click on that arrow: the pick's params and its value
    clicked = run(project, **{**pick['params'], pick['param']: pick['values'][at]})
    stage, _plot, overlay, table, _reading = clicked
    assert overlay['title'].startswith(f'{layout.dofs[5]}: TRAC ')
    assert [line['name'] for line in overlay['series']] == [f'{layout.dofs[5]} Measured',
                                                            f'{layout.dofs[5]} Rigid body']
    lengths = _lengths(stage)
    assert int(np.argmax(lengths)) == at and table['select']['current'] == '6'
    # the traces are the scored window alone: the filter starting up at either end of the
    # record would otherwise set the axis
    start, stop = (float(word) for word in table['title'].split(', ')[-1][:-2].split(' s to '))
    for line in overlay['series']:
        assert (line['x'][0], line['x'][-1]) == pytest.approx((start, stop), abs=2e-3)
    assert 'regions' not in overlay, 'the plot is the scoring window, not marked on it'
    # one past the channels scored draws the first, as the form's default does
    assert run(project, station=99)[2]['title'].startswith('10X+: ')


def test_channels_that_are_off_stand_out_in_color_and_are_said(spoiled, layout, validate):
    views = run(spoiled, color='strac')
    wire_views(views, validate)
    stage, _plot, _overlay, table, reading = views
    colors = stage['arrows']['colors']
    gray = list(UNSCORED)
    worst, right = (list(VIRIDIS[-1]), list(VIRIDIS[0]))
    # the dead channel is gray and picks nothing; the one reading a fifth high and the
    # reversed one are both the bright end, which shows on the dark stage, and the reversed
    # one, 2 away from 1, does not stretch the scale
    assert colors[0].tolist() == gray and stage['pick']['values'][0] == 0
    assert colors[3].tolist() == worst and colors[7].tolist() == worst
    assert stage['legend']['title'] == 'sTRAC away from 1'
    assert (stage['legend']['low'], stage['legend']['high']) == pytest.approx((0.0, 0.2),
                                                                             abs=0.01)
    middle = np.array([colors[k] for k in range(24) if k not in (0, 3, 7)], dtype=float)
    assert np.abs(middle - np.asarray(right, dtype=float)).max() < 40, \
        'the channels that read right are the dark end of the scale'
    assert stage['note'].startswith('23 of 24 channels judged, colored by sTRAC away from 1: '
                                    '0 purple, 0.2 yellow, the worst')
    assert 'a reversed channel is drawn yellow' in stage['note']
    assert [row[1] for row in table['rows']] == layout.dofs[1:], 'the table is of what was scored'
    assert table['rows'][2][7:] == ['no', 'reads 1.20 times what the others give']
    said = _rows(reading)
    assert said['Channels'] == ('23 judged of 24 on Layout', 'warn')
    assert said['Result'] == (('21 of 23 channels judged move with the others and read what '
                              'they give'), 'warn')
    assert said[layout.dofs[3]] == ('reads 1.20 times what the others give', 'warn')
    assert said[layout.dofs[7]] == ('reversed', 'warn')
    assert said[layout.dofs[0]] == ('not scored: does not move in the band', 'info')


def test_color_by_trac_and_by_what_is_not_given(spoiled, project):
    trac = run(spoiled, color='trac')[0]
    assert trac['title'] == 'Run on Layout, colored by TRAC'
    # the scale runs from 1, which reads right, to 0, the bright end
    assert (trac['legend']['title'], trac['legend']['low'], trac['legend']['high']) == (
        'TRAC', 1.0, 0.0)
    # TRAC is blind to a gain and a sign: every channel judged is at the dark end
    colors = np.asarray(trac['arrows']['colors'][1:], dtype=float)
    assert np.abs(colors - np.asarray(VIRIDIS[0], dtype=float)).max() <= 8
    given, _plot, _overlay, scores, _reading = run(spoiled)
    assert given['legend']['title'] == 'Not given [%]' and given['legend']['low'] == 0.0
    # the reversed channel's is twice the channel: it is drawn at the bright end and does not
    # stretch the scale, which runs to twice the share said, so the channel reading a fifth
    # high, a sixth of it not given, is bright too and the ones that read right are dark
    assert given['legend']['high'] == 20.0
    colors = given['arrows']['colors']
    assert colors[7].tolist() == list(VIRIDIS[-1])
    share = float(scores['rows'][2][4])
    assert 15.0 < share < 18.0
    # the share as the table rounds it, to a unit or two of the color
    expected = theme.viridis_rgb(np.array([share / 20.0]))[0].astype(float)
    assert np.abs(colors[3].astype(float) - expected).max() <= 2
    right = np.array([colors[k] for k in range(24) if k not in (0, 3, 7)], dtype=float)
    assert np.abs(right - np.asarray(VIRIDIS[0], float)).max() < 120
    assert np.abs(right.mean(axis=0) - np.asarray(VIRIDIS[0], float)).max() < 60
    # with none over a tenth, the scale is to twice that
    assert run(project, color='residual')[0]['legend']['high'] == 20.0
    assert given['arrows']['colors'][0].tolist() == list(UNSCORED)
    assert given['pick']['params']['color'] == 'residual'


def test_a_test_that_hardly_turns_the_structure_says_so_where_it_is_read(layout, validate):
    table_test = layout.table_test(0)
    project = project_of(layout, np.array(table_test.ordinate, dtype=float), table_test.abscissa)
    views = run(project)
    wire_views(views, validate)
    stage, _plot, _overlay, _table, reading = views
    said = _rows(reading)
    assert said['Rotation'][1] == 'warn'
    assert said['Rotation'][0].endswith('what a sensor\'s position is checked by')
    faint = [dof for dof in layout.dofs
             if str(said.get(dof, ('', ''))[0]).startswith('not judged: the rigid motion gives it ')]
    assert faint, 'a channel across the only axis shaken is not judged'
    assert all(stage['arrows']['colors'][_arrow(stage, dof)].tolist() == list(UNSCORED)
               for dof in faint), 'one not judged is gray, whatever its scores'
    notes = [row['value'] for row in reading['rows'] if row['status'] == 'warn']
    assert any(str(note).startswith('The structure hardly turns in the band') for note in notes)


def test_the_band_opens_chosen_and_its_upper_edge_is_dragged(project, layout):
    views = run(project, low=0.0, high=0.0)
    _stage, plot, _overlay, _table, reading = views
    (band,) = plot['regions']
    chosen = project.rigid_body_check('Run', 'Layout').bands
    # the rule's band starts at the record's first lines, where a lower edge cannot settle:
    # it is read as a low-pass, drawn from the lowest band, and only its top is dragged
    assert band['label'] == 'Band, chosen' and band['drag']['only'] == 'high'
    assert band['x0'] == chosen.bands[0] and band['x1'] == pytest.approx(chosen.band[1])
    said = _rows(reading)
    assert said['Band'][0] == (
        f'below {chosen.band[1]:g} Hz, chosen: the lowest band six rigid motions stand clear. '
        f'Its lower edge, {chosen.band[0]:.3g} Hz, would not settle in the record, so it is '
        'read as a low-pass')
    assert said['Result'][1] == 'pass'
    # the top let go at 40 Hz is the band read, still a low-pass
    dragged = run(project, low=0.0, high=40.0)
    (band,) = dragged[1]['regions']
    assert (band['label'], band['x1'], band['drag']['only']) == ('Band', 40.0, 'high')
    assert _rows(dragged[-1])['Band'] == ('below 40 Hz', 'info')
    high_pass = run(project, low=20.0, high=0.0)[1]['regions'][0]
    assert high_pass['drag']['only'] == 'low' and high_pass['x1'] == chosen.bands[-1]


def test_the_linked_geometry_is_the_one_checked(project, layout):
    project.link('Run', 'Layout')
    reading = run(project, geometry='', low=0.0, high=60.0)[-1]
    said = _rows(reading)
    assert said['Geometry'] == ('Layout', 'info') and said['Band'] == ('below 60 Hz', 'info')


def test_what_the_core_refuses_is_refused_with_its_words(project, layout, measured):
    with pytest.raises(ProtocolError, match='takes 80 s to settle at each end'):
        run(project, low=0.1, high=60.0)
    lone = Project()
    lone.add('Run', TimeHistory(measured.abscissa, np.asarray(measured.ordinate),
                                response_dof=list(layout.dofs), ordinate_dim='acceleration',
                                ordinate_unit='m/s**2'))
    values = OP.resolve({'source': 'Run', 'low': 8.0, 'high': 60.0},
                        objects={'Run': 'time_history'},
                        verbs={'Run': projects.verbs_of(lone, 'Run')})
    with pytest.raises(ProtocolError, match='Run is on no geometry'):
        OP.run(lone, values)


def test_it_is_offered_for_a_history_of_translations(project):
    assert 'rigid_body_check' in projects.verbs_of(project, 'Run')
    assert 'rigid_body_check' not in projects.verbs_of(project, 'Layout')
    assert verbs.VERBS['project.rigid_body_check'] == 'Rigid Check'
    assert 'signals' in verbs.MODULES['project.rigid_body_check']
    row = _offered(project, ['Run'], {'Run': [0, 1, 2]})[OP.id]
    assert row['ready'] and row['verb'] == 'Rigid Check'
    assert row['live'] and row['shows'], 'drawn as it opens, with no Apply'
    assert row['fill'] == {'source': 'Run', 'records': '1-3'} and row['omit'] == ['records']
    # a geometry picked beside the history is the one checked
    both = _offered(project, ['Run', 'Layout'])[OP.id]
    assert both['ready'] and both['fill'] == {'source': 'Run', 'geometry': 'Layout',
                                              'records': ''}


def _offered(project, names, records=None):
    return {row['id']: row for column in action_table(project, names, records or {})['columns']
            for row in column['rows']}
