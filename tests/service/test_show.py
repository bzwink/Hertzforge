"""What a selection in the tree shows (`project.show`), by the table of readings: one
object by its kind, and the pairs that
mean something together."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hertzforge.core.data import Frf, Psd, Specification, TimeHistory, channel_quantities
from hertzforge.core.shapes import ShapeSet
from hertzforge.service import frames, projects, show
from hertzforge.service.protocol import ProtocolError

from .conftest import wire_views
from .test_server import _session

PLATE = Path(__file__).resolve().parents[2] / 'testdata' / 'plate'


@pytest.fixture(scope='module')
def plate():
    state, _ = projects.import_file(None, {'path': str(PLATE / 'modal.nc4')})
    projects.import_file(state, {'path': str(PLATE / 'modal_spectra.nc4')})
    projects.import_file(state, {'path': str(PLATE / 'geometry.unv'),
                                 'units': {'length_unit': 'mm'}})
    return state


def named(state, kind):
    return next(name for name, obj in state.project.items() if projects.kind_of(obj) == kind)


def shown(state, *objects, records=None, part=None, validate=None, prefs=None):
    out = projects.show(state, {'objects': list(objects), 'records': records or {}, 'part': part,
                                **({'prefs': prefs} if prefs else {})})
    if validate:
        # the views carry arrays until they go on the wire; check them as the shell gets them
        wire_views(out['views'], validate)
        validate({**out, 'views': []}, 'shown')
    return out


def test_one_object_shows_by_its_kind(plate, validate):
    geometry, frf, table = named(plate, 'geometry'), named(plate, 'frf'), named(plate, 'channel_table')
    assert [v['view'] for v in shown(plate, geometry, validate=validate)['views']] == ['shape3d']
    whole = shown(plate, frf, validate=validate)
    assert [v['view'] for v in whole['views']] == ['waterfall'] and whole['note'] == ''
    # records picked keep the stage while 3D is chosen, and are curves when Flat is
    # (Brandon, 2026-11-14)
    picked = shown(plate, frf, records={frf: [0, 1, 2, 5]}, validate=validate)
    assert [v['view'] for v in picked['views']] == ['waterfall']
    assert len(picked['views'][0]['records']) == 4, 'the records picked, on the stage'
    flat = shown(plate, frf, records={frf: [0, 1, 2, 5]}, prefs={'flat': True}, validate=validate)
    assert [v['view'] for v in flat['views']] == ['spectrum']
    assert len(flat['views'][0]['series']) == 4, 'the records picked, as curves'
    assert shown(plate, table, validate=validate)['views'][0]['view'] == 'table'


def test_a_time_history_on_a_geometry_plays_back(plate, validate):
    geometry, history = named(plate, 'geometry'), named(plate, 'time_history')
    out = shown(plate, geometry, history, validate=validate)
    stage, plot = out['views']
    assert stage['view'] == 'shape3d' and stage['modes'] == [] and stage['link'] == 'time'
    assert stage['motion']['values'].shape[0] == len(plot['series'])
    assert stage['motion']['quantity'] == 'Acceleration' and stage['motion']['peak'] > 0
    assert 'another quantity' in out['note'], 'the force channels are not played'
    # the same pair the other way round, and with records picked
    assert shown(plate, history, geometry)['views'][0]['view'] == 'shape3d'
    one = shown(plate, geometry, history, records={history: [0]})
    assert len(one['views'][1]['series']) == 1


def test_an_frf_on_a_geometry_is_its_operating_shape_at_the_loudest_line(plate, validate):
    geometry, frf = named(plate, 'geometry'), named(plate, 'frf')
    out = shown(plate, frf, geometry, validate=validate)
    stage, curves = out['views']
    assert stage['view'] == 'shape3d' and len(stage['modes']) == 1
    mode = stage['modes'][0]
    assert mode['label'].startswith('ODS at') and 'shape_imag' in mode
    assert mode['frequency_hz'] > 0 and np.abs(mode['shape']).max() > 0
    assert curves['view'] == 'spectrum'
    # the fullest deflection is at phase zero: the real part is the larger one
    real, imag = np.asarray(mode['shape']), np.asarray(mode['shape_imag'])
    assert np.abs(real).max() > np.abs(imag).max()
    # sent at the FRFs' own values at that line, which the view scales to draw: the DOF that
    # moves most reaches the largest FRF there
    data = plate.project[frf]
    line = int(np.argmin(np.abs(np.asarray(data.abscissa) - mode['frequency_hz'])))
    loudest = np.abs(np.asarray(data.ordinate)[:, line]).max()
    assert np.hypot(real, imag).max() == pytest.approx(loudest, rel=1e-4)
    assert stage['true_shape'] == {'unit': '(m/s²)/N', 'label': 'Acceleration'}


def test_a_shape_set_shows_on_its_geometry_or_as_its_table_and_mac(plate, validate):
    project = plate.project
    geometry = project[named(plate, 'geometry')]
    dofs = [f'{int(n)}Z+' for n in geometry.node_id[:6]]
    shapes = ShapeSet(frequency=[10.0, 20.0], damping=[0.01, 0.01],
                      shape_matrix=np.ones((2, 6)), coordinate=dofs)
    project.add('Modes', shapes)
    try:
        out = shown(plate, 'Modes', validate=validate)
        assert [v['view'] for v in out['views']] == ['shape3d'], 'on the active geometry'
        both = shown(plate, 'Modes', named(plate, 'geometry'), records={'Modes': [1]})
        assert [v['view'] for v in both['views']] == ['shape3d']
        project.add('Modes 2', shapes)
        mac = shown(plate, 'Modes', 'Modes 2', validate=validate)
        assert mac['views'][0]['view'] == 'matrix'
    finally:
        project.remove('Modes 2')
        project.remove('Modes')


def test_a_shape_set_with_no_geometry_shows_its_table_or_its_own_mac(validate):
    from hertzforge.project import Project

    project = Project()
    project.add('Modes', ShapeSet(frequency=[10.0, 20.0], damping=[0.01, 0.01],
                                  shape_matrix=np.eye(2), coordinate=['1Z+', '2Z+']))
    state = projects.OpenProject(project=project)
    out = shown(state, 'Modes', validate=validate)
    assert [v['view'] for v in out['views']] == ['table']
    mac = shown(state, 'Modes', prefs={'shape_view': 'mac'}, validate=validate)
    assert [v['view'] for v in mac['views']] == ['matrix']
    alone = shown(state, 'Modes', prefs={'shape_view': 'animate'}, validate=validate)
    assert [v['view'] for v in alone['views']] == ['table'], 'nothing to animate on'


def test_a_measurement_beside_its_requirement_is_the_comparison(validate):
    from hertzforge.project import Project

    project = Project()
    f = np.linspace(20, 2000, 100)
    psd = Psd(abscissa=f, ordinate=np.full((2, 100), 0.01), response_dof=['1Z+', '2Z+'],
              ordinate_unit=['g**2/Hz'] * 2)
    spec = Specification(abscissa=f, ordinate=np.full((2, 100), 0.01),
                         response_dof=['1Z+', '2Z+'], ordinate_unit=['g**2/Hz'] * 2)
    project.add('Measured', psd)
    project.add('Spec', spec)
    project.add('Other', Psd(abscissa=f, ordinate=np.full((2, 100), 0.02),
                             response_dof=['1Z+', '2Z+'], ordinate_unit=['g**2/Hz'] * 2))
    state = projects.OpenProject(project=project)
    out = shown(state, 'Spec', 'Measured', validate=validate)
    assert out['views'][0]['view'] == 'spectrum' and 'Spec' in out['title']
    two = shown(state, 'Measured', 'Other', validate=validate)
    assert [v['view'] for v in two['views']] == ['spectrum'], 'two PSDs overlaid'
    alone = shown(state, 'Spec', validate=validate)
    assert alone['views'][0]['view'] == 'waterfall'


def test_a_pair_with_no_joint_reading_shows_each_on_its_own(plate, validate):
    frf, table = named(plate, 'frf'), named(plate, 'channel_table')
    out = shown(plate, frf, table, validate=validate)
    assert [v['view'] for v in out['views']] == ['waterfall', 'table']
    assert 'each object on its own' in out['note']
    three = shown(plate, frf, table, named(plate, 'geometry'), validate=validate)
    assert len(three['views']) == 3


def test_a_part_of_a_geometry_is_drawn_alone_or_is_noted(plate, validate):
    """No table under a part's plot: its table is its Edit (Brandon, 2026-11-13)."""
    geometry = named(plate, 'geometry')
    out = shown(plate, geometry, part={'kind': 'family', 'id': 'quads'}, validate=validate)
    assert [v['view'] for v in out['views']] == ['shape3d']
    out = shown(plate, geometry, part={'kind': 'mates', 'id': 0}, validate=validate)
    assert out['views'][0]['view'] == 'shape3d' and 'mates 0' in out['note']


def test_what_cannot_be_shown_is_refused_or_said(plate):
    with pytest.raises(ProtocolError, match='no object named'):
        shown(plate, 'nope')
    with pytest.raises(ProtocolError, match='needs "objects"'):
        projects.show(plate, {'objects': []})
    with pytest.raises(ProtocolError, match='"records"'):
        projects.show(plate, {'objects': [named(plate, 'frf')], 'records': {'x': [-1]}})
    with pytest.raises(ProtocolError, match='none is open'):
        projects.show(None, {'objects': ['x']})


def test_record_runs_read_as_the_shell_numbers_them():
    from hertzforge.service.parsing import parse_picks, picks_text

    assert picks_text([0, 1, 2, 6]) == '1-3, 7'
    assert picks_text([4]) == '5'
    assert picks_text([2, 0, 1]) == '1-3'
    assert picks_text([0, 2, 3, 4, 7, 8]) == '1, 3-5, 8-9'
    # a repeat is named once, as `parse_picks` reads it back
    assert picks_text([3, 3, 4, 4]) == '4-5'
    assert parse_picks(picks_text([6, 0, 1, 1, 2]), 9, 'record') == [0, 1, 2, 6]


def test_every_list_of_picks_is_written_by_the_one_formatter():
    from hertzforge.service import action_table, actions, ops_modal_plan, parsing

    for module in (show, ops_modal_plan, action_table):
        assert module.picks_text is parsing.picks_text
    for module in (show, ops_modal_plan, actions):
        assert not hasattr(module, '_runs'), f'{module.__name__}._runs is back'


def test_time_data_on_a_geometry_that_shares_no_node_says_so(validate):

    state, (geometry,) = projects.import_file(None, {'path': str(PLATE / 'geometry.unv'),
                                                    'units': {'length_unit': 'mm'}})
    project = state.project
    project.add('Stray', TimeHistory(abscissa=np.linspace(0, 1, 16), ordinate=np.zeros((1, 16)),
                                     response_dof=['999999Z+'], ordinate_unit=['m/s**2']))
    out = shown(state, geometry, 'Stray', validate=validate)
    assert out['views'] == [] or out['views'][0]['view'] == 'shape3d'
    assert 'lands on' in out['note'] or 'each object on its own' in out['note']
    frf = Frf(abscissa=np.linspace(1, 100, 8), ordinate=np.ones((1, 8), dtype=complex) * 1j,
              response_dof=['999999Z+'], reference_dof=['1Z+'], ordinate_unit=['m/s**2/N'])
    project.add('Stray FRF', frf)
    out = shown(state, geometry, 'Stray FRF')
    assert 'lands on' in out['note'] or 'each object on its own' in out['note']


def test_the_server_sends_the_selections_views_with_their_arrays():
    import asyncio

    async def check(client, socket):
        await socket.recv()        # hello
        await socket.send(frames.encode_text({'type': 'request', 'id': 7, 'method': 'project.import',
                                              'params': {'path': str(PLATE / 'geometry.unv'),
                                                         'units': {'length_unit': 'mm'}}}))
        while True:
            imported = frames.decode(await socket.recv())
            if imported.get('id') == 7:
                break
        (geometry,) = [o['name'] for o in imported['result']['project']['objects']]
        answer = await client.call('project.show', {'objects': [geometry]})
        (view,) = answer['result']['views']
        assert view['view'] == 'shape3d' and len(view['nodes']) > 0, 'the mesh came through'
        assert answer['result']['title'] == geometry

    asyncio.run(_session(check))


def test_two_geometries_are_one_scene_and_a_report_says_where_it_opens(plate, validate):
    project = plate.project
    first = named(plate, 'geometry')
    projects.import_file(plate, {'path': str(PLATE / 'geometry.unv'),
                                 'units': {'length_unit': 'mm'}})
    second = next(n for n, o in project.items() if projects.kind_of(o) == 'geometry' and n != first)
    try:
        out = shown(plate, first, second, validate=validate)
        (scene,) = out['views']
        assert scene['view'] == 'shape3d' and scene['title'] == f'{second} over {first}'
        assert len(scene['nodes']) == len(project[first].node_id) + len(project[second].node_id)
        assert out['note'] == ''
    finally:
        project.remove(second)
    from hertzforge.core.report import Report

    project.add('Report', Report(title='Plate survey'))
    try:
        out = shown(plate, 'Report', validate=validate)
        assert out['views'][0]['view'] == 'reading'
        assert any(r['value'] == 'the Report workspace' for r in out['views'][0]['rows'])
    finally:
        project.remove('Report')


def test_the_bar_reads_data_flat_in_decades_and_by_component(plate, validate):
    frf, history = named(plate, 'frf'), named(plate, 'time_history')
    stage = shown(plate, frf, validate=validate)
    assert stage['views'][0]['view'] == 'waterfall'
    def data_offers(out):
        return {k: out['offers'][k] for k in ('flat', 'complex', 'projection')}

    assert data_offers(stage) == {'flat': True, 'complex': True, 'projection': False}
    assert 'frequency' not in stage['offers'], 'a frequency axis is chosen on the plot (Brandon, 2026-11-14)'
    flat = shown(plate, frf, prefs={'flat': True}, validate=validate)
    (plot,) = flat['views']
    assert plot['view'] == 'spectrum' and len(plot['series']) == plate.project[frf].num_records
    assert plot['x']['scale'] != 'log'
    with pytest.raises(ProtocolError, match='"prefs"'):
        projects.show(plate, {'objects': [frf], 'prefs': {'log_frequency': True}})
    phase = shown(plate, frf, prefs={'flat': True, 'component': 'phase'})
    assert 'phase' in phase['views'][0]['y']['label'].lower() or phase['views'][0]['y']['unit'] in ('°', 'deg', 'rad')
    time = shown(plate, history, validate=validate)
    assert data_offers(time) == {'flat': True, 'complex': False, 'projection': False}
    assert data_offers(shown(plate, named(plate, 'geometry'))) == {'flat': False, 'complex': False,
                                                                  'projection': False}
    with pytest.raises(ProtocolError, match='"prefs"'):
        projects.show(plate, {'objects': [frf], 'prefs': {'stage': True}})
    with pytest.raises(ProtocolError, match='component'):
        projects.show(plate, {'objects': [frf], 'prefs': {'component': 'abs'}})


def test_a_geometrys_views_carry_the_drawn_nodes_ids(plate, validate):
    geometry, frf, history = named(plate, 'geometry'), named(plate, 'frf'), named(plate, 'time_history')
    project = plate.project
    for objects in ((geometry,), (geometry, frf), (geometry, history)):
        (stage, *_rest) = shown(plate, *objects, validate=validate)['views']
        ids = stage['node_ids']
        assert ids.dtype == np.uint32 and len(ids) == len(stage['nodes'])
        assert set(ids.tolist()) <= {int(n) for n in project[geometry].node_id}


def test_several_data_objects_of_one_type_share_a_stage(plate, validate):
    project = plate.project
    history = named(plate, 'time_history')
    (twin,) = project.duplicate(history)
    try:
        out = shown(plate, history, twin, validate=validate)
        (stage,) = out['views']
        assert stage['view'] == 'waterfall' and '2 objects on one stage' in out['note']
        alone = shown(plate, history)['views'][0]
        assert len(stage['records']) == 2 * len(alone['records'])
        assert stage['title'] == f'{history} + {twin}'
        flat = shown(plate, history, twin, prefs={'flat': True}, validate=validate)
        assert flat['views'][0]['view'] == 'spectrum'
        assert len(flat['views'][0]['series']) == len(stage['records'])
    finally:
        project.remove(twin)
    others = [n for n, o in project.items() if projects.kind_of(o) == 'time_history' and n != history]
    # on other sample times, still one abscissa quantity: drawn together, each on its own times
    apart = shown(plate, history, others[0], validate=validate)
    (stage,) = apart['views']
    assert stage['title'] == f'{history} + {others[0]}'
    # one quantity, as each draws alone; the force records are left out and said to be
    count = sum(len(shown(plate, name)['views'][0]['records']) for name in (history, others[0]))
    assert len(stage['records']) == count, apart['note']
    assert 'records of another quantity left out' in apart['note']
    assert stage['records'][0].startswith(f'{history}: ')
    assert stage['records'][-1].startswith(f'{others[0]}: ')
    mixed = shown(plate, history, named(plate, 'frf'), validate=validate)
    assert len(mixed['views']) == 2, 'not one type: each alone'


def test_a_coherence_opens_on_the_map(plate, validate):
    out = shown(plate, named(plate, 'multiple_coherence'), validate=validate)
    assert out['views'][0]['view'] == 'waterfall' and out['views'][0]['facing'] == 'top'
    assert 'facing' not in shown(plate, named(plate, 'frf'))['views'][0]


def test_a_cpsd_on_a_geometry_is_its_principal_shape_or_one_reference_column(plate, validate):
    project = plate.project
    geometry, history = named(plate, 'geometry'), named(plate, 'time_history')
    cpsd = project.compute_cpsds(history)
    try:
        data = project[cpsd]
        assert data.reference_dof is not None
        out = shown(plate, geometry, cpsd, validate=validate)
        stage = out['views'][0]
        assert stage['modes'][0]['label'].startswith('Principal') and stage['cursor'] == 'frequency'
        assert out['views'][1]['link'] == 'frequency'
        # one reference channel's column: the DOF and its quantity, as the grid's columns are
        reference = data.reference_dof[0]
        column = [i for i in range(data.num_records) if data.reference_dof[i] == reference
                  and channel_quantities(data.known_dim(i))[1] == 'force']
        assert len(column) > 2
        picked = shown(plate, geometry, cpsd, records={cpsd: column}, validate=validate)
        assert picked['views'][0]['modes'][0]['label'].startswith('ODS')
        assert f'relative to reference {reference}' in picked['note']
    finally:
        project.remove(cpsd)


def test_a_psd_envelope_leaves_out_a_cross_record_listed_first(plate, validate):
    """A PSD whose cross-spectral block is incomplete has no principal shape and
    falls back to its envelope. A cross record listed first at a DOF must not take
    the place of that DOF's autospectrum (`deform.envelope_records`)."""
    project = plate.project
    geometry = named(plate, 'geometry')
    dofs = [f'{int(n)}Z+' for n in project[geometry].node_id[:3]]
    rows = np.ones((4, 50), dtype=complex)
    rows[0] = 9.0
    project.add('Partial', Psd(np.linspace(1.0, 100.0, 50), rows,
                               response_dof=[dofs[0], dofs[0], dofs[1], dofs[2]],
                               reference_dof=[dofs[1], dofs[0], dofs[1], dofs[2]],
                               ordinate_dim=['acceleration**2/frequency'] * 4))
    try:
        out = shown(plate, geometry, 'Partial', validate=validate)
        mode = out['views'][0]['modes'][0]
        assert mode['label'].startswith('Envelope')
        moved = np.abs(np.asarray(mode['shape'])).max(axis=1)
        assert np.allclose(moved[moved > 0], 1.0), 'three equal autospectra, equal motion'
        assert 'true_shape' not in out['views'][0], 'an envelope has no one true scale'
        assert '1 cross records are not part of an envelope' in out['note']
    finally:
        project.remove('Partial')


def test_the_stage_reads_at_the_line_the_cursor_asks_for(plate, validate):
    geometry, frf = named(plate, 'geometry'), named(plate, 'frf')
    loudest = shown(plate, geometry, frf, validate=validate)['views'][0]['modes'][0]['frequency_hz']
    asked = shown(plate, geometry, frf, prefs={'line': 500.3}, validate=validate)
    at = asked['views'][0]['modes'][0]['frequency_hz']
    assert at == pytest.approx(500.0, abs=1.0) and at != loudest
    assert asked['views'][0]['modes'][0]['label'] == f'ODS at {at:.4g} Hz'
    with pytest.raises(ProtocolError, match='"line"'):
        projects.show(plate, {'objects': [frf, geometry], 'prefs': {'line': 'peak'}})


def _two_sets(project):
    geometry = project[next(n for n, o in project.items() if projects.kind_of(o) == 'geometry')]
    dofs = [f'{int(n)}Z+' for n in geometry.node_id[:6]]
    rng = np.random.default_rng(3)
    project.add('Set A', ShapeSet(frequency=[10.0, 20.0, 30.0], damping=[0.01] * 3,
                                  shape_matrix=rng.normal(size=(3, 6)), coordinate=dofs))
    project.add('Set B', ShapeSet(frequency=[11.0, 21.0], damping=[0.01] * 2,
                                  shape_matrix=rng.normal(size=(2, 6)), coordinate=dofs))


def test_two_shape_sets_show_their_mac_and_the_pair_it_selects(plate, validate):
    project = plate.project
    geometry = named(plate, 'geometry')
    _two_sets(project)
    try:
        out = shown(plate, 'Set A', 'Set B', validate=validate)
        matrix, stage = out['views']
        assert matrix['view'] == 'matrix' and matrix['selects'] == 'shape3d'
        assert matrix['values'].shape == (3, 2) and 'matched' not in matrix
        assert stage['view'] == 'shape3d' and len(stage['overlays']) == 2
        assert out['offers']['projection'] is False, 'one geometry: nothing to project'
        three = shown(plate, geometry, 'Set A', 'Set B', validate=validate)
        assert [v['view'] for v in three['views']] == ['matrix', 'shape3d']
        assert three['views'][0]['rows']['label'] == 'Set A'
        # the matches kept so far ride on the matrix
        from hertzforge.service.ops_tables import OPERATIONS
        add = next(op for op in OPERATIONS if op.id == 'project.add_matches')
        (table,) = add.run(project, {'first': 'Set A', 'second': 'Set B', 'pairs': '1,1; 3,2'})
        assert len(table['rows']) == 2
        (table,) = add.run(project, {'first': 'Set A', 'second': 'Set B', 'pairs': '2,2'})
        assert len(table['rows']) == 3, 'added to the same object'
        marked = shown(plate, 'Set A', 'Set B', validate=validate)
        assert marked['views'][0]['matched'] == [[0, 0], [1, 1], [2, 1]], 'by row, as the object keeps them'
        assert '3 pairs matched in' in marked['note']
        with pytest.raises(ProtocolError, match='no square 4,1'):
            add.run(project, {'first': 'Set A', 'second': 'Set B', 'pairs': '4,1'})
        with pytest.raises(ProtocolError, match='not a pair'):
            add.run(project, {'first': 'Set A', 'second': 'Set B', 'pairs': 'x'})
        with pytest.raises(ProtocolError, match='"projection"'):
            projects.show(plate, {'objects': ['Set A', 'Set B'], 'prefs': {'projection': 'yes'}})
    finally:
        for name in [n for n, o in project.items() if projects.kind_of(o) == 'matched_modes']:
            project.remove(name)
        project.remove('Set B')
        project.remove('Set A')


def test_a_matched_modes_object_draws_its_pairs_overlaid_beside_its_table(plate, validate):
    """Each second-set mode over its first-set mode, stepped together, with the table of pairs
    (Brandon, 2026-11-14)."""
    project = plate.project
    _two_sets(project)
    try:
        from hertzforge.service.ops_tables import OPERATIONS
        add = next(op for op in OPERATIONS if op.id == 'project.add_matches')
        add.run(project, {'first': 'Set A', 'second': 'Set B', 'pairs': '1,1; 3,2'})
        name = named(plate, 'matched_modes')
        out = shown(plate, name, validate=validate)
        stage, table = out['views']
        assert stage['view'] == 'shape3d' and stage['paired'] is True
        assert table['view'] == 'table' and len(table['rows']) == 2
        assert [m['index'] for m in stage['modes']] == [1, 3], 'the first set\'s mode of each pair'
        assert [m['index'] for m in stage['overlays']] == [1, 2], 'its match in the second'
        assert stage['overlays'][0]['label'] == 'Set B mode 1'
        assert stage['overlay_phase'].shape == (2, 2)
        # a pair picked in the tree is the one drawn and listed (Brandon, 2026-11-14)
        one = shown(plate, name, records={name: [1]}, validate=validate)
        stage, table = one['views']
        assert [m['index'] for m in stage['modes']] == [3]
        assert [m['index'] for m in stage['overlays']] == [2]
        assert len(table['rows']) == 1 and one['note'] == 'pair 2 picked'
    finally:
        for gone in [n for n, o in project.items() if projects.kind_of(o) == 'matched_modes']:
            project.remove(gone)
        project.remove('Set B')
        project.remove('Set A')


def test_a_lone_shape_set_has_four_views_one_at_a_time(plate, validate):
    project = plate.project
    geometry = project[named(plate, 'geometry')]
    dofs = [f'{int(n)}Z+' for n in geometry.node_id[:6]]
    project.add('Lone', ShapeSet(frequency=[10.0, 20.0], damping=[0.01, 0.01],
                                 shape_matrix=np.arange(12.0).reshape(2, 6), coordinate=dofs))
    try:
        out = shown(plate, 'Lone', validate=validate)
        assert [v['view'] for v in out['views']] == ['shape3d'], 'the animation, by default'
        assert out['offers']['shapes'] is True and out['offers']['values_dofs'] == ['all']
        listed = shown(plate, 'Lone', prefs={'shape_view': 'table'}, validate=validate)
        assert [v['view'] for v in listed['views']] == ['table']
        mac = shown(plate, 'Lone', prefs={'shape_view': 'mac'}, validate=validate)
        assert [v['view'] for v in mac['views']] == ['shape3d', 'matrix'], 'with what its squares animate'
        assert mac['views'][1]['selects'] == 'shape3d' and 'overlays' in mac['views'][0]
        values = shown(plate, 'Lone', prefs={'shape_view': 'values'}, validate=validate)
        assert [v['view'] for v in values['views']] == ['table']
        table = values['views'][0]
        assert table['title'] == 'Lone, shapes' and table['columns'] == ['DOF', 'M1', 'M2']
        assert len(table['rows']) == 6
        response = shown(plate, 'Lone', prefs={'shape_view': 'values', 'values_form': 'response'})
        assert response['views'][-1]['title'] == 'Lone, response transformation'
        assert len(response['views'][-1]['rows']) == 2, 'a row per mode'
        chosen = shown(plate, 'Lone', prefs={'shape_view': 'values', 'values_dofs': 'control'})
        assert 'shape values:' in chosen['note'] and 'channel table' in chosen['note']
        with pytest.raises(ProtocolError, match='"values_form"'):
            projects.show(plate, {'objects': ['Lone'], 'prefs': {'values_form': 'inverse'}})
        with pytest.raises(ProtocolError, match='"shape_view"'):
            projects.show(plate, {'objects': ['Lone'], 'prefs': {'shape_view': 'waterfall'}})
    finally:
        project.remove('Lone')


def test_an_frf_beside_a_shape_set_shows_its_resynthesis(plate, validate):
    project = plate.project
    frf = project[named(plate, 'frf')]
    dofs = list(dict.fromkeys(frf.response_dof))[:5]
    rng = np.random.default_rng(5)
    project.add('Fit', ShapeSet(frequency=[300.0, 900.0], damping=[0.02, 0.02],
                                shape_matrix=rng.normal(size=(2, len(dofs))), coordinate=dofs))
    try:
        out = shown(plate, named(plate, 'frf'), 'Fit', prefs={'flat': True}, validate=validate)
        (plot,) = out['views']
        assert plot['view'] == 'spectrum' and 'resynthesized' in plot['title']
        followers = [s for s in plot['series'] if 'follows' in s]
        assert followers and all(s['name'].endswith(', synthesized') for s in followers)
        assert all(0 <= s['follows'] < len(plot['series']) - len(followers) for s in followers)
        # the measurements set the range; a synthesis with no rigid-body modes is clipped to it
        assert all(s['autoscale'] is False for s in followers)
        assert all('autoscale' not in s for s in plot['series'] if 'follows' not in s)
        assert 'resynthesized from 2 modes' in out['note']
        one = shown(plate, named(plate, 'frf'), 'Fit', records={'Fit': [0]})
        assert 'from 1 mode' in one['note']
    finally:
        project.remove('Fit')


def test_resynthesis_on_the_stage_puts_each_synthesis_at_its_records_station(plate, validate):
    # the bar's 3D is the stage, not the flat plot under another name: one station a record,
    # the measurement colored by level and its synthesis in the reference gray at its depth,
    # and a record at a DOF the set has no shape for alone at its station
    project = plate.project
    name = named(plate, 'frf')
    frf = project[name]
    references = set(frf.reference_dof)
    alone = next(r for r in range(int(frf.num_records))
                 if frf.response_dof[r] not in references
                 and frf.response_dof[r] not in frf.response_dof[:3])
    picked = [0, 1, 2, alone]
    covered = list(dict.fromkeys([*(frf.response_dof[r] for r in picked[:3]), *references]))
    assert frf.response_dof[alone] not in covered
    rng = np.random.default_rng(11)
    project.add('Fit', ShapeSet(frequency=[300.0, 900.0], damping=[0.02, 0.02],
                                shape_matrix=rng.normal(size=(2, len(covered))),
                                coordinate=covered))
    try:
        out = shown(plate, name, 'Fit', records={name: picked}, validate=validate)
        (stage,) = out['views']
        assert stage['view'] == 'waterfall' and 'resynthesized' in stage['title']
        labels = [frf.record_label(r) for r in picked]
        assert stage['stations'] == labels
        assert stage['roles'] == ['reference', 'measured'] * 3 + ['measured']
        assert stage['depths'] == [0, 0, 1, 1, 2, 2, 3]
        assert stage['autoscale'] == [False, True] * 3 + [True], \
            'the measurements alone set the stage\'s level range'

        assert stage['records'] == [part for label in labels[:3]
                                    for part in (f'{label}, synthesized', label)] + [labels[3]]
        assert out['note'] == ('3 of 4 records resynthesized from 2 modes; '
                               'the others are at a DOF Fit has no shape for')
        flat = shown(plate, name, 'Fit', records={name: picked}, prefs={'flat': True})
        assert [view['view'] for view in flat['views']] == ['spectrum']
        assert flat['note'] == out['note']
        assert out['offers']['flat'] is True, 'the bar offers 3D and 2D, and both are drawn'
    finally:
        project.remove('Fit')


def test_an_frf_picked_whole_resynthesizes_every_record(plate):
    # an FRF picked whole stands for all of it: every record is drawn with its synthesis, not
    # the first eight, and a record at a DOF with no shape is named as left out
    project = plate.project
    name = named(plate, 'frf')
    frf = project[name]
    count = int(frf.num_records)
    assert count > 8
    dofs = list(dict.fromkeys([*frf.response_dof, *frf.reference_dof]))
    rng = np.random.default_rng(7)
    project.add('Every', ShapeSet(frequency=[300.0, 900.0], damping=[0.02, 0.02],
                                  shape_matrix=rng.normal(size=(2, len(dofs))), coordinate=dofs))
    try:
        out = shown(plate, name, 'Every', prefs={'flat': True})
        series = out['views'][0]['series']
        followers = [s for s in series if 'follows' in s]
        assert len(series) - len(followers) == count and len(followers) == count
        assert out['note'] == f'{count} of {count} records resynthesized from 2 modes'
        picked = shown(plate, name, 'Every', records={name: [0, count - 1]},
                       prefs={'flat': True})
        assert len(picked['views'][0]['series']) == 4, 'records picked are drawn alone'
        stage = shown(plate, name, 'Every')
        assert len(stage['views'][0]['stations']) == count, 'every record a station'
        assert stage['note'] == out['note']
    finally:
        project.remove('Every')
    covered = [d for d in dofs if d != frf.response_dof[count - 1]]
    project.add('Some', ShapeSet(frequency=[300.0], damping=[0.02],
                                 shape_matrix=rng.normal(size=(1, len(covered))),
                                 coordinate=covered))
    try:
        kept = sum(frf.response_dof[r] in covered and frf.reference_dof[r] in covered
                   for r in range(count))
        assert 0 < kept < count
        note = shown(plate, name, 'Some', prefs={'flat': True})['note']
        assert note.startswith(f'{kept} of {count} records resynthesized from 1 mode;')
        assert 'the others are at a DOF Some has no shape for' in note
    finally:
        project.remove('Some')


def test_a_channel_table_on_a_geometry_is_the_geometry_with_arrows_by_role(plate, validate):
    project = plate.project
    geometry, table = named(plate, 'geometry'), named(plate, 'channel_table')
    both = shown(plate, geometry, table, prefs={'sensors': False}, validate=validate)
    (stage,) = both['views']
    assert stage['view'] == 'shape3d', 'the stage alone, no table beside it'
    assert len(stage['nodes']) == project[geometry].num_nodes
    offers = both['offers']
    assert offers['arrows'] is False, 'always drawn, so nothing to switch'
    assert offers['arrow_roles'] == project[table].choices()
    everything = len(stage['arrows']['axes'])
    assert everything > 0 and f'{everything} DOF arrows' in both['note']
    for role in offers['arrow_roles'][1:]:
        some = shown(plate, table, geometry, prefs={'sensors': False, 'arrow_role': role},
                     validate=validate)
        count = len(some['views'][0]['arrows']['axes'])
        assert 0 < count <= len(project[table].chosen(role)) and count < everything
    with pytest.raises(ProtocolError, match='arrow_role'):
        shown(plate, geometry, table, prefs={'arrow_role': 'loud'})


def test_a_histories_live_forms_are_averaging_truncation_and_the_readings_it_draws(plate):
    # Averaging and Truncation store each change as it is made; Wavelet, Shocks and Rigid
    # Check change nothing and are drawn as they open
    history = named(plate, 'time_history')
    table = projects.actions(plate, {'objects': [history]})['table']
    rows = [row for column in table['columns'] for row in column['rows']]
    live = {row['id'] for row in rows if row.get('live')}
    assert live == {'project.set_averaging', 'project.set_truncation', 'project.wavelet',
                    'project.shocks', 'project.rigid_body_check'}
    assert {row['id'] for row in rows if row.get('shows')} == {
        'project.wavelet', 'project.shocks', 'project.rigid_body_check'}


def test_a_coherence_reads_as_a_map_on_the_flat_plot(plate, validate):
    """A coherence alone offers the map; on the flat plot with the map chosen it is a heatmap
    with a row per record (the picked ones, or every one) and every line, on 0 to 1, as the
    report's coherence figure reads (Brandon, 2026-11-29)."""
    from hertzforge.core.data import MultipleCoherence

    project = plate.project
    lines = np.arange(0.0, 200.5, 0.5)
    gamma = np.vstack([np.linspace(0.0, 1.0, lines.size),
                       np.full(lines.size, 0.5), np.full(lines.size, 0.9)])
    gamma[1, 3] = 1.02          # estimation scatter above one
    gamma[2, 7] = np.nan
    project.add('Coherence', MultipleCoherence(lines, gamma, response_dof=['1X+', '2Y+', '3Z+']))
    try:
        curves = shown(plate, 'Coherence', prefs={'flat': True}, validate=validate)
        assert curves['offers']['coherence_map'] is True
        assert [view['view'] for view in curves['views']] == ['spectrum'], 'curves by default'
        mapped = shown(plate, 'Coherence', prefs={'flat': True, 'coherence_reading': 'map'},
                       validate=validate)
        (view,) = mapped['views']
        assert view['view'] == 'heatmap' and view['row_bands'] == []
        assert view['rows'] == {'label': 'Channel',
                                'ticks': [project['Coherence'].record_label(i) for i in range(3)]}
        assert view['value'] == {'label': 'Coherence', 'unit': None}
        assert view['x']['label'] == 'Frequency' and view['x']['unit'] == 'Hz'
        assert view['x']['scale'] == curves['views'][0]['x']['scale'], 'opens as its curves do'
        assert np.array_equal(view['x_values'], lines), 'every line, not thinned'
        assert view['edges'].dtype == np.float64 and view['edges'].size == lines.size + 1
        assert (view['edges'][0], view['edges'][1], view['edges'][-1]) == (-0.25, 0.25, 200.25), \
            'midway between lines, the outer edges mirrored'
        assert view['values'].shape == (3, lines.size) and view['values'].dtype == np.float32
        assert view['values'][1, 3] == 1.0, 'held to the top of the scale'
        assert np.isnan(view['values'][2, 7]), 'left blank'
        picked = shown(plate, 'Coherence', records={'Coherence': [2, 0]},
                       prefs={'flat': True, 'coherence_reading': 'map'}, validate=validate)
        assert picked['views'][0]['rows']['ticks'] == [
            project['Coherence'].record_label(i) for i in (0, 2)]
        # the stage is still the stage, and anything else offers no map
        stage = shown(plate, 'Coherence', prefs={'coherence_reading': 'map'})
        assert stage['views'][0]['view'] == 'waterfall'
        frf = named(plate, 'frf')
        assert shown(plate, frf, prefs={'flat': True, 'coherence_reading': 'map'}
                     )['views'][0]['view'] == 'spectrum'
        assert shown(plate, frf)['offers']['coherence_map'] is False
        with pytest.raises(ProtocolError, match='"coherence_reading" is curves or map'):
            shown(plate, 'Coherence', prefs={'coherence_reading': 'grid'})
    finally:
        project.remove('Coherence')


def test_a_coherence_map_is_sent_the_edges_of_its_own_bins(plate, validate):
    """The coherence map's bins are the service's (`views.drawn_edges`): a banded coherence is
    drawn across its own proportional bands, not midway between their centers, and a single line,
    which has no bin, comes without edges."""
    from hertzforge.core.data import MultipleCoherence

    project = plate.project
    bands = np.array([89.1, 112.2, 141.3, 177.8])
    centers, widths = np.sqrt(bands[:-1] * bands[1:]), np.diff(bands)
    project.add('Banded', MultipleCoherence(centers, np.full((1, 3), 0.8), response_dof=['1X+'],
                                            bandwidth=widths))
    project.add('One', MultipleCoherence(np.array([50.0]), np.array([[0.7]]),
                                         response_dof=['1X+']))
    try:
        prefs = {'flat': True, 'coherence_reading': 'map'}
        (view,) = shown(plate, 'Banded', prefs=prefs, validate=validate)['views']
        assert np.allclose(view['edges'], bands), 'the bands as they were written'
        (one,) = shown(plate, 'One', prefs=prefs, validate=validate)['views']
        assert one['view'] == 'heatmap' and 'edges' not in one
    finally:
        project.remove('Banded')
        project.remove('One')


def test_the_averaging_form_draws_its_frames_on_the_history(plate, validate):
    project = plate.project
    history = named(plate, 'time_history')
    rate = project[history].sample_rate
    plain = shown(plate, history, validate=validate)
    assert 'regions' not in plain['views'][0], 'nothing drawn while the form is closed'
    draft = {'frame_length': 2048, 'overlap': 0.75, 'window': 'hann', 'frames': 5, 'start': 0.25}
    for flat, kind in ((False, 'waterfall'), (True, 'spectrum')):
        out = shown(plate, history, prefs={'averaging': draft, 'flat': flat}, validate=validate)
        (view,) = out['views']
        assert view['view'] == kind
        *frames, span = view['regions']
        assert [r['kind'] for r in frames] == ['frame'] * 5 and span['kind'] == 'span'
        # at three quarters overlap four frames are up at once, each on a row of its own
        assert [r['level'] for r in frames] == [0, 1, 2, 3, 0] and frames[0]['rows'] == 4
        assert frames[1]['x0'] - frames[0]['x0'] == pytest.approx(512 / rate)
        assert span['x0'] == frames[0]['x0'] and span['x1'] == frames[-1]['x1']
        assert span['drag']['op'] == 'project.drag_averaging' and span['drag']['high'] == 'stop'
        assert f'5 frames of {2048 / rate:g} s, lines {rate / 2048:.4g} Hz apart' in out['note']
    # what was typed is drawn, not stored
    held = project[history].averaging
    assert held is None or (held.frame_length, held.frames) != (2048, 5)
    many = shown(plate, history, prefs={'averaging': {'frame_length': 2048, 'frames': 10 ** 6}})
    assert 'fit from' in many['note']
    bad = shown(plate, history, prefs={'averaging': {'overlap': 2.0}})
    assert 'averaging not drawn' in bad['note'] and 'regions' not in bad['views'][0]
    with pytest.raises(ProtocolError, match='"averaging"'):
        shown(plate, history, prefs={'averaging': {'span': [0, 1]}})
def test_channels_picked_in_a_table_are_the_only_arrows_on_its_geometry(plate, validate):
    project = plate.project
    geometry, table = named(plate, 'geometry'), named(plate, 'channel_table')
    dofs = project[table].dof_strings()
    whole = shown(plate, geometry, table, prefs={'sensors': False}, validate=validate)
    drawn = whole['views'][0]['arrows']
    assert drawn['labels'] == [dof for dof in dofs if dof in drawn['labels']], 'in table order'
    assert len(drawn['labels']) == len(drawn['axes']) == len(drawn['inward'])
    assert drawn['inward'].dtype == np.uint8
    rows = [project[table].chosen('reference')[0], project[table].chosen('response')[0]]
    some = shown(plate, table, geometry, records={table: rows},
                 prefs={'sensors': False, 'arrow_role': 'response'}, validate=validate)
    picked = some['views'][0]['arrows']
    assert picked['labels'] == [dofs[i] for i in sorted(rows)], 'the picked ones, whatever the role'
    assert sorted(picked['inward'].tolist()) == [0, 1], 'the reference points in'
    assert '2 DOF arrows (2 channels picked)' in some['note']
    assert some['offers']['arrow_roles'] == [], 'the pick is the choice'
    assert len(some['views']) == 1


def test_the_truncation_form_draws_its_span_on_the_history(plate, validate):
    project = plate.project
    history = named(plate, 'time_history')
    held = project[history]
    first, last = float(held.abscissa[0]), float(held.abscissa[-1])
    total = len(held.abscissa)
    for flat, kind in ((False, 'waterfall'), (True, 'spectrum')):
        # the form as it opens on a history with no span: the whole record, to drag in from
        whole = shown(plate, history, prefs={'truncation': {}, 'flat': flat}, validate=validate)
        (view,) = whole['views']
        (span,) = view['regions']
        assert view['view'] == kind and (span['kind'], span['x0'], span['x1']) == ('span', first, last)
        assert whole['note'].startswith(f'the whole record, {first:g} to {last:g} s')
        out = shown(plate, history, prefs={'truncation': {'start': 0.5, 'stop': 1.5}, 'flat': flat},
                    validate=validate)
        (view,) = out['views']
        before, after, span = view['regions']
        assert [(r['kind'], r['x0'], r['x1']) for r in (before, after, span)] == [
            ('cut', first, 0.5), ('cut', 1.5, last), ('span', 0.5, 1.5)]
        assert span['drag']['op'] == 'project.set_truncation'
        assert span['drag']['params'] == {'source': history, 'record': 1, 'dragged': True}
        assert (span['drag']['low'], span['drag']['high']) == ('start', 'stop')
        assert span['within'] == {'low': first, 'high': last}
        kept = round(held.sample_rate) + 1
        assert out['note'] == (f'keeping 0.5 to 1.5 s: 1 s of {last - first:g} s, '
                               f'{kept:,} of {total:,} samples')
    # what was typed is drawn, not stored
    assert held.truncation is None
    # one field typed: the other is the record's end, or the span the history holds
    assert [r['x0'] for r in shown(plate, history, prefs={'truncation': {'start': 2.0}})
            ['views'][0]['regions']] == [first, 2.0]
    from hertzforge.core.truncate import Truncation
    held.truncation = Truncation(1.0, 3.0)
    try:
        regions = shown(plate, history, prefs={'truncation': {'start': 2.0}})['views'][0]['regions']
        assert [(r['x0'], r['x1']) for r in regions] == [(first, 2.0), (3.0, last), (2.0, 3.0)]
        # a span that cannot be: said, and nothing drawn
        backward = shown(plate, history, prefs={'truncation': {'start': 5.0}})
        assert 'truncation not drawn' in backward['note'] and 'runs forward' in backward['note']
        assert 'regions' not in backward['views'][0]
        outside = shown(plate, history, prefs={'truncation': {'stop': last + 1.0}})
        assert 'truncation not drawn' in outside['note'] and 'not inside it' in outside['note']
        assert 'regions' not in outside['views'][0]
    finally:
        held.truncation = None
    # closed, the form draws nothing
    assert 'regions' not in shown(plate, history)['views'][0]
    for bad in ({'span': [0, 1]}, {'start': 'early'}, {'start': True}, [0.5, 1.5]):
        with pytest.raises(ProtocolError, match='"truncation"'):
            shown(plate, history, prefs={'truncation': bad})


def test_the_span_alone_is_asked_for_without_the_plot(plate, validate):
    history, geometry = named(plate, 'time_history'), named(plate, 'geometry')
    draft = {'start': 0.5, 'stop': 1.5}
    drawn = projects.truncation(plate, {'name': history, 'truncation': draft})
    validate(drawn, 'truncationDrawn')
    whole = shown(plate, history, prefs={'truncation': draft})
    assert drawn['regions'] == whole['views'][0]['regions'], 'as the whole view draws them'
    assert drawn['note'] == whole['note']
    # with nothing typed, the whole record
    (span,) = projects.truncation(plate, {'name': history})['regions']
    assert span['kind'] == 'span' and span['x0'] == float(plate.project[history].abscissa[0])
    refused = projects.truncation(plate, {'name': history, 'truncation': {'start': 9e9}})
    assert refused['regions'] == [] and 'truncation not drawn' in refused['note']
    with pytest.raises(ProtocolError, match='not a time history'):
        projects.truncation(plate, {'name': geometry})
    with pytest.raises(ProtocolError, match='"truncation" holds start and stop'):
        projects.truncation(plate, {'name': history, 'truncation': {'span': 1}})


def test_the_frames_alone_are_asked_for_without_the_plot(plate, validate):
    history, geometry = named(plate, 'time_history'), named(plate, 'geometry')
    draft = {'frame_length': 2048, 'overlap': 0.5, 'window': 'hann', 'frames': 3, 'start': 0.25}
    drawn = projects.averaging(plate, {'name': history, 'averaging': draft})
    validate(drawn, 'averagingDrawn')
    whole = shown(plate, history, prefs={'averaging': draft})
    assert drawn['regions'] == whole['views'][0]['regions'], 'as the whole view draws them'
    assert drawn['note'] == whole['note']
    refused = projects.averaging(plate, {'name': history, 'averaging': {'overlap': 2.0}})
    assert refused['regions'] == [] and 'averaging not drawn' in refused['note']
    with pytest.raises(ProtocolError, match='not a time history'):
        projects.averaging(plate, {'name': geometry})
    with pytest.raises(ProtocolError, match='"averaging" holds'):
        projects.averaging(plate, {'name': history, 'averaging': {'span': 1}})


def test_dof_arrows_and_sensors_mark_every_stage(plate, validate):
    project = plate.project
    geometry, history = named(plate, 'geometry'), named(plate, 'time_history')
    plain = shown(plate, geometry, history, validate=validate)
    assert plain['offers']['arrows'] is True and plain['offers']['sensors'] is False
    assert 'arrows' not in plain['views'][0]
    marked = shown(plate, geometry, history, prefs={'arrows': True}, validate=validate)
    stage = marked['views'][0]
    assert stage['view'] == 'shape3d' and stage['arrows']['tails'].shape[1] == 3
    assert stage['arrows']['axes'].dtype == np.uint8 and len(stage['arrows']['axes']) > 0
    assert set(stage['arrows']['axes'].tolist()) <= {0, 1, 2} and stage['arrows']['length'] > 0
    assert 'DOF arrows' in marked['note']
    roles = marked['offers']['arrow_roles']
    assert roles[0] == 'all' and 'reference' in roles
    some = shown(plate, geometry, history, prefs={'arrows': True, 'arrow_role': 'reference'},
                 validate=validate)
    assert 0 < len(some['views'][0]['arrows']['axes']) < len(stage['arrows']['axes'])
    assert '(references)' in some['note']
    table_name = next(n for n, o in project.items() if projects.kind_of(o) == 'channel_table')
    table = project[table_name]
    was = table['model'][0]
    table.set_cell('model', 0, 'generic')
    try:
        offered = shown(plate, geometry, history)
        assert offered['offers']['sensors'] is True
        with_sensors = shown(plate, geometry, history, prefs={'sensors': True, 'arrows': False},
                             validate=validate)
        assert '1 sensors' in with_sensors['note'] and 'arrows' not in with_sensors['views'][0]
        stage = with_sensors['views'][0]
        bodies = stage['bodies']
        assert bodies['triangles'].dtype == np.uint32 and len(bodies['triangles']) > 0
        # each point follows the drawn node its sensor sits on
        sensor = project.sensors(table_name)[0][0]
        follow = set(bodies['follow'].tolist())
        assert len(follow) == 1 and int(stage['node_ids'][follow.pop()]) == sensor.node
    finally:
        table.set_cell('model', 0, was)


def test_picked_modes_limit_every_view_of_a_lone_shape_set(plate, validate):
    """Modes picked in the tree are what the panes show: the animation
    steps through them, the table lists them, the auto-MAC is theirs and
    the values keep their columns, each still numbered as the set numbers
    it (Brandon, 2026-11-05)."""
    project = plate.project
    geometry = project[named(plate, 'geometry')]
    dofs = [f'{int(n)}Z+' for n in geometry.node_id[:6]]
    project.add('Three', ShapeSet(frequency=[10.0, 20.0, 30.0], damping=[0.01, 0.02, 0.03],
                                  shape_matrix=np.arange(18.0).reshape(3, 6), coordinate=dofs))
    try:
        picks = {'Three': [2, 0]}
        (stage,) = shown(plate, 'Three', records=picks, validate=validate)['views']
        assert [m['index'] for m in stage['modes']] == [1, 3]
        (table,) = shown(plate, 'Three', records=picks, prefs={'shape_view': 'table'},
                         validate=validate)['views']
        assert [row[0] for row in table['rows']] == ['1', '3']
        assert table['edit']['rows'] == [1, 3], 'an edit of the second shown row is mode 3'
        stage, matrix = shown(plate, 'Three', records=picks, prefs={'shape_view': 'mac'},
                              validate=validate)['views']
        assert [o['index'] for o in stage['overlays']] == [1, 3], 'the MAC picks a pair to overlay'
        assert matrix['selects'] == 'shape3d'
        (values,) = shown(plate, 'Three', records=picks, prefs={'shape_view': 'values'},
                          validate=validate)['views']
        assert matrix['values'].shape == (2, 2)
        assert matrix['rows']['ticks'] == ['10.0 Hz', '30.0 Hz']
        assert values['columns'] == ['DOF', 'M1', 'M3']
        assert '2 modes picked' in shown(plate, 'Three', records=picks)['note']
        one = shown(plate, 'Three', records={'Three': [1]}, prefs={'shape_view': 'mac'},
                    validate=validate)
        assert [m['index'] for m in one['views'][0]['modes']] == [2]
        assert one['views'][1]['values'].shape == (1, 1)
        every = shown(plate, 'Three', prefs={'shape_view': 'mac'}, validate=validate)
        assert len(every['views'][0]['modes']) == 3 and every['views'][1]['values'].shape == (3, 3)
    finally:
        project.remove('Three')


def test_a_finite_element_set_offers_no_dof_arrows(plate, validate):
    """A measured set's few DOFs are worth marking; a mesh's hundreds of
    thousands are not (`ARROW_DOF_LIMIT`)."""
    from hertzforge.service import show
    from hertzforge.service.show import ARROW_DOF_LIMIT

    project = plate.project
    geometry = project[named(plate, 'geometry')]
    few = [f'{int(n)}Z+' for n in geometry.node_id[:6]]
    n = ARROW_DOF_LIMIT + 1
    project.add('Few', ShapeSet(frequency=[10.0], damping=[0.01],
                                shape_matrix=np.ones((1, 6)), coordinate=few))
    project.add('Dense', ShapeSet(frequency=[10.0], damping=[0.01], shape_matrix=np.ones((1, n)),
                                  coordinate=[f'{k + 1}X+' for k in range(n)]))
    try:
        # the plate's channel table would mark its own channels; a set with no table marks its DOFs
        assert len(show._arrow_dofs(project, ['Few'], None)[0]) == 6
        assert show._arrow_dofs(project, ['Dense'], None) == ([], [])
        assert shown(plate, 'Few', validate=validate)['offers']['arrows'] is True
    finally:
        project.remove('Dense')
        project.remove('Few')


def test_a_channel_table_shows_typed_into_with_its_widgets(plate, validate):
    import numpy as np

    from hertzforge.core.channel_table import Environment

    project = plate.project
    name = next(n for n, o in project.items() if projects.kind_of(o) == 'channel_table')
    out = shown(plate, name, validate=validate)
    (table,) = out['views']
    edit = table['edit']
    assert edit['op'] == 'project.set_channel_cell' and edit['kinds']['control'] == 'flag'
    assert edit['kinds']['channel_type'] == 'choice' and 'acceleration' in edit['choices']['channel_type']
    assert edit['kinds']['expiration'] == 'date' and edit['kinds']['sensitivity'] == 'number'
    assert edit['kinds']['unit'] == 'unit' and 'g' in edit['choices']['unit']
    assert edit['choices']['model'], 'the catalog\'s models'
    assert out['offers']['environments'] == [] and out['offers']['table_views'] == ['channels']
    # a table with two loops: the Control column follows the picked one, and a
    # loop's transformation stands in the table's place
    held = project[name]
    numbers = [int(c) for c in held['channel'][:3]]
    held.environments['Random'] = Environment(controls=numbers[:2], drives=[],
                                              response_transformation=np.eye(2))
    held.environments['Sine'] = Environment(controls=numbers[2:], drives=[])
    try:
        two = shown(plate, name, validate=validate)
        assert two['offers']['environments'] == ['Random', 'Sine']
        assert two['offers']['table_views'] == ['channels', 'response']
        sine = shown(plate, name, prefs={'environment': 'Sine'}, validate=validate)
        assert sine['offers']['table_views'] == ['channels'], 'Sine holds no transformation'
        matrix = shown(plate, name, prefs={'environment': 'Random', 'table_view': 'response'},
                       validate=validate)
        (view,) = matrix['views']
        assert view['title'].endswith('Random, response transformation')
        assert view['columns'][0] == 'Row' and len(view['rows']) == 2 and 'edit' not in view
        with pytest.raises(ProtocolError, match='"table_view"'):
            projects.show(plate, {'objects': [name], 'prefs': {'table_view': 'inverse'}})
        with pytest.raises(ProtocolError, match='"environment"'):
            projects.show(plate, {'objects': [name], 'prefs': {'environment': 3}})
    finally:
        held.environments.clear()


# ---- photos and sine objects -----------------------------------------------------


def test_photos_show_as_images_and_picks_restrict_them(tmp_path, validate):
    from .test_projects import tiny_png

    for name, color in (('setup', (255, 0, 0)), ('closeup', (0, 255, 0))):
        (tmp_path / f'{name}.png').write_bytes(tiny_png(color))
        state, _ = projects.import_file(locals().get('state'), {'path': str(tmp_path / f'{name}.png')})
    out = shown(state, 'Photos', validate=validate)
    assert [(v['view'], v['title'], v['format']) for v in out['views']] == [
        ('image', 'setup', 'png'), ('image', 'closeup', 'png')]
    assert bytes(out['views'][0]['bytes']) == tiny_png((255, 0, 0)), 'the file\'s bytes, as read'
    picked = shown(state, 'Photos', records={'Photos': [1]}, validate=validate)
    assert [v['title'] for v in picked['views']] == ['closeup'] and picked['note'] == '1 photo'
    assert picked['offers']['tones'] == [] and not picked['offers']['sine_readings']


@pytest.fixture(scope='module')
def swept():
    from .test_sine_shock import _sweep

    project = _sweep()
    project.extract_sine('Sweep')
    return projects.OpenProject(project)


def test_a_sine_specification_and_its_levels_read_by_tone(swept, validate):
    """The sine readings: the stage by default (frequency across, time
    receding, amplitude up, every point at its own time), the flat plot on
    the bar's Flat: a specification alone draws the tone's requirement with
    its limits, the levels alone the extracted level, and both together the
    levels over the requirement, or the Level Error bars."""
    levels = named(swept, 'sine_level_set')
    stage = shown(swept, 'Profile', validate=validate)
    (path,) = stage['views']
    assert path['view'] == 'waterfall' and path['y']['unit'] == 's'
    assert len(path['y_values']) == len(path['x_values']) and path['roles'] == ['reference']
    assert path['y_range'][0] >= 0.5, 'the tone starts at its start time'
    assert stage['offers']['tones'] == ['Up'] and not stage['offers']['sine_readings']
    assert stage['offers']['flat'] is True
    both = shown(swept, 'Profile', levels, validate=validate)
    (path,) = both['views']
    assert path['roles'] == ['reference', 'measured'], 'the level is a path of its own'
    assert both['offers']['sine_readings'] is True
    bars = shown(swept, levels, 'Profile', prefs={'sine_reading': 'bars'}, validate=validate)
    assert [view['view'] for view in bars['views']] == ['waterfall', 'reading']

    flat = {'flat': True}
    spec = shown(swept, 'Profile', prefs=flat, validate=validate)
    (plot,) = spec['views']
    assert plot['view'] == 'spectrum' and [s['role'] for s in plot['series']] == ['reference']
    alone = shown(swept, levels, prefs=flat, validate=validate)
    assert [s['role'] for s in alone['views'][0]['series']] == ['measured']
    assert alone['views'][0]['title'].startswith('Up')
    both = shown(swept, 'Profile', levels, prefs=flat, validate=validate)
    assert [s['role'] for s in both['views'][0]['series']] == ['measured', 'reference']
    bars = shown(swept, levels, 'Profile', prefs={**flat, 'sine_reading': 'bars'}, validate=validate)
    (reading,) = bars['views']
    assert reading['view'] == 'reading'
    rows = {row['label']: row for row in reading['rows']}
    assert rows['101Z+']['unit'] == 'dB' and rows['101Z+']['status'] in ('pass', 'fail')
    picked = shown(swept, 'Profile', records={'Profile': [0]}, prefs=flat, validate=validate)
    assert 'at 101Z+' in picked['views'][0]['title']
    unknown = shown(swept, 'Profile', prefs={**flat, 'tone': 'Down'}, validate=validate)
    assert unknown['views'][0]['title'].startswith('Up'), 'a tone the set lacks falls to the first'


def _played_modes():
    """A plate's rigid modes and modal responses computed through them."""
    state, _ = projects.import_file(None, {'path': str(PLATE / 'geometry.unv'),
                                           'units': {'length_unit': 'mm'}})
    project = state.project
    shapes = project.generate_rigid_body_modes('Geometry')
    set_ = project[shapes]
    time = np.arange(50) / 100.0
    rows = np.vstack([np.sin(2 * np.pi * (k + 1) * time) for k in range(set_.num_shapes)])
    project.add('Responses', TimeHistory(
        time, rows, [f'M{k + 1}' for k in range(set_.num_shapes)], ordinate_dim='modal_length',
        comment=[f'{shapes}: modal displacement, mode {k + 1}' for k in range(set_.num_shapes)]))
    return state, shapes


def test_modal_responses_play_on_a_geometry_with_or_without_their_set(validate):
    """The geometry and the responses are enough, since the responses name
    the set they came from, and the set can be selected with them."""
    state, shapes = _played_modes()
    project = state.project
    out = projects.show(state, {'objects': ['Geometry', 'Responses'], 'records': {}, 'prefs': {}})
    wire_views(out['views'], validate)
    stage = out['views'][0]
    assert stage['view'] == 'shape3d' and 'motion' in stage and out['views'][1]['view'] == 'spectrum'
    motion = stage['motion']
    held = project[shapes]
    assert motion['modes'].shape == (held.num_shapes, len(motion['node']), 3)
    assert motion['values'].shape == (held.num_shapes, 50)
    assert motion['quantity'] == 'Length' and motion['value_unit'] == 'm'
    # one sample by hand: the offsets the shell sums are u = Phi q
    k = 7
    summed = np.tensordot(motion['values'][:, k], motion['modes'], axes=1)
    q = project['Responses'].ordinate[:, k]
    u = held.shape_matrix.T @ q
    first = list(held.coordinate).index(f'{int(stage["node_ids"][motion["node"][0]])}X+')
    assert summed[0, 0] == pytest.approx(u[first], rel=1e-5)
    assert motion['peak'] > 0
    three = projects.show(state, {'objects': ['Geometry', 'Responses', shapes], 'records': {},
                                  'prefs': {}})
    assert three['views'][0]['motion']['modes'].shape == motion['modes'].shape


def test_modal_responses_with_no_set_to_name_say_what_to_select():
    state, shapes = _played_modes()
    project = state.project
    project['Responses'].comment = ['nothing here'] * project['Responses'].num_records
    out = projects.show(state, {'objects': ['Geometry', 'Responses'], 'records': {}, 'prefs': {}})
    assert 'select their shape set' in ' '.join(out.get('notes', [out.get('note', '')]))
    three = projects.show(state, {'objects': ['Geometry', 'Responses', shapes], 'records': {},
                                  'prefs': {}})
    assert 'motion' in three['views'][0]


def test_a_specifications_limits_are_drawn_on_its_plot_and_turned_off(validate):
    f = np.array([20.0, 80.0, 350.0, 2000.0])
    level = np.array([[0.01, 0.04, 0.04, 0.007], [0.02, 0.02, 0.02, 0.02]])
    nothing = np.full(4, np.nan)
    limits = {'warning_lower': np.array([level[0] * 0.7, nothing]),
              'warning_upper': np.array([level[0] * 1.4, nothing]),
              'abort_lower': np.array([level[0] * 0.5, nothing]),
              'abort_upper': np.array([level[0] * 2.0, nothing])}
    held = projects.new({'title': 'Limits'})
    held.project.add('Spec', Specification(f, level, ['1X+', '2Y+'], ordinate_dim='acceleration',
                                           ordinate_unit='g', **limits))
    held.project.add('Plain', Psd(f, level, ['1X+', '2Y+'], ordinate_dim='acceleration',
                                  ordinate_unit='g'))

    def drawn(name, **prefs):
        out = projects.show(held, {'objects': [name], 'records': {}, 'part': None,
                                   'prefs': {'flat': True, **prefs}})
        wire_views(out['views'], validate)
        validate({**out, 'views': []}, 'shown')
        return out, [(line['name'], line['role']) for line in out['views'][0]['series']]

    out, lines = drawn('Spec')
    assert out['offers']['limits'] is True
    # the control channel's four limits after the records; the other record has none
    assert lines == [('1X+', 'measured'), ('2Y+', 'measured'),
                     ('1X+: Warning, lower', 'tolerance'), ('1X+: Warning, upper', 'tolerance'),
                     ('1X+: Abort, lower', 'abort'), ('1X+: Abort, upper', 'abort')]
    spec, upper = out['views'][0]['series'][0], out['views'][0]['series'][5]
    # drawn as the specification is: the same points along the power law, twice as high
    assert np.allclose(upper['x'], spec['x']) and np.allclose(upper['y'], 2.0 * spec['y'])
    _out, off = drawn('Spec', limits=False)
    assert off == [('1X+', 'measured'), ('2Y+', 'measured')]
    plain, lines = drawn('Plain')
    assert plain['offers']['limits'] is False and len(lines) == 2
    with pytest.raises(ProtocolError, match='"limits"'):
        drawn('Spec', limits='yes')


def test_a_psd_is_drawn_flat_across_its_bins_on_the_2d_plot_too(validate):
    f = np.arange(10.0, 210.0, 10.0)
    level = np.vstack([np.linspace(0.01, 0.02, f.size), np.full(f.size, 0.03)])
    held = projects.new({'title': 'Steps'})
    held.project.add('Measured', Psd(f, level, ['1X+', '2Y+'], ordinate_dim='acceleration',
                                     ordinate_unit='g'))
    held.project.add('Response', Frf(f, level + 0j, ['1X+', '2Y+'], ['9Z+', '9Z+']))
    out = projects.show(held, {'objects': ['Measured'], 'records': {}, 'part': None,
                               'prefs': {'flat': True}})
    wire_views(out['views'], validate)
    plot = out['views'][0]
    first = plot['series'][0]
    # a value a bin and the bins' edges: the area drawn is the area the values stand for
    assert first['shape'] == 'steps' and len(first['x']) == f.size
    assert np.allclose(first['edges'], np.arange(5.0, 210.0, 10.0))
    assert np.allclose(first['y'], level[0])
    # and it opens on log frequency and log level
    assert plot['x']['scale'] == 'log' and plot['y']['scale'] == 'log'
    # a value at a frequency stays a line
    other = projects.show(held, {'objects': ['Response'], 'records': {}, 'part': None,
                                 'prefs': {'flat': True}})
    assert all(line.get('shape', 'line') == 'line' for line in other['views'][0]['series'])


def _runs():
    """Two acceleration densities on different lines, a force density and a silent one."""
    held = projects.new({'title': 'Together'})
    coarse, fine = np.arange(10.0, 210.0, 10.0), np.arange(5.0, 205.0, 5.0)
    held.project.add('Run 1', Psd(coarse, np.vstack([np.full(coarse.size, 0.01),
                                                     np.full(coarse.size, 0.02)]),
                                  ['1X+', '2Y+'], ordinate_dim='acceleration', ordinate_unit='g'))
    held.project.add('Run 2', Psd(fine, np.vstack([np.full(fine.size, 0.03),
                                                   np.full(fine.size, 0.04)]),
                                  ['1X+', '2Y+'], ordinate_dim='acceleration', ordinate_unit='g'))
    held.project.add('Force', Psd(coarse, np.full((1, coarse.size), 5.0), ['9Z+'],
                                  ordinate_dim='force', ordinate_unit='N'))
    held.project.add('Silent', Psd(coarse, np.zeros((1, coarse.size)), ['1X+'],
                                   ordinate_dim='acceleration', ordinate_unit='g'))
    return held


def test_records_picked_in_two_data_objects_are_drawn_together(validate):
    held = _runs()
    picks = {'Run 1': [0], 'Run 2': [1]}
    out = shown(held, 'Run 1', 'Run 2', records=picks, validate=validate)
    (stage,) = out['views']
    assert stage['view'] == 'waterfall' and stage['title'] == 'Run 1 + Run 2'
    assert stage['records'] == ['Run 1: 1X+', 'Run 2: 2Y+'], 'the records picked, named by object'
    assert '2 objects on one stage' in out['note']
    flat = shown(held, 'Run 1', 'Run 2', records=picks, prefs={'flat': True}, validate=validate)
    (plot,) = flat['views']
    assert [line['name'] for line in plot['series']] == ['Run 1: 1X+', 'Run 2: 2Y+']
    # each on its own lines: nothing is interpolated onto the other's
    assert len(plot['series'][0]['y']) == 20 and len(plot['series'][1]['y']) == 40
    assert np.allclose(plot['series'][1]['y'], 0.04)
    assert plot['y']['label'] == 'PSD' and '2 objects on one plot' in flat['note']


def test_whole_densities_the_overlay_cannot_pair_are_drawn_together(validate):
    held = _runs()
    out = shown(held, 'Run 1', 'Run 2', validate=validate)
    (stage,) = out['views']
    assert stage['view'] == 'waterfall' and len(stage['records']) == 4, 'different lines'


def test_records_that_share_no_axis_are_each_drawn_alone(validate):
    held = _runs()
    out = shown(held, 'Run 1', 'Force', records={'Run 1': [0], 'Force': [0]}, validate=validate)
    assert [len(view['records']) for view in out['views']] == [1, 1]
    assert 'each object on its own' in out['note']
    three = shown(held, 'Run 1', 'Run 2', 'Force', records={'Run 1': [1]}, validate=validate)
    (stage,) = three['views']
    assert stage['records'] == ['Run 1: 2Y+', 'Run 2: 1X+', 'Run 2: 2Y+']
    assert 'Force left out: not on the axis of Run 1' in three['note']


def test_a_silent_record_still_draws_beside_the_other(validate):
    held = _runs()
    out = shown(held, 'Run 1', 'Silent', records={'Run 1': [0], 'Silent': [0]}, validate=validate)
    (stage,) = out['views']
    assert stage['records'] == ['Run 1: 1X+', 'Silent: 1X+']


def test_the_action_table_names_the_view_picks_make(validate):
    from hertzforge.service import action_table

    held = _runs()
    project = held.project
    assert action_table.defaults(project, ['psd', 'psd'], ['Run 1', 'Run 2']) == ['Overlay']
    assert action_table.defaults(project, ['psd', 'psd'], ['Run 1', 'Run 2'],
                                 {'Run 1': [0]}) == ['Stack']
    assert action_table.defaults(project, ['psd', 'psd'], ['Run 1', 'Force'],
                                 {'Run 1': [0]}) == []


def _mixed_history():
    """Four accelerations, a voltage and a current in one time history, as a shaker run
    records them."""
    from hertzforge import Project

    rng = np.random.default_rng(7)
    values = rng.standard_normal((6, 512))
    data = TimeHistory(np.arange(512) / 1024.0, values,
                       response_dof=['1Z+', '2Z+', '3Z+', '4Z+', '5X+', '5X+'],
                       ordinate_dim=['acceleration'] * 4 + ['voltage', 'current'])
    project = Project()
    project.add('Run', data)
    return projects.OpenProject(project=project)


def test_a_history_of_several_quantities_draws_the_one_chosen_and_names_the_rest(validate):
    state = _mixed_history()
    whole = shown(state, 'Run', validate=validate)
    view = whole['views'][0]
    assert view['view'] == 'waterfall' and len(view['records']) == 4
    assert [q['label'] for q in view['quantities']] == ['Acceleration', 'Voltage', 'Current']
    assert view['note'] == ('Not drawn: voltage (1 record) and current (1 record). '
                             'Choose one under Quantity.')
    voltage = shown(state, 'Run', prefs={'quantity': 'voltage|'}, validate=validate)
    drawn = voltage['views'][0]
    assert drawn['quantity'] == 'voltage|' and len(drawn['records']) == 1
    assert drawn['z']['unit'] == 'V', 'the level axis is the voltage\'s'
    assert 'acceleration (4 records) and current (1 record)' in drawn['note']
    # a choice kept from another object, which this one does not hold, draws the largest
    other = shown(state, 'Run', prefs={'quantity': 'force|'})
    assert other['views'][0]['quantity'] == 'acceleration|'


def test_picked_records_offer_only_their_own_quantities(validate):
    state = _mixed_history()
    picked = shown(state, 'Run', records={'Run': [0, 1, 4]}, prefs={'quantity': 'voltage|'},
                   validate=validate)
    view = picked['views'][0]
    assert view['quantity'] == 'voltage|' and len(view['records']) == 1
    assert [q['label'] for q in view['quantities']] == ['Acceleration', 'Voltage']
    assert view['note'] == 'Not drawn: acceleration (2 records). Choose it under Quantity.'
    one = shown(state, 'Run', records={'Run': [0, 1]})
    assert 'quantities' not in one['views'][0] and 'note' not in one['views'][0]


@pytest.mark.parametrize('records', [None, {'Run': [0, 4]}])
def test_the_quantity_pref_is_a_text_or_null(records):
    with pytest.raises(ProtocolError, match='"quantity" is a quantity the view lists'):
        shown(_mixed_history(), 'Run', records=records, prefs={'quantity': 3})
