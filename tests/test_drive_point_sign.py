"""Negative drive points: a reversed force gauge or accelerometer, which turns the sign of
every mode at its drive point.

The plant is the close-modes one, whose drive points are positive, with a sensor turned
around. The fit's own shapes survive that, so nothing else on the fitting screen says it.
"""

from __future__ import annotations

import numpy as np
import pytest
from test_modal_fit_close_modes import BOUNDS, DRIVES, _plant

from hertzforge.core.data import Frf
from hertzforge.core.modal_fit import (
    DrivePointSign,
    ModalFitSession,
    drive_point_signs,
    drive_point_warnings,
)

MOTIONS = ('length/force', 'velocity/force', 'acceleration/force')


def _frf(gauges=(), accelerometers=(), power=2, dim=None, noise=0.0):
    """The plant's FRFs with the sensors named turned around."""
    truth, frf = _plant()
    responses, references = list(frf.response_dof), list(frf.reference_dof)
    turned = np.array([(-1.0 if k in gauges else 1.0) * (-1.0 if j in accelerometers else 1.0)
                       for j, k in zip(responses, references)])
    values = truth.synthesize_frf(frf.abscissa, responses, references, power=power)
    values = values * turned[:, None]
    rng = np.random.default_rng(7)
    values = values + noise * np.abs(values).max() * (
        rng.standard_normal(values.shape) + 1j * rng.standard_normal(values.shape))
    return Frf(frf.abscissa, values, response_dof=responses, reference_dof=references,
               ordinate_dim=MOTIONS[power] if dim is None else dim)


def _fit(frf, complex_modes=False, records=None):
    session = ModalFitSession(frf, records, complex_modes=complex_modes)
    for _ in range(5):
        session.suggest(BOUNDS)
        session.confirm()
    return session


def _negative(signs):
    return [sign.name.partition('/')[0] for sign in signs if sign.negative]


@pytest.mark.parametrize('power', [0, 1, 2])
def test_a_reversed_sensor_is_negative_at_every_peak_and_no_other_drive_point_is(power):
    """Receptance, mobility and accelerance each have their own sign at resonance."""
    for turned in ({'gauges': ['202Z+']}, {'accelerometers': ['202Z+']}):
        signs = drive_point_signs(_frf(power=power, **turned))
        assert [sign.name for sign in signs] == [f'{dof}/{dof}' for dof in DRIVES]
        assert all(sign.judged for sign in signs)
        assert _negative(signs) == ['202Z+'] and signs[1].negative == signs[1].judged
    assert not _negative(drive_point_signs(_frf(power=power)))
    # both turned around read positive again: the drive point cannot see that pair
    assert not _negative(drive_point_signs(_frf(['202Z+'], ['202Z+'], power=power)))


def test_the_sign_is_read_in_the_directions_the_dofs_are_written_with():
    """An accelerometer opposite the force, written so, is not reversed."""
    _truth, plain = _plant()
    one = next(i for i in range(plain.num_records)
               if plain.response_dof[i] == plain.reference_dof[i] == '202Z+')
    for response, value, negative in (('202Z-', -1.0, 0), ('202Z-', 1.0, 2), ('202Z+', -1.0, 2)):
        frf = Frf(plain.abscissa, value * np.asarray(plain.ordinate[[one]]),
                  response_dof=[response], reference_dof=['202Z+'],
                  ordinate_dim='acceleration/force')
        (sign,) = drive_point_signs(frf)
        assert (sign.negative, sign.judged) == (negative, 2)


def test_noise_neither_trips_the_warning_nor_counts_a_peak_twice():
    clean, noisy = drive_point_signs(_frf()), drive_point_signs(_frf(noise=0.003))
    assert not _negative(noisy)
    assert all(0 < n.judged <= c.judged for c, n in zip(clean, noisy))
    rng = np.random.default_rng(0)
    values = rng.standard_normal((50, 3200)) + 1j * rng.standard_normal((50, 3200))
    dofs = [f'{k}X+' for k in range(50)]
    signs = drive_point_signs(Frf(0.5 * np.arange(3200), values, response_dof=dofs,
                                  reference_dof=dofs, ordinate_dim='acceleration/force'))
    assert [sign.judged for sign in signs] == [0] * 50


def test_a_record_with_nothing_to_read_is_not_judged():
    """Dead, constant and all-NaN channels, and quantities whose sign says nothing."""
    f = np.arange(0.0, 500.0)
    values = np.array([np.zeros(500), np.ones(500), np.full(500, np.nan)], complex)
    dofs = ['1X+', '2X+', '3X+']
    signs = drive_point_signs(Frf(f, values, response_dof=dofs, reference_dof=dofs,
                                  ordinate_dim='acceleration/force'))
    assert [(sign.negative, sign.judged) for sign in signs] == [(0, 0)] * 3
    volts = _frf(['202Z+'], dim='acceleration/voltage')
    assert [sign.judged for sign in drive_point_signs(volts)] == [0, 0, 0]
    assert _fit(volts).drive_point_signs() == []
    # peaks in phase with the force are not resonances of this quantity
    frf = _frf()
    frf.ordinate[:] = 1j * frf.ordinate
    assert [sign.judged for sign in drive_point_signs(frf)] == [0, 0, 0]
    # lost lines leave the rest
    frf = _frf(['202Z+'])
    whole = drive_point_signs(frf)
    frf.ordinate[:, 40::100] = np.nan
    assert drive_point_signs(frf) == whole


@pytest.mark.parametrize('complex_modes', [False, True])
def test_a_fit_counts_the_modes_each_drive_point_is_negative_at(complex_modes):
    """As confirmed and after Refine; the drive points with nothing wrong stay at none."""
    session = _fit(_frf(['202Z+']), complex_modes)
    for _ in range(2):
        signs = session.drive_point_signs()
        assert [sign.name for sign in signs] == DRIVES
        assert [sign.negative for sign in signs] == [0, 5, 0]
        assert signs[1].judged == 5 and signs[1].reversed
        session.refine_residues()
    assert [s.negative for s in _fit(_frf(), complex_modes).drive_point_signs()] == [0, 0, 0]


def test_every_drive_point_reversed_is_said_though_the_shapes_come_out_right():
    """The case no shape, MAC or CMIF shows: the published set resynthesizes 180 degrees out."""
    frf = _frf(DRIVES)
    session = _fit(frf)
    assert all(sign.reversed for sign in session.drive_point_signs())
    shapes = session.shape_set()
    at = int(np.argmin(np.abs(frf.abscissa - 418.0)))
    one = next(i for i in range(frf.num_records)
               if frf.response_dof[i] == frf.reference_dof[i] == '203Z+')
    back = shapes.synthesize_frf(frf.abscissa, frf.response_dof, frf.reference_dof, power=2)
    assert np.real(frf.ordinate[one, at] * np.conj(back[one, at])) < 0.0
    (said,) = drive_point_warnings(session.drive_point_signs())
    assert said.startswith('Negative drive points 201Z+ (5 of 5 modes), 202Z+ (5 of 5 modes), ')


def test_a_set_opened_by_edit_fit_still_shows_its_reversed_drive_point():
    frf = _frf(['202Z+'])
    session = ModalFitSession(frf)
    session.adopt(_fit(frf).shape_set())
    assert _negative(session.drive_point_signs()) == ['202Z+']


def test_a_drive_point_near_a_node_is_not_counted():
    """Its residue's sign is the noise's, so a mode it hardly moves in is left out."""
    session = _fit(_frf())
    before = session.drive_point_signs()[0]
    mode = session.modes[0]
    at, k = session.coordinate.index('201Z+'), session.references.index('201Z+')
    mode['participation'][k] = -mode['participation'][k]
    assert session.drive_point_signs()[0].negative == 1
    mode['shape'][at] = 0.05 * np.abs(mode['shape']).max() * np.sign(mode['shape'][at])
    after = session.drive_point_signs()[0]
    assert (after.negative, after.judged) == (0, before.judged - 1)


def test_each_mode_names_the_drive_points_it_is_negative_at():
    """A reversed sensor marks every mode at its drive point; one mode's wrong residue marks
    that mode alone, and a mode whose drive point is near its node is not marked."""
    reversed_ = _fit(_frf(['202Z+']))
    assert reversed_.negative_drive_points() == [['202Z+']] * 5
    session = _fit(_frf())
    assert session.negative_drive_points() == [[]] * 5
    mode = session.modes[2]
    at, k = session.coordinate.index('201Z+'), session.references.index('201Z+')
    mode['participation'][k] = -mode['participation'][k]
    assert session.negative_drive_points() == [[], [], ['201Z+'], [], []]
    assert [s.negative for s in session.drive_point_signs()] == [1, 0, 0]
    mode['shape'][at] = 0.05 * np.abs(mode['shape']).max() * np.sign(mode['shape'][at])
    assert session.negative_drive_points() == [[]] * 5


def test_a_fit_on_records_of_no_known_sign_marks_no_mode():
    session = _fit(_frf(['202Z+'], dim='acceleration/voltage'))
    assert session.negative_drive_points() == [[]] * 5


def test_the_warning_tells_a_reversed_sensor_from_a_few_bad_modes():
    assert drive_point_warnings([DrivePointSign('1Z+', 0, 5, 'modes'),
                                 DrivePointSign('2Z+', 0, 0, 'modes')]) == []
    reversed_, some = drive_point_warnings([DrivePointSign('1Z+', 1, 5, 'modes'),
                                            DrivePointSign('2Z+', 1, 1)])
    assert reversed_.startswith('Negative drive point 2Z+ (1 of 1 peak): the force gauge')
    assert 'probably reversed' in reversed_
    assert some.startswith('Negative drive point 1Z+ (1 of 5 modes): ')
    assert 'near a node' in some and 'probably reversed' not in some


def test_records_that_do_not_say_what_they_measure_are_read_as_the_fit_reads_them():
    (said,) = drive_point_warnings(drive_point_signs(_frf(['202Z+'], dim='unknown')))
    assert said.endswith('(read as acceleration per force, which the records do not say)')
    (known,) = drive_point_warnings(drive_point_signs(_frf(['202Z+'])))
    assert 'read as' not in known
