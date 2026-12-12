"""Fitting modes by hand over the protocol: the core's fitting session, one
mode at a time on the residual, published to the project and edited again."""

from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np
import pytest

from hertzforge import Project
from hertzforge.core.data import Frf, MultipleCoherence
from hertzforge.core.shapes import ShapeSet, synthesize_overlay
from hertzforge.service import fitting, frames, projects
from hertzforge.service.action_table import action_table
from hertzforge.service.protocol import ProtocolError

from .test_projects import _exchange

PLATE = Path(__file__).resolve().parents[2] / 'testdata' / 'plate'


@pytest.fixture
def project():
    state, _ = projects.import_file(None, {'path': str(PLATE / 'frfs.unv')})
    return state.project


def test_a_fit_finds_fits_and_confirms_one_mode_at_a_time(project, validate):
    fit = fitting.start(project, {'frf': 'FRF'})
    first = fitting.state(fit)
    validate(frames.to_wire(first)[0], 'fitState')
    assert first['modes'] == [] and first['preview'] is None
    assert first['pending']['frequency'] > 0, 'a suggestion is made at once'
    fitting.act(fit, 'fit.fit', {})
    previewed = fitting.state(fit)
    assert previewed['preview']['frequency'] == pytest.approx(first['pending']['frequency'])
    names = [s['name'] for s in previewed['view']['series']]
    assert 'CMIF 1, synthesized' in names and 'Pending mode' in names
    fitting.act(fit, 'fit.confirm', {'description': 'first bending'})
    fitting.act(fit, 'fit.find', {})
    second = fitting.state(fit)
    assert len(second['modes']) == 1 and second['modes'][0]['description'] == 'first bending'
    assert second['pending']['frequency'] != pytest.approx(first['pending']['frequency']), \
        'the next suggestion is on the residual'


def test_the_zoom_is_the_search_band(project):
    fit = fitting.start(project, {'frf': 'FRF'})
    fitting.act(fit, 'fit.find', {'low': 600.0, 'high': 900.0})
    assert 600.0 <= fitting.state(fit)['pending']['frequency'] <= 900.0


def test_the_cursor_and_a_held_damping_are_the_users(project):
    fit = fitting.start(project, {'frf': 'FRF'})
    fitting.act(fit, 'fit.move', {'frequency': 700.0})
    assert fitting.state(fit)['pending']['frequency'] == pytest.approx(700.0)
    fitting.act(fit, 'fit.damping', {'damping': 0.05})
    held = fitting.state(fit)['pending']
    assert held['held'] and held['damping'] == pytest.approx(0.05)


def test_publishing_adds_a_shape_set_and_edit_fit_replaces_it(project):
    fit = fitting.start(project, {'frf': 'FRF'})
    for _ in range(2):
        fitting.act(fit, 'fit.confirm', {})
        fitting.act(fit, 'fit.find', {})
    name = fitting.publish(project, fit, {})
    assert name == 'FRF Modes' and project[name].num_shapes == 2
    edit = fitting.start(project, {'frf': 'FRF', 'shapes': name})
    assert len(fitting.state(edit)['modes']) == 2
    fitting.act(edit, 'fit.confirm', {})
    assert fitting.publish(project, edit, {}) == name
    assert project[name].num_shapes == 3 and list(project).count(name) == 1


def test_records_picked_limit_the_fit(project):
    every = fitting.start(project, {'frf': 'FRF'})
    picked = fitting.start(project, {'frf': 'FRF', 'records': [0, 1]})
    assert picked.session.rows == [0, 1]
    assert len(every.session.rows) > 2
    with pytest.raises(ProtocolError, match='not \\[1000000\\]'):
        fitting.start(project, {'frf': 'FRF', 'records': [1000000]})


def test_refusals_are_in_the_cores_words_or_name_the_problem(project):
    from hertzforge.core.data import TimeHistory

    project.add('Run', TimeHistory(np.arange(4.0), np.ones((1, 4)), response_dof='1Z+'))
    with pytest.raises(ProtocolError, match='not an FRF'):
        fitting.start(project, {'frf': 'Run'})
    with pytest.raises(ProtocolError, match='not a shape set'):
        fitting.start(project, {'frf': 'FRF', 'shapes': 'Run'})
    with pytest.raises(ProtocolError) as error:
        fitting.start(project, {'frf': 'Nothing'})
    assert error.value.code == 'not_found'
    fit = fitting.start(project, {'frf': 'FRF'})
    with pytest.raises(ProtocolError, match='confirm a mode'):
        fitting.publish(project, fit, {})
    with pytest.raises(ProtocolError, match='no confirmed modes'):
        fitting.act(fit, 'fit.refine', {})
    with pytest.raises(ProtocolError, match='"frequency", a number') as error:
        fitting.act(fit, 'fit.move', {'frequency': 'high'})
    assert error.value.code == 'bad_request'


def test_a_fit_runs_over_the_socket_and_ends_with_its_project(validate):
    responses = asyncio.run(_exchange([
        ('fit.find', {}),
        ('project.import', {'path': str(PLATE / 'frfs.unv')}),
        ('fit.start', {'frf': 'FRF'}),
        ('fit.fit', {}),
        ('fit.confirm', {}),
        ('fit.confirm', {}),
        ('fit.delete', {'modes': [1]}),
        ('fit.delete', {'modes': [0]}),
        ('project.new', {}),
        ('fit.find', {}),
        ('fit.end', {}),
    ]))
    results = [got[-1] for got in responses]
    assert results[0]['error']['code'] == 'refused', 'no project open'
    started = results[2]['result']
    validate(frames.to_wire(started)[0], 'fitResult')
    assert started['fit']['view']['series'][0]['name'] == 'CMIF 1'
    assert 'project' not in started and 'project' not in results[3]['result']
    # kept in the project as modes are confirmed, with no Publish (Brandon, 2026-11-14)
    confirmed = results[4]['result']
    validate(frames.to_wire(confirmed)[0], 'fitResult')
    assert confirmed['fit']['modes'] and confirmed['fit']['shapes'] == 'FRF Modes'
    assert 'FRF Modes' in [o['name'] for o in confirmed['project']['objects']]
    assert confirmed['project']['modified']
    assert len(results[5]['result']['fit']['modes']) == 2
    assert 'FRF Modes' in [o['name'] for o in results[6]['result']['project']['objects']]
    # the set the fit added goes with its last mode
    emptied = results[7]['result']
    assert 'FRF Modes' not in [o['name'] for o in emptied['project']['objects']]
    assert emptied['fit']['shapes'] is None
    assert 'needs a fit under way' in results[9]['error']['message']
    assert results[10]['result'] == {}


def test_a_fit_ends_when_its_frf_leaves_the_project():
    responses = asyncio.run(_exchange([
        ('project.import', {'path': str(PLATE / 'frfs.unv')}),
        ('fit.start', {'frf': 'FRF'}),
        ('project.remove', {'names': ['FRF']}),
        ('fit.find', {}),
        ('fit.find', {}),
    ]))
    removed, gone, after = (got[-1] for got in responses[2:])
    assert 'result' in removed
    assert gone['error']['code'] == 'refused'
    assert 'no longer in the project' in gone['error']['message']
    assert 'needs a fit under way' in after['error']['message'], 'the fit ended'


def test_a_published_fit_joins_its_frfs_group_as_the_cores_fit_does(project):
    projects.import_file(projects.OpenProject(project), {'path': str(PLATE / 'geometry.unv')})
    project.link('FRF', 'Geometry')
    fit = fitting.start(project, {'frf': 'FRF'})
    fitting.act(fit, 'fit.confirm', {})
    name = fitting.publish(project, fit, {})
    assert any({'FRF', name, 'Geometry'} <= set(group['members'])
               for group in project.object_groups)
    assert project.geometry_for(name)[0] == 'Geometry'


def test_the_fits_mac_holds_the_confirmed_modes_and_the_preview_last(project, validate):
    fit = fitting.start(project, {'frf': 'FRF'})
    assert fitting.state(fit)['mac'] is None, 'one mode is no matrix'
    fitting.act(fit, 'fit.confirm', {})
    fitting.act(fit, 'fit.find', {})
    fitting.act(fit, 'fit.fit', {})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    mac = state['mac']
    assert mac['rows']['ticks'][0].startswith('1: ')
    assert mac['rows']['ticks'][-1].startswith('New: ')
    values = np.asarray(mac['values'])
    assert values.shape == (2, 2) and np.allclose(np.diag(values), 1.0)


def _two_confirmed(project):
    fit = fitting.start(project, {'frf': 'FRF'})
    for _ in range(2):
        fitting.act(fit, 'fit.confirm', {})
        fitting.act(fit, 'fit.find', {})
    assert len(fit.session.modes) == 2
    return fit


def test_a_confirmed_mode_is_taken_back(project, validate):
    fit = _two_confirmed(project)
    kept = fit.session.modes[1]['frequency']
    fitting.act(fit, 'fit.fit', {})
    fitting.act(fit, 'fit.delete', {'modes': [0]})
    after = fitting.state(fit)
    validate(frames.to_wire(after)[0], 'fitState')
    assert [m['frequency'] for m in after['modes']] == [kept]
    assert after['preview'] is None, 'fitted against a residual that is gone'
    assert len(fit.session.confirmed) == 1
    with pytest.raises(ProtocolError, match='there is no mode 3'):
        fitting.act(fit, 'fit.delete', {'modes': [2]})


def test_a_modes_damping_and_description_are_typed_into_its_row(project):
    fit = _two_confirmed(project)
    residual = fit.session.residual_matrix().copy()
    fitting.act(fit, 'fit.edit', {'mode': 0, 'damping': 0.05, 'description': ' twist '})
    mode = fitting.state(fit)['modes'][0]
    assert mode['damping'] == pytest.approx(0.05) and mode['description'] == 'twist'
    assert not np.allclose(residual, fit.session.residual_matrix()), \
        'the typed damping moves the residual'
    with pytest.raises(ProtocolError, match='fraction of critical'):
        fitting.act(fit, 'fit.edit', {'mode': 0, 'damping': 1.5})
    with pytest.raises(ProtocolError, match='"damping" or "description"'):
        fitting.act(fit, 'fit.edit', {'mode': 0})


def test_the_residual_cmif_is_drawn_on_request(project, validate):
    fit = _two_confirmed(project)
    names = lambda: [s['name'] for s in fitting.state(fit)['view']['series']]
    assert 'CMIF 1, residual' not in names()
    fitting.act(fit, 'fit.residual', {'show': True})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    assert state['residual'] and 'CMIF 1, residual' in names()


def test_the_fit_is_drawn_on_the_qmif_on_request(project, validate):
    fit = _two_confirmed(project)
    fitting.act(fit, 'fit.residual', {'show': True})
    assert fitting.state(fit)['indicator'] == 'cmif'
    fitting.act(fit, 'fit.indicator', {'indicator': 'qmif'})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    view = state['view']
    assert state['indicator'] == 'qmif' and view['title'] == 'FRF: QMIF'
    assert view['y']['label'] == 'QMIF'
    names = [s['name'] for s in view['series']]
    assert {'QMIF 1', 'QMIF 1, synthesized', 'QMIF 1, residual', 'Pending mode'} <= set(names)
    assert not any(name.startswith('CMIF') for name in names)
    # the measured curve is the quadrature part's, not the CMIF's
    session = fit.session
    expected = np.linalg.svd(session.matrix.imag, compute_uv=False).T[0]
    first = next(s for s in view['series'] if s['name'] == 'QMIF 1')
    kept = expected > 0
    np.testing.assert_allclose(first['y'], expected[kept], rtol=1e-9)
    fitting.act(fit, 'fit.indicator', {'indicator': 'cmif'})
    assert fitting.state(fit)['view']['title'] == 'FRF: CMIF'
    with pytest.raises(ProtocolError, match='"indicator"'):
        fitting.act(fit, 'fit.indicator', {})
    with pytest.raises(ProtocolError, match="not 'nmif'"):
        fitting.act(fit, 'fit.indicator', {'indicator': 'nmif'})


def test_the_half_power_reading_is_under_the_cursor(project):
    fit = fitting.start(project, {'frf': 'FRF'})
    reading = fitting.state(fit)['half_power']
    assert reading['frequency'] == pytest.approx(fit.session.pending['frequency'],
                                                 rel=0.05)
    if reading['q'] is not None:
        assert reading['damping'] == pytest.approx(0.5 / reading['q'])
        assert reading['low'] < reading['frequency'] < reading['high']


def test_a_fit_weighted_by_coherence(validate):
    state, _ = projects.import_file(None, {'path': str(PLATE / 'modal.nc4')})
    project = state.project
    frf = project.compute_frfs('Time History')
    coherence = project.compute_multiple_coherence('Time History')
    fit = fitting.start(project, {'frf': frf, 'coherence': coherence})
    assert fit.session.weights is not None
    out = fitting.state(fit)
    validate(frames.to_wire(out)[0], 'fitState')
    assert out['coherence'] == coherence
    with pytest.raises(ProtocolError, match='is not a coherence'):
        fitting.start(project, {'frf': frf, 'coherence': 'Time History'})
    # nothing named: the project's own choice, as the earlier toolset weighted a fit with
    # nothing asked (Brandon, 2026-11-14); empty is unweighted
    chosen = fitting.start(project, {'frf': frf})
    assert chosen.coherence == coherence and chosen.session.weights is not None
    plain = fitting.start(project, {'frf': frf, 'coherence': ''})
    assert plain.coherence is None and plain.session.weights is None


def _through_the_server(*requests):
    """Each (method, params) answered by a `Connection` holding the plate's
    FRFs, past the parameter check `fitting.start` alone never sees; the fit
    left and the last answer."""
    from hertzforge.service import server

    async def main():
        service = server.Service()
        connection = server.Connection(service, None)
        connection.project, _ = projects.import_file(None, {'path': str(PLATE / 'frfs.unv')})
        answer = None
        for method, params in requests:
            answer = await connection.fit_request(method, params)
        service.close()
        return connection.fit, answer

    return asyncio.run(main())


def test_records_picked_in_the_tree_reach_the_fit_through_the_server():
    fit, answer = _through_the_server(('fit.start', {'frf': 'FRF', 'records': [0, 1]}))
    assert fit.session.rows == [0, 1] and answer['fit']['frf'] == 'FRF'


PHI = np.array([[1, 1, 1, 1], [1, 0.5, -0.5, -1], [1, -1, -1, 1.0]]) * 0.3
DOFS = ['1Z+', '2Z+', '3Z+', '4Z+']
LINES = np.arange(0.0, 200.01, 0.25)


def _modes(**more):
    return ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], DOFS, PHI, mass_unit='kg', **more)


def _frf(pairs=None, truth=None, power=2, dim='acceleration/force'):
    pairs = pairs or [(dof, '1Z+') for dof in DOFS]
    responses, references = zip(*pairs)
    values = (truth or _modes()).synthesize_frf(LINES, responses, references, power=power)
    return Frf(LINES, values, response_dof=list(responses), reference_dof=list(references),
               ordinate_dim=[dim] * len(pairs))


def _row_of(project, objects, row_id, records=None):
    table = action_table(project, objects, records or {})
    return next(row for column in table['columns'] for row in column['rows']
                if row['id'] == row_id)


def _project_of(**objects):
    project = Project()
    for name, obj in objects.items():
        project.add(name, obj)
    return project


def _confirm_all(fit, count=3):
    for _ in range(count):
        fitting.act(fit, 'fit.find', {})
        fitting.act(fit, 'fit.fit', {})
        fitting.act(fit, 'fit.confirm', {})


def test_edit_fit_refuses_a_set_sharing_no_dofs_and_leaves_it_alone():
    other = ShapeSet([30.0], [0.01], ['7Z+', '8Z+'], [[1.0, 2.0]], mass_unit='kg')
    project = _project_of(H=_frf(), FE=other)
    row = _row_of(project, ['H', 'FE'], 'self.edit_fit')
    assert not row['ready'] and 'no value' in row['reason']
    assert _row_of(project, ['H'], 'self.edit_fit')['candidates'] == []
    with pytest.raises(ProtocolError, match='no value'):
        fitting.start(project, {'frf': 'H', 'shapes': 'FE'})
    assert project['FE'].coordinate == ['7Z+', '8Z+']


def test_edit_fit_takes_a_complex_set_as_complex_modes_with_their_modal_a(validate):
    # each mode's own modal A is carried, so the set comes back as it went in and its modes
    # leave nothing of the FRF they synthesize
    modal_a = [2j * 2 * np.pi * f * np.sqrt(1 - z ** 2) * 1.5
               for f, z in zip([20.0, 50.0, 90.0], [0.01, 0.02, 0.015])]
    complex_set = ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], DOFS,
                           PHI * np.exp(0.3j * np.arange(len(DOFS)))[None, :],
                           modal_mass=modal_a, mass_unit='kg')
    project = _project_of(H=_frf(truth=complex_set), C=complex_set)
    assert _row_of(project, ['H', 'C'], 'self.edit_fit')['ready']
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'C'})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    assert state['complex'] and len(state['modes']) == 3
    session = fit.session
    assert np.linalg.norm(session.residual_matrix()) < 1e-9 * np.linalg.norm(session.matrix)
    published = session.shape_set()
    assert published.is_complex
    assert np.allclose(published.modal_mass, modal_a)
    assert np.allclose(published.shape_matrix, complex_set.shape_matrix)
    with pytest.raises(ProtocolError, match='take them back'):
        fitting.act(fit, 'fit.complex', {'complex': False})


def test_edit_fit_refuses_a_complex_set_with_no_modal_a_and_says_so_before_it_is_clicked():
    complex_set = ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], DOFS, PHI * np.exp(0.2j),
                           modal_mass=[2j, 0.0, 2j], mass_unit='kg')
    project = _project_of(H=_frf(), C=complex_set)
    row = _row_of(project, ['H', 'C'], 'self.edit_fit')
    assert not row['ready'] and row['reason'].endswith(': 50 Hz (modal A 0)'), row['reason']
    with pytest.raises(ProtocolError, match=r': 50 Hz \(modal A 0\)$'):
        fitting.start(project, {'frf': 'H', 'shapes': 'C'})


def test_the_kind_of_mode_is_chosen_before_the_first_confirm(project, validate):
    fit = fitting.start(project, {'frf': 'FRF'})
    assert fitting.state(fit)['complex'] is False
    fitting.act(fit, 'fit.complex', {'complex': True})
    fitting.act(fit, 'fit.confirm', {})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    assert state['complex'] is True
    assert fit.session.modes[0]['shape'].dtype == np.complex128
    with pytest.raises(ProtocolError, match='1 mode is confirmed as complex modes'):
        fitting.act(fit, 'fit.complex', {'complex': False})
    with pytest.raises(ProtocolError, match='"complex", true or false'):
        fitting.act(fit, 'fit.complex', {'complex': 'yes'})
    name = fitting.publish(project, fit, {})
    assert project[name].is_complex
    assert 'complex_modes=True' in project.journal[-1]


def test_edit_fit_keeps_the_dofs_it_does_not_fit_and_what_else_the_set_held():
    extra = np.array([[0.7, 0.1], [0.2, -0.3], [-0.4, 0.5]])
    big = ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], [*DOFS, '5Z+', '6Z+'],
                   np.hstack([PHI, extra]), mass_unit='kg', comment=['a', 'b', 'c'],
                   description=['d1', 'd2', 'd3'], modal_damping=[1j, 2j, 3j])
    project = _project_of(H=_frf(), Big=big)
    assert _row_of(project, ['H', 'Big'], 'self.edit_fit')['ready']
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Big'})
    with pytest.raises(ProtocolError, match='5Z\\+ and 1 more'):
        fitting.act(fit, 'fit.confirm', {})
    assert fitting.publish(project, fit, {}) == 'Big'
    out = project['Big']
    assert out.coordinate == [*DOFS, '5Z+', '6Z+']
    assert np.allclose(out.shape_matrix, np.hstack([PHI, extra]))
    assert out.comment == ['a', 'b', 'c'] and out.description == ['d1', 'd2', 'd3']
    assert list(out.modal_damping) == [1j, 2j, 3j]


def test_a_kept_dof_follows_its_mode_when_the_fit_flips_it():
    big = ShapeSet([20.0], [0.01], [*DOFS, '5Z+'], [[*PHI[0], 0.7]], mass_unit='kg')
    project = _project_of(H=_frf(), Big=big)
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Big'})
    fit.session.modes[0]['shape'] = -2.0 * fit.session.modes[0]['shape']
    published = fit.session.shape_set()
    # the published shape is solved from the FRFs, so its size is theirs and not the
    # doubled one; the sign is the fit's, and the DOF the fit does not cover follows it
    assert np.allclose(published.shape_matrix, [[*(-PHI[0]), -0.7]], atol=1e-3)


def test_edit_fit_honors_a_modal_mass():
    scaled = ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], DOFS, PHI * 2.0,
                      modal_mass=[4.0, 4.0, 4.0], mass_unit='kg')
    measured = _frf(truth=scaled)
    project = _project_of(H=measured, Set=scaled)
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Set'})
    assert np.abs(fit.session.residual_matrix()).max() < 1e-9 * np.abs(fit.session.matrix).max()
    fitting.publish(project, fit, {})
    out = project['Set']
    assert list(out.modal_mass) == [4.0, 4.0, 4.0]
    assert np.allclose(out.shape_matrix, PHI * 2.0)
    assert np.allclose(out.synthesize_frf(LINES, DOFS, ['1Z+'] * 4, power=2), measured.ordinate)


def test_edit_fit_works_on_the_records_its_set_holds():
    part = ShapeSet([20.0, 50.0, 90.0], [0.01, 0.02, 0.015], DOFS[:2], PHI[:, :2], mass_unit='kg')
    project = _project_of(H=_frf(), Part=part)
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Part'})
    assert fit.session.rows == [0, 1] and fit.session.coordinate == DOFS[:2]
    fitting.publish(project, fit, {})
    assert project['Part'].coordinate == DOFS[:2]
    assert np.allclose(project['Part'].shape_matrix, PHI[:, :2])


def test_an_unmeasured_pair_is_refused_rather_than_fitted_as_a_zero():
    pairs = [(dof, '1Z+') for dof in DOFS] + [('1Z+', '4Z+'), ('4Z+', '4Z+')]
    project = _project_of(H=_frf(pairs))
    row = _row_of(project, ['H'], 'self.fit')
    assert not row['ready'] and 'measures 2Z+ against 4Z+' in row['reason']
    with pytest.raises(ProtocolError, match='2Z\\+ against 4Z\\+, and 1 more'):
        fitting.start(project, {'frf': 'H'})
    assert _row_of(project, ['H'], 'self.fit', {'H': [0, 1, 2, 3]})['ready']
    fit = fitting.start(project, {'frf': 'H', 'records': [0, 1, 2, 3]})
    _confirm_all(fit)
    shapes = np.array([mode['shape'] for mode in fit.session.modes])
    assert np.allclose(np.abs(shapes), np.abs(PHI), atol=1e-3)


def test_a_drive_point_written_with_opposite_signs_is_a_drive_point():
    plain = _frf()
    negated = Frf(LINES, -plain.ordinate, response_dof=DOFS, reference_dof=['1Z-'] * 4,
                  ordinate_dim=['acceleration/force'] * 4)
    project = _project_of(H=negated)
    fit = fitting.start(project, {'frf': 'H'})
    _confirm_all(fit)
    published = fit.session.shape_set()
    assert not published.unscaled and published.coordinate == DOFS
    assert np.allclose(np.abs(published.shape_matrix), np.abs(PHI), atol=1e-3)
    overlay = synthesize_overlay(published, negated)
    scale = np.abs(negated.ordinate).max()
    assert np.abs(overlay.ordinate - negated.ordinate).max() < 1e-3 * scale
    # the fit draws its own shapes and the set holds the reciprocal ones solved from the
    # same FRFs: one curve to the tolerance either meets the measurement with
    assert np.abs(fit.session.synthesis_records() - overlay.ordinate).max() < 1e-3 * scale


def test_fit_modes_stops_when_no_mode_is_left():
    from hertzforge.service.ops_project import OPERATIONS

    project = _project_of(H=_frf())
    op = next(op for op in OPERATIONS if op.id == 'project.fit_modes')
    values = op.resolve({'frf': 'H'}, objects={'H': 'frf'},
                        verbs={'H': projects.verbs_of(project, 'H')})
    assert values['count'] == 10
    op.run(project, values)
    found = project['H Modes']
    assert found.frequency == pytest.approx([20.0, 50.0, 90.0], abs=1e-3)
    assert found.damping == pytest.approx([0.01, 0.02, 0.015], abs=1e-4)


@pytest.mark.parametrize('dim', ['acceleration/voltage', 'acceleration/acceleration',
                                 'force/force'])
def test_a_fit_not_per_force_is_not_labeled_mass_normalized(dim):
    project = _project_of(H=_frf(dim=dim))
    fit = fitting.start(project, {'frf': 'H'})
    _confirm_all(fit)
    published = fit.session.shape_set()
    assert published.unscaled and published.mass_unit is None


def test_a_fit_per_force_stays_labeled_mass_normalized():
    project = _project_of(H=_frf())
    fit = fitting.start(project, {'frf': 'H'})
    _confirm_all(fit)
    published = fit.session.shape_set()
    assert not published.unscaled and published.mass_unit == 'kg'


def test_an_uneven_grid_is_searched_at_its_own_spacing():
    logs = np.geomspace(1.0, 200.0, 600)
    values = _modes().synthesize_frf(logs, DOFS, ['1Z+'] * 4, power=2)
    measured = Frf(logs, values, response_dof=DOFS, reference_dof=['1Z+'] * 4,
                   ordinate_dim=['acceleration/force'] * 4)
    fit = fitting.start(_project_of(H=measured), {'frf': 'H'})
    _confirm_all(fit)
    found = [mode['frequency'] for mode in fit.session.modes]
    assert found == pytest.approx([20.0, 50.0, 90.0], abs=5e-3)
    left = np.abs(fit.session.residual_matrix()).max() / np.abs(fit.session.matrix).max()
    assert left < 1e-2


def test_refine_takes_an_adopted_rigid_mode_on_a_zero_hertz_line():
    rigid = ShapeSet([0.0, 20.0, 20.6], [0.0, 0.01, 0.01], DOFS, PHI, mass_unit='kg')
    project = _project_of(H=_frf(truth=rigid), Set=rigid)
    assert project['H'].abscissa[0] == 0.0
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Set'})
    fitting.act(fit, 'fit.refine', {})
    assert all(np.isfinite(mode['shape']).all() for mode in fit.session.modes)


@pytest.mark.parametrize('lines', [1, 2])
def test_too_few_lines_is_a_reading_of_nothing_through_the_server(lines):
    from hertzforge.service import server

    plain = _frf()
    short = Frf(LINES[40:40 + lines], plain.ordinate[:, 40:40 + lines], response_dof=DOFS,
                reference_dof=['1Z+'] * 4, ordinate_dim=['acceleration/force'] * 4)

    async def main():
        service = server.Service()
        connection = server.Connection(service, None)
        connection.project = projects.OpenProject(_project_of(H=short))
        answer = await connection.fit_request('fit.start', {'frf': 'H'})
        service.close()
        return answer

    reading = asyncio.run(main())['fit']['half_power']
    assert reading['q'] is None and 'three lines' in reading['notes'][0]


def test_the_cursor_stays_on_the_data_and_a_search_above_zero():
    project = _project_of(H=_frf())
    fit = fitting.start(project, {'frf': 'H'})
    for outside in (-5.0, 1e6):
        with pytest.raises(ProtocolError, match='outside the 0 to 200 Hz'):
            fitting.act(fit, 'fit.move', {'frequency': outside})
    zeros = Frf(LINES, 0.0 * _frf().ordinate, response_dof=DOFS, reference_dof=['1Z+'] * 4,
                ordinate_dim=['acceleration/force'] * 4)
    silent = fitting.start(_project_of(H=zeros), {'frf': 'H'})
    assert fitting.state(silent)['pending']['frequency'] >= 0.0


def test_one_damping_limit_refused_alike_by_the_row_and_the_hold():
    fit = fitting.start(_project_of(H=_frf()), {'frf': 'H'})
    _confirm_all(fit, 1)
    for bad in (-1.0, 3.0, 0.6, 1e-5):
        with pytest.raises(ProtocolError, match='from 0.0001'):
            fitting.act(fit, 'fit.damping', {'damping': bad})
        with pytest.raises(ProtocolError, match='from 0.0001'):
            fitting.act(fit, 'fit.edit', {'mode': 0, 'damping': bad})
    fitting.act(fit, 'fit.damping', {'damping': 0.5})
    assert fit.session.pending['damping'] == 0.5


def test_a_typed_damping_keeps_the_replay_list_in_step():
    fit = fitting.start(_project_of(H=_frf()), {'frf': 'H'})
    _confirm_all(fit, 3)
    fitting.act(fit, 'fit.edit', {'mode': 1, 'damping': 0.03})
    assert sorted(fit.session.confirmed)[1][1] == 0.03
    fitting.act(fit, 'fit.delete', {'modes': [1]})
    assert len(fit.session.modes) == len(fit.session.confirmed) == 2


def test_a_published_fit_journals_the_line_that_replays_it():
    project = _project_of(H=_frf())
    project.journal.clear()
    fit = fitting.start(project, {'frf': 'H'})
    _confirm_all(fit, 2)
    assert fitting.publish(project, fit, {'name': 'Modes'}) == 'Modes'
    _confirm_all(fit, 1)
    fitting.act(fit, 'fit.refine', {})
    fitting.publish(project, fit, {})
    assert len(project.journal) == 1, 'the line settles as the fit grows'
    line = project.journal[0]
    assert line.startswith("project.fit_modes('H', at=[") and "name='Modes'" in line
    published = project['Modes']
    again = _project_of(H=_frf())
    exec(line, {'project': again})  # noqa: S102
    assert np.allclose(again['Modes'].shape_matrix, published.shape_matrix)
    assert project.provenance['Modes']['verb'] == 'fit_modes'
    project.refresh('Modes')
    assert np.allclose(project['Modes'].shape_matrix, published.shape_matrix)


def test_an_edit_no_call_can_make_journals_that_it_cannot_replay():
    big = ShapeSet([20.0], [0.01], [*DOFS, '5Z+'], [[*PHI[0], 0.7]], mass_unit='kg')
    project = _project_of(H=_frf(), Big=big)
    project.journal.clear()
    fit = fitting.start(project, {'frf': 'H', 'shapes': 'Big'})
    fitting.publish(project, fit, {})
    assert project.journal[-1].startswith('#') and 'not replayable' in project.journal[-1]
    assert 'Big' not in project.provenance


def _noisy_channel(seed=1):
    """Three separated modes with noise on 3Z+, and a coherence that says so."""
    measured = _frf()
    rng = np.random.default_rng(seed)
    measured.ordinate[2] += rng.standard_normal(len(LINES)) + 1j * rng.standard_normal(len(LINES))
    gamma = np.full((4, len(LINES)), 0.98)
    gamma[2] = 0.1
    return _project_of(H=measured, C=MultipleCoherence(LINES, gamma, response_dof=DOFS))


def _fitted(project, **more):
    fit = fitting.start(project, {'frf': 'H', **more})
    _confirm_all(fit)
    return fit.session


@pytest.mark.parametrize('seed', [1, 2, 3])
def test_coherence_keeps_a_noisy_channels_lines_from_being_offered_and_fit(seed):
    project = _noisy_channel(seed)
    weighted = _fitted(project, coherence='C')
    found = [mode['frequency'] for mode in weighted.modes]
    assert found == pytest.approx([20.0, 50.0, 90.0], abs=0.25)
    shapes = np.array([mode['shape'] for mode in weighted.modes])
    plain_found = np.array([mode['frequency'] for mode in _fitted(project, coherence='').modes])
    off = np.abs(np.array(found) - [20.0, 50.0, 90.0]).max()
    assert off < 0.1 * np.abs(plain_found - [20.0, 50.0, 90.0]).max(), 'plain it chases the noise'
    good = [0, 1, 3]
    assert np.abs(np.abs(shapes[:, good]) - np.abs(PHI[:, good])).max() < 0.02


def test_coherence_moves_a_noisy_channels_shape_toward_its_better_lines():
    measured = _frf()
    rng = np.random.default_rng(4)
    bad = np.abs(LINES - 50.0) < 0.6
    measured.ordinate[2, bad] += (rng.standard_normal(bad.sum())
                                  + 1j * rng.standard_normal(bad.sum()))
    gamma = np.full((4, len(LINES)), 0.98)
    gamma[2, bad] = 0.1
    project = _project_of(H=measured, C=MultipleCoherence(LINES, gamma, response_dof=DOFS))
    error = {}
    for label, more in (('plain', {'coherence': ''}), ('weighted', {'coherence': 'C'})):
        fit = fitting.start(project, {'frf': 'H', **more})
        fitting.act(fit, 'fit.move', {'frequency': 50.0})
        fitting.act(fit, 'fit.confirm', {})
        shape = fit.session.modes[0]['shape']
        error[label] = abs(abs(shape[2]) - abs(PHI[1, 2]))
    assert error['weighted'] < 0.5 * error['plain']


def test_coherence_leaves_clean_data_where_it_was_and_a_dip_at_a_peak_does_not_split_it():
    project = _project_of(H=_frf())
    gamma = np.full((4, len(LINES)), 0.999)
    for peak in (20.0, 50.0, 90.0):
        gamma -= 0.09 * np.exp(-((LINES - peak) / 1.0) ** 2)
    project.add('C', MultipleCoherence(LINES, gamma, response_dof=DOFS))
    session = _fitted(project, coherence='C')
    assert [m['frequency'] for m in session.modes] == pytest.approx([20.0, 50.0, 90.0], abs=5e-3)
    assert [m['damping'] for m in session.modes] == pytest.approx([0.01, 0.02, 0.015], abs=1e-4)
    shapes = np.array([mode['shape'] for mode in session.modes])
    assert np.allclose(np.abs(shapes), np.abs(PHI), atol=5e-3)
    assert not session.shape_set().unscaled


def test_a_line_that_is_not_finite_is_left_out_of_the_fit():
    rigid = ShapeSet([0.0, 20.0, 50.0], [0.0, 0.01, 0.02], DOFS, PHI, mass_unit='kg')
    project = _project_of(H=_frf(truth=rigid, power=0, dim='length/force'))
    assert np.isnan(project['H'].ordinate[:, 0]).all()
    fit = fitting.start(project, {'frf': 'H'})
    assert fit.session.frequencies[0] == 0.25
    fitting.act(fit, 'fit.find', {})
    assert fitting.state(fit)['pending']['frequency'] > 0.0


def test_an_frf_of_two_quantities_is_not_fitted_and_the_rows_say_why(project):
    # Brandon, 2026-11-11: a set mixing accelerometers and velocity channels is refused
    frf = project['FRF']
    dims = list(frf.ordinate_dim)
    project['FRF'] = Frf(frf.abscissa, frf.ordinate, response_dof=frf.response_dof,
                         reference_dof=frf.reference_dof,
                         ordinate_dim=['velocity/force', *dims[1:]])
    rows = {row['id']: row for column in action_table(project, ['FRF'], {})['columns']
            for row in column['rows']}
    assert not rows['self.fit']['ready'] and 'a fit takes one quantity' in rows['self.fit']['reason']
    with pytest.raises(ProtocolError, match='a fit takes one quantity'):
        fitting.start(project, {'frf': 'FRF'})


def test_each_mode_carries_the_phase_collinearity_it_was_fitted_from(project, validate):
    # measured on the fit, so a mode adopted from a set has none, and the state says so
    fit = fitting.start(project, {'frf': 'FRF'})
    fitting.act(fit, 'fit.fit', {})
    previewed = fitting.state(fit)
    assert 0.0 < previewed['preview']['mpc'] <= 1.0
    fitting.act(fit, 'fit.confirm', {})
    confirmed = fitting.state(fit)
    validate(frames.to_wire(confirmed)[0], 'fitState')
    assert confirmed['modes'][0]['mpc'] == pytest.approx(previewed['preview']['mpc'])
    name = fitting.publish(project, fit, {})
    edit = fitting.state(fitting.start(project, {'frf': 'FRF', 'shapes': name}))
    validate(frames.to_wire(edit)[0], 'fitState')
    assert edit['modes'][0]['mpc'] is None


def test_a_modes_scale_is_taken_from_the_reference_picked_in_its_row(project, validate):
    """`fit.scale` sets the reference the picked modes take their published scale from; the
    state lists the choices and each mode's, and the set saved carries them."""
    fit = _two_confirmed(project)
    first = fitting.state(fit)
    validate(frames.to_wire(first)[0], 'fitState')
    assert first['scale_references'] == ['101Z+', '110Z+', '1304Z+', '1310Z+']
    assert [m['scale'] for m in first['modes']] == ['', '']
    every = fit.session.shape_set()
    fitting.act(fit, 'fit.scale', {'modes': [0, 1], 'reference': '110Z+'})
    after = fitting.state(fit)
    validate(frames.to_wire(after)[0], 'fitState')
    assert [(m['scale'], m['scale_note']) for m in after['modes']] == [('110Z+', '')] * 2
    published = fit.session.shape_set()
    assert published.scale_reference == ['110Z+', '110Z+']
    assert not np.allclose(published.shape_matrix, every.shape_matrix), \
        'the plate is not exactly reciprocal, so one reference scales it differently'
    fitting.act(fit, 'fit.scale', {'modes': [1], 'reference': ''})
    assert [m['scale'] for m in fitting.state(fit)['modes']] == ['110Z+', '']


def test_the_fit_says_when_a_drive_point_is_negative(project, validate):
    """The plate's drive points are right, so nothing is said until one's records are turned."""
    assert fitting.state(_two_confirmed(project))['drive_points'] == []
    frf = project['FRF']
    for i in range(frf.num_records):
        if frf.reference_dof[i] == '110Z+':
            frf.ordinate[i] = -frf.ordinate[i]
    said = fitting.state(_two_confirmed(project))
    validate(frames.to_wire(said)[0], 'fitState')
    (warning,) = said['drive_points']
    assert warning.startswith('Negative drive point 110Z+ (2 of 2 modes): the force gauge or ')
    assert [m['negative_drive'] for m in said['modes']] == [['110Z+'], ['110Z+']]


def test_a_mode_negative_at_a_drive_point_is_marked_on_its_row_alone(project, validate):
    """One mode of two is not a reversed sensor: its row says it, the line above the table
    does not."""
    fit = _two_confirmed(project)
    assert [m['negative_drive'] for m in fitting.state(fit)['modes']] == [[], []]
    mode = fit.session.modes[1]
    mode['participation'] = mode['participation'].copy()
    mode['participation'][fit.session.references.index('110Z+')] *= -1.0
    said = fitting.state(fit)
    validate(frames.to_wire(said)[0], 'fitState')
    assert [m['negative_drive'] for m in said['modes']] == [[], ['110Z+']]
    assert said['drive_points'] == []


def test_a_scale_refused_for_one_mode_changes_none(project):
    fit = _two_confirmed(project)
    fitting.act(fit, 'fit.scale', {'modes': [1], 'reference': '101Z+'})
    mode = fit.session.modes[0]
    mode['participation'] = mode['participation'].copy()
    mode['participation'][fit.session.references.index('1304Z+')] *= -1.0
    with pytest.raises(ProtocolError, match='cannot take its scale from 1304Z\\+'):
        fitting.act(fit, 'fit.scale', {'modes': [1, 0], 'reference': '1304Z+'})
    assert [m.get('scale_from', '') for m in fit.session.modes] == ['', '101Z+']
    with pytest.raises(ProtocolError, match='"reference", a reference DOF'):
        fitting.act(fit, 'fit.scale', {'modes': [0]})
    with pytest.raises(ProtocolError, match='there is no mode 3'):
        fitting.act(fit, 'fit.scale', {'modes': [2], 'reference': ''})


def test_a_scale_set_through_the_server_is_saved_in_the_project():
    _fit, answer = _through_the_server(('fit.start', {'frf': 'FRF'}), ('fit.confirm', {}),
                                      ('fit.scale', {'modes': [0], 'reference': '1310Z+'}))
    assert answer['fit']['modes'][0]['scale'] == '1310Z+'
    assert 'project' in answer, 'a scale changes the set, which is saved as the fit goes'


def _curves(fit, ending):
    return {s['name']: s for s in fitting.state(fit)['view']['series']
            if s['name'].endswith(ending)}


@pytest.mark.parametrize('indicator', ['cmif', 'qmif'])
def test_the_saved_sets_own_curve_is_drawn_on_request(project, validate, indicator):
    """What the set in the project gives on its own, the curve Mode Indicators draws from the
    set alone, and not the fit's, which also has each reference's participation. One
    reference's records are turned, which the fit absorbs and the set cannot."""
    frf = project['FRF']
    for i in range(frf.num_records):
        if frf.reference_dof[i] == '110Z+':
            frf.ordinate[i] = -frf.ordinate[i]
    fit = _two_confirmed(project)
    fitting.save(project, fit)
    fitting.act(fit, 'fit.indicator', {'indicator': indicator})
    assert not _curves(fit, 'saved set') and fitting.state(fit)['saved_set'] is False
    fitting.act(fit, 'fit.saved_set', {'show': True})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    drawn, label = _curves(fit, 'saved set'), indicator.upper()
    assert state['saved_set'] and list(drawn) == [f'{label} {k}, saved set' for k in (1, 2, 3, 4)]
    assert {s['role'] for s in drawn.values()} == {'tolerance'}
    alone = fitting.resynthesized_indicators(project, 'FRF', None, fit.shapes, None, indicator)
    theirs = {s['name']: s for s in alone['series']}
    for k in (1, 2):
        ours, reading = drawn[f'{label} {k}, saved set'], theirs[f'{label} {k}, synthesized']
        np.testing.assert_allclose(ours['x'], reading['x'])
        np.testing.assert_allclose(ours['y'], reading['y'], rtol=1e-9)
    fitted = _curves(fit, f'{label} 1, synthesized')[f'{label} 1, synthesized']
    assert not np.allclose(fitted['y'], drawn[f'{label} 1, saved set']['y'], rtol=0.01), \
        'the reference turned parts the set alone from the fit'
    fitting.act(fit, 'fit.saved_set', {'show': False})
    assert not _curves(fit, 'saved set')
    with pytest.raises(ProtocolError, match='"show", true or false'):
        fitting.act(fit, 'fit.saved_set', {})


def test_the_saved_sets_curve_is_of_the_set_as_last_saved(project):
    """A mode confirmed, a scale and a mode taken back each change the set, and so the curve;
    a preview, which is not in the set, does not."""
    fit = _two_confirmed(project)
    fitting.act(fit, 'fit.saved_set', {'show': True})
    assert not _curves(fit, 'saved set'), 'nothing is saved yet'
    seen = []
    for method, params in (('fit.refine', {}),
                           ('fit.scale', {'modes': [0, 1], 'reference': '110Z+'}),
                           ('fit.delete', {'modes': [1]})):
        fitting.act(fit, method, params)
        fitting.save(project, fit)
        seen.append(np.array(_curves(fit, 'saved set')['CMIF 1, saved set']['y']))
    assert not np.allclose(seen[0], seen[1]) and not np.allclose(seen[1], seen[2])
    fitting.act(fit, 'fit.find', {})
    fitting.act(fit, 'fit.fit', {})
    assert fitting.state(fit)['preview'] is not None
    np.testing.assert_array_equal(_curves(fit, 'saved set')['CMIF 1, saved set']['y'], seen[2])
    fitting.act(fit, 'fit.delete', {'modes': [0]})
    fitting.save(project, fit)
    assert fit.shapes is None and fit.saved is None and not _curves(fit, 'saved set')


@pytest.mark.parametrize('complex_modes', [False, True])
def test_edit_fit_draws_the_set_it_was_started_from(complex_modes):
    """Before any change the saved set is the one picked, real or complex, and drawing it
    leaves the fit's own modes alone."""
    truth = _modes()
    project = _project_of(FRF=_frf(truth=truth))
    made = project.fit_modes('FRF', limit=3, complex_modes=complex_modes)
    fit = fitting.start(project, {'frf': 'FRF', 'shapes': made})
    before = [mode['participation'].copy() for mode in fit.session.modes]
    fitting.act(fit, 'fit.saved_set', {'show': True})
    drawn = _curves(fit, 'saved set')['CMIF 1, saved set']
    alone = fitting.resynthesized_indicators(project, 'FRF', None, made, None, 'cmif')
    reading = next(s for s in alone['series'] if s['name'] == 'CMIF 1, synthesized')
    np.testing.assert_allclose(drawn['y'], reading['y'], rtol=1e-9)
    for mode, was in zip(fit.session.modes, before):
        np.testing.assert_array_equal(mode['participation'], was)


def test_only_the_measurement_sets_the_range_of_the_fits_plot(project, validate):
    """A synthesis from modes with no rigid-body modes or residuals falls toward zero at low
    frequency; ranged on it, the plot's floor would sit decades under the measurement. Every
    curve the fit draws from its model goes out with autoscale False, and the measured
    singular values alone set the range, here and on Mode Indicators with a shape set."""
    fit = _two_confirmed(project)
    fitting.save(project, fit)
    fitting.act(fit, 'fit.residual', {'show': True})
    fitting.act(fit, 'fit.saved_set', {'show': True})
    fitting.act(fit, 'fit.fit', {})
    state = fitting.state(fit)
    validate(frames.to_wire(state)[0], 'fitState')
    series = {s['name']: s for s in state['view']['series']}
    model = {name for name in series if name.endswith((', synthesized', ', residual', ', saved set'))
             or name == 'Pending mode'}
    assert {'CMIF 1, synthesized', 'CMIF 1, residual', 'CMIF 1, saved set', 'Pending mode'} <= model
    assert {name for name, s in series.items() if s.get('autoscale') is False} == model
    assert all('autoscale' not in series[name] for name in series if name not in model)
    alone = fitting.resynthesized_indicators(project, 'FRF', None, fit.shapes, None, 'cmif')
    synthesized = [s for s in alone['series'] if 'follows' in s]
    assert synthesized and all(s['autoscale'] is False for s in synthesized)
    assert all('autoscale' not in s for s in alone['series'] if 'follows' not in s)


def test_the_saved_set_is_asked_for_through_the_server():
    _fit, answer = _through_the_server(('fit.start', {'frf': 'FRF'}), ('fit.confirm', {}),
                                      ('fit.saved_set', {'show': True}))
    assert answer['fit']['saved_set'] is True
    assert 'CMIF 1, saved set' in [s['name'] for s in answer['fit']['view']['series']]
    assert 'project' not in answer, 'drawing it changes nothing in the project'
