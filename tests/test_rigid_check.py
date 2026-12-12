"""A geometry checked against the rigid motion its sensors measured
(`core.rigid_check`), on the layouts `test_motion_geometry` makes."""

import numpy as np
import pytest
from scipy.optimize import brentq
from test_motion_geometry import RATE, Layout

from hertzforge import Project
from hertzforge.core import rigid_check as rc
from hertzforge.core.data import TimeComparison, TimeHistory
from hertzforge.core.filters import Filtering

BAND = (8.0, 60.0)


@pytest.fixture(scope='module')
def layout():
    return Layout()


@pytest.fixture(scope='module')
def measured(layout):
    return layout.history()


@pytest.fixture(scope='module')
def geometry(layout):
    return layout.geometry()


def changed(history, change, **fields):
    """`history` with its samples as `change` leaves them."""
    rows = np.array(history.ordinate, dtype=float)
    change(rows)
    given = {'response_dof': list(history.response_dof), 'ordinate_dim': 'acceleration',
             'ordinate_unit': 'm/s**2', **fields}
    return TimeHistory(history.abscissa, rows, **given)


def by_dof(check):
    return {one.dof: one for one in check.channels}


@pytest.mark.parametrize('seed', [1, 2, 3])
def test_the_true_geometry_gives_every_channel_back(layout, geometry, seed):
    """Under the default thresholds no channel of a rigid body on its own geometry is said
    to be off, whatever the noise drawn."""
    check = rc.rigid_check(layout.history(seed=seed), geometry, BAND)
    assert len(check.channels) == len(check.scored) == 24
    assert [one.dof for one in check.channels] == layout.dofs
    assert min(one.trac for one in check.scored) > 0.99
    assert max(abs(one.strac - 1.0) for one in check.scored) < 0.03
    assert not any(one.off or one.reason for one in check.channels)
    assert all(one.fitted for one in check.channels)
    assert check.motions == 6 and check.rigid > 0.999
    # three rotations as strong as the translations, 0.3 m out
    assert 0.4 < check.rotation < 0.8
    assert check.band == BAND and check.notes == ()
    assert isinstance(check.comparison, TimeComparison)
    assert check.comparison.pairs[3] == [rc.MEASURED, 3, rc.RIGID, 3]
    assert check.comparison.response_dof[6:8] == [layout.dofs[3]] * 2


def test_a_wrong_sensitivity_and_a_reversed_polarity_are_found_and_only_they(
        layout, measured, geometry):
    """A channel a fifth high keeps its TRAC and has an sTRAC of 1.2; a reversed one an
    sTRAC of minus one. The fit is made again without them, so no other channel is said to
    be off because of them."""
    def spoil(rows):
        rows[3] *= 1.2
        rows[7] *= -1.0

    check = rc.rigid_check(changed(measured, spoil), geometry, BAND)
    scores = by_dof(check)
    high, reversed_one = scores[layout.dofs[3]], scores[layout.dofs[7]]
    assert high.trac > 0.99 and high.strac == pytest.approx(1.2, abs=0.01)
    assert high.off == 'reads 1.20 times what the others give'
    assert reversed_one.trac > 0.99 and reversed_one.strac == pytest.approx(-1.0, abs=0.01)
    assert reversed_one.off == 'reversed' and reversed_one.correlation < -0.99
    assert not high.fitted and not reversed_one.fitted
    assert [one.dof for one in check.channels if one.off] == [layout.dofs[3], layout.dofs[7]]
    rest = [one for one in check.channels if one.dof not in (layout.dofs[3], layout.dofs[7])]
    assert all(one.fitted for one in rest)
    assert max(abs(one.strac - 1.0) for one in rest) < 0.03
    assert check.notes == (('left out of the fit that predicts the others, and scored against '
                           f'it: {layout.dofs[3]}, {layout.dofs[7]}'),)


def test_each_channel_is_predicted_by_the_others_alone(layout, measured, geometry):
    """The prediction of a channel is the rigid fit of every other channel, read at it: the
    same as fitting again without it. What is fitted is the history through its filter."""
    check = rc.rigid_check(measured, geometry, BAND)
    assert all(one.fitted for one in check.channels)
    lines = layout.lines()
    rows = np.asarray(measured.filter(Filtering(low=BAND[0], high=BAND[1])).ordinate)
    for k in (0, 10, 23):
        others = [row for row in range(len(lines)) if row != k]
        motion = np.linalg.lstsq(lines[others], rows[others], rcond=None)[0]
        station = check.channels[k].station
        assert np.allclose(check.comparison.ordinate[2 * station + 1], lines[k] @ motion,
                           atol=1e-9 * np.abs(rows).max())
        assert np.array_equal(check.comparison.ordinate[2 * station], rows[k])
    hat = lines @ np.linalg.pinv(lines)
    assert np.allclose([one.leverage for one in check.channels], np.diag(hat))


def test_a_sensor_in_the_wrong_place_stands_out(layout, measured):
    """A sensor the geometry has 50 mm from where it is: the channel of it the rotation
    moves most is not what the others give, and no channel of another sensor is said."""
    moved = Layout()
    moved.position[20] = moved.position[20] + np.array([0.05, 0.0, 0.0])
    check = rc.rigid_check(measured, moved.geometry(), BAND)
    off = [one for one in check.channels if one.off]
    assert off and {one.dof[:2] for one in off} == {'20'}
    assert all('is not what the others give' in one.off for one in off)
    assert all(one.trac > 0.98 for one in check.scored)   # TRAC alone would not have said it


def test_dead_constant_and_nan_channels_are_named_and_not_scored(layout, measured, geometry):
    def spoil(rows):
        rows *= 1e3     # dead is against the strongest channel, whatever the unit's size
        rows[0] = 0.0
        rows[1] = 3.0
        rows[2, 100] = np.nan
        rows[4] *= 1e-7

    check = rc.rigid_check(changed(measured, spoil), geometry, BAND)
    scores = by_dof(check)
    assert scores[layout.dofs[4]].reason == 'does not move in the band'
    assert scores[layout.dofs[4]].trac is None
    assert scores[layout.dofs[0]].reason == 'does not move in the band'
    assert scores[layout.dofs[1]].reason == 'does not move in the band'
    assert scores[layout.dofs[2]].reason == 'holds a sample that is not a number'
    for dof in layout.dofs[:3]:
        assert scores[dof].trac is None and scores[dof].station is None
        assert not scores[dof].off and not scores[dof].fitted
    assert len(check.scored) == 20 and not any(one.off for one in check.channels)
    # not filtered, a constant channel is still one that does not move
    plain = by_dof(rc.rigid_check(changed(measured, spoil), geometry, (None, None)))
    assert plain[layout.dofs[1]].reason == plain[layout.dofs[0]].reason == 'does not move'
    with pytest.raises(ValueError, match='the channels do not move in the band'):
        rc.rigid_check(changed(measured, lambda rows: rows.fill(0.0)), geometry, BAND)


def test_the_ends_where_the_filter_settles_are_not_scored(layout, measured, geometry,
                                                          monkeypatch):
    """The filter rings at both ends of a record that holds much above the band, and the
    ringing is not rigid: eight periods of the band's lower edge are left out at each end."""
    check = rc.rigid_check(measured, geometry, BAND)
    clock = measured.abscissa
    # to the sample: the one a second in is scored, and the one a second from the end
    assert check.comparison.start == clock[1024] == 1.0
    assert check.comparison.stop == clock[-1025]
    # either edge alone is a filter too, and settles by that edge
    low_pass = rc.rigid_check(measured, geometry, (None, 60.0))
    assert low_pass.band == (None, 60.0)
    assert low_pass.comparison.start == pytest.approx(clock[0] + 8.0 / 60.0, abs=1 / RATE)
    assert min(one.trac for one in low_pass.scored) > 0.99
    assert rc.rigid_check(measured, geometry, (0.0, 60.0)).band == (None, 60.0)
    high_pass = rc.rigid_check(measured, geometry, (20.0, None))
    assert high_pass.comparison.start == pytest.approx(clock[0] + 0.4, abs=1 / RATE)
    assert min(one.trac for one in high_pass.scored) < 0.5, 'the modes above are not rigid'
    # a band narrower than its lower edge settles by its width
    narrow = rc.rigid_check(measured, geometry, (20.0, 24.0))
    assert narrow.comparison.start == pytest.approx(clock[0] + 2.0, abs=1 / RATE)
    whole = rc.rigid_check(measured, geometry, (None, None))
    assert (whole.comparison.start, whole.comparison.stop) == (clock[0], clock[-1])
    assert whole.band == (None, None)
    monkeypatch.setattr(rc, 'SETTLING', 0.0)
    rung = rc.rigid_check(measured, geometry, BAND)
    assert min(one.trac for one in rung.scored) < 0.9, 'the ends do ring'


def test_with_no_band_it_reads_the_band_the_rigid_motion_stands_clear_in(layout, measured,
                                                                          geometry):
    """No band given is the band Infer Geometry chooses: the lowest run of bands in which six
    motions stand clear. It starts at the record's first lines, where a high-pass would ring
    for longer than the record, so it is read as a low-pass at its upper edge."""
    check = rc.rigid_check(measured, geometry)
    bands = check.bands
    assert check.chosen and bands.clear == 6
    assert bands.band[0] == bands.bands[0] and 30.0 < bands.band[1] < 310.0, 'below the modes'
    assert check.band == (None, bands.band[1])
    assert check.comparison.start == pytest.approx(measured.abscissa[0] + 8.0 / bands.band[1],
                                                   abs=1 / RATE)
    assert min(one.trac for one in check.scored) > 0.99
    assert not any(one.off for one in check.channels)
    # the singular values are drawn whatever band is read; a band given is not chosen
    given = rc.rigid_check(measured, geometry, BAND)
    assert not given.chosen and given.bands.values.shape == bands.values.shape
    # the record's length, not where its clock starts, decides whether the lower edge settles
    later = TimeHistory(10000.0 + np.asarray(measured.abscissa), measured.ordinate,
                        response_dof=list(measured.response_dof),
                        ordinate_dim='acceleration', ordinate_unit='m/s**2')
    assert rc.rigid_check(later, geometry).band == check.band
    # with nothing but noise no motion stands clear, and the lowest band is read
    noise = layout.history(motions=(0.0,) * 6, bending=0.0, noise=1.0)
    murk = rc.rigid_check(noise, geometry).bands
    assert murk.clear == 0 and murk.band[0] == murk.bands[0]


def test_a_chosen_lower_edge_is_kept_where_the_filter_settles():
    """Eight periods of the narrower of the lower edge and the width, at each end, within a
    quarter of the record."""
    assert rc._settled((5.0, 80.0), 24.0) == (5.0, 80.0)
    assert rc._settled((5.0, 80.0), 6.0) == (None, 80.0)
    assert rc._settled((5.0, 6.0), 24.0) == (None, 6.0), 'a band of 1 Hz settles in 8 s'
    assert rc._settled((5.0, 7.0), 64.0) == (5.0, 7.0)
    assert rc._settled((0.0625, 80.0), 24.0) == (None, 80.0)
    assert rc.lowest_edge(24.0) == pytest.approx(4.0 / 3.0)
    assert rc._settled((4.0 / 3.0, 80.0), 24.0) == (4.0 / 3.0, 80.0)


def test_with_no_band_a_dead_or_nan_channel_is_left_out_of_the_choice(layout, measured,
                                                                      geometry):
    def spoil(rows):
        rows[0] = 0.0
        rows[2, 100] = np.nan

    check = rc.rigid_check(changed(measured, spoil), geometry)
    scores = by_dof(check)
    assert check.chosen and check.bands.clear == 6
    assert scores[layout.dofs[0]].reason == 'does not move in the band'
    assert scores[layout.dofs[2]].reason == 'holds a sample that is not a number'
    with pytest.raises(ValueError, match='every channel holds a sample that is not a number'):
        rc.rigid_check(changed(measured, lambda rows: rows.fill(np.nan)), geometry)


def test_a_record_too_short_for_its_band_is_refused(layout, measured, geometry):
    short = TimeHistory(measured.abscissa[:1500], np.asarray(measured.ordinate)[:, :1500],
                        response_dof=list(measured.response_dof),
                        ordinate_dim='acceleration', ordinate_unit='m/s**2')
    with pytest.raises(ValueError, match=r'the record is 1.46 s long and the filter takes 1 s '
                                         r'to settle at each end, which leaves nothing to score'):
        rc.rigid_check(short, geometry, BAND)

    def first(count, start=0.0):
        return TimeHistory(start + measured.abscissa[:count],
                           np.asarray(measured.ordinate)[:, :count],
                           response_dof=list(measured.response_dof),
                           ordinate_dim='acceleration', ordinate_unit='m/s**2')

    # two samples are a stretch to score, and one is not
    two = rc.rigid_check(first(2050), geometry, BAND)
    assert (two.comparison.start, two.comparison.stop) == (1.0, 1025 / RATE)
    with pytest.raises(ValueError, match='the record is 2 s long'):
        rc.rigid_check(first(2049), geometry, BAND)
    with pytest.raises(ValueError, match='the record is 1.46 s long'):
        rc.rigid_check(first(1500, start=100.0), geometry, BAND)
    with pytest.raises(ValueError):   # an edge at the Nyquist frequency
        rc.rigid_check(measured, geometry, (8.0, RATE / 2))


def test_a_record_that_does_not_start_at_zero(layout, geometry):
    check = rc.rigid_check(layout.history(start=100.0), geometry, BAND)
    assert check.comparison.abscissa[0] == 100.0
    assert check.comparison.start == pytest.approx(101.0, abs=1 / RATE)
    assert not any(one.off for one in check.channels)


def test_a_table_test_says_it_hardly_turns_and_does_not_judge_faint_channels(layout, geometry):
    """One drive along X with no rocking: the scores say little of where a sensor is, and a
    channel across the drive reads mostly what the structure does besides."""
    check = rc.rigid_check(layout.table_test(0), geometry, BAND)
    assert check.rotation < rc.TURNS_LITTLE
    assert check.notes[-1].startswith('the structure hardly turns in the band: rotation is ')
    assert check.notes[-1].endswith('say little of where it is')
    faint = [one for one in check.channels if one.reason]
    assert faint and all(one.level < rc.FAINT and one.trac is not None for one in faint)
    assert all('too little to judge it by' in one.reason for one in faint)
    assert not any(one.off for one in check.channels), 'the geometry is the true one'
    lowest = min(check.scored, key=lambda one: one.trac)
    assert lowest.trac < rc.TRAC_LOW and lowest.reason, 'a faint channel does score low'


def test_channels_the_geometry_does_not_hold_are_left_out_by_name(layout, measured):
    some = layout.geometry(nodes=layout.nodes[:9])
    check = rc.rigid_check(measured, some, BAND)
    assert [one.dof for one in check.channels] == [d for d in layout.dofs if d[:3] not in
                                                   ('100', '110')]
    assert check.notes == ('not at a node of the geometry, and left out: 100X+, 110Y+',)
    # four are named, and more are counted
    four = rc.rigid_check(measured, layout.geometry(nodes=[n for n in layout.nodes
                                                           if n not in (70, 100, 110)]), BAND)
    assert four.notes[0] == ('not at a node of the geometry, and left out: 70Y+, 70Z+, 100X+, '
                             '110Y+')
    five = rc.rigid_check(measured, layout.geometry(nodes=layout.nodes[:7]), BAND)
    assert five.notes[0] == ('not at a node of the geometry, and left out: 80X+, 80Z+, 90Z+, '
                             '100X+ and others')
    other = Layout()
    other.nodes = [node + 1 for node in other.nodes]
    other.position = {node + 1: xyz for node, xyz in other.position.items()}
    other.frame = {node + 1: frame for node, frame in other.frame.items()}
    with pytest.raises(ValueError, match='none of the channels is at a node of the geometry'):
        rc.rigid_check(measured, other.geometry(), BAND)


def test_what_cannot_be_read_one_way_is_refused(layout, measured, geometry):
    rows = np.asarray(measured.ordinate, dtype=float)
    twice = TimeHistory(measured.abscissa, np.vstack([rows, rows[:1]]),
                        response_dof=[*measured.response_dof, measured.response_dof[0]],
                        ordinate_dim='acceleration', ordinate_unit='m/s**2')
    with pytest.raises(ValueError, match='10X\\+ has more than one record, each a capture of '
                                         'its own: pick the records of one capture'):
        rc.rigid_check(twice, geometry, BAND)
    # the records picked are what is read: without the repeat it is one capture
    assert len(rc.rigid_check(twice, geometry, BAND, records=range(24)).scored) == 24
    mixed = TimeHistory(measured.abscissa, rows, response_dof=list(measured.response_dof),
                        ordinate_dim=['acceleration'] * 23 + ['velocity'],
                        ordinate_unit=['m/s**2'] * 23 + ['m/s'])
    with pytest.raises(ValueError, match='a rigid motion is read in one quantity'):
        rc.rigid_check(mixed, geometry, BAND)


def test_too_few_channels_to_check_one_against_the_others():
    six = Layout(kinds=('XYZ', 'XY', 'Z'))
    with pytest.raises(ValueError, match='6 channels on the geometry, reading 6 of the rigid '
                                         'motions: each channel is checked against the others, '
                                         'so at least 7 are needed'):
        rc.rigid_check(six.history(), six.geometry(), BAND)
    with pytest.raises(ValueError, match='1 channel on the geometry, reading 1 of the rigid '
                                         'motions: .* so at least 2 are needed'):
        rc.rigid_check(six.history(), six.geometry(), BAND, records=[0])
    # seven: six motions and one to spare, which only some of them share
    seven = Layout(kinds=('XYZ', 'XYZ', 'X'))
    check = rc.rigid_check(seven.history(), seven.geometry(), BAND)
    alone = [one for one in check.channels if one.reason]
    assert alone and all(one.reason == 'no other channel reads the motion it reads'
                         and one.trac is None for one in alone)
    assert len(check.scored) == 7 - len(alone)
    assert check.notes == (
        ('the 7 channels are only 1 more than the 6 rigid motions they read: one that is off '
        'cannot be told from the ones it pulls with it'),
        ('the other channels fix little of the motion read here, so the scores here rest on '
        'little: 10Z+, 20X+, 20Z+'))
    # none can be left out of the fit: with six, no channel is checked against the others
    spoiled = rc.rigid_check(changed(seven.history(), lambda rows: rows[1].__imul__(2.0),
                                     response_dof=list(seven.dofs)), seven.geometry(), BAND)
    assert all(one.fitted for one in spoiled.channels)
    assert len(spoiled.scored) == len(check.scored)


def test_sensors_in_a_line_read_five_motions():
    """Sensors in a line do not see the rotation about it."""
    line = Layout(kinds=('XYZ', 'XYZ', 'XYZ', 'XYZ'))
    for k, node in enumerate(line.nodes):
        line.position[node] = np.array([0.1 * k, 0.0, 0.0])
    check = rc.rigid_check(line.history(motions=(1.0, 0.8, 0.6, 0.0, 2.5, 2.0)),
                           line.geometry(), BAND)
    assert check.motions == 5
    assert check.notes[0].startswith('the sensors read 5 of the six rigid motions')
    assert len(check.scored) == 12 and not any(one.off for one in check.channels)


def test_a_simulated_history_gives_a_simulated_comparison(layout, measured, geometry):
    simulated = changed(measured, lambda rows: None)
    simulated.source = 'SIM'
    assert rc.rigid_check(simulated, geometry, BAND).comparison.source == 'SIM'
    assert rc.rigid_check(measured, geometry, BAND).comparison.source is None


def test_the_project_checks_a_history_and_adds_nothing(layout, measured, geometry):
    project = Project()
    project.add('Run', changed(measured, lambda rows: None))
    with pytest.raises(ValueError, match='Run is on no geometry: name the geometry'):
        project.rigid_body_check('Run', band=BAND)
    project.add('Layout', geometry)
    journal = list(project.journal)
    check = project.rigid_body_check('Run', 'Layout', band=BAND)
    assert len(check.scored) == 24 and not any(one.off for one in check.channels)
    assert list(project) == ['Run', 'Layout'] and project.journal == journal
    # the geometry the history is drawn on, when none is named
    project.link('Run', 'Layout')
    again = project.rigid_body_check('Run', band=BAND, records=range(12))
    assert [one.dof for one in again.channels] == layout.dofs[:12]
    with pytest.raises(TypeError, match='Layout is not a time history'):
        project.rigid_body_check('Layout', 'Layout')
    with pytest.raises(TypeError, match='Run is not a geometry'):
        project.rigid_body_check('Run', 'Run')


def middled(layout):
    """[d, (r - the middle of the sensors) x d] per channel."""
    about = Layout()
    middle = np.mean([layout.position[node] for node in layout.nodes], axis=0)
    about.position = {node: layout.position[node] - middle for node in layout.nodes}
    return about.lines()


def test_the_rigid_part_and_the_rotation_are_what_a_fit_by_hand_gives(layout, geometry):
    """Against a least-squares fit made here: the share of the channels' mean square the
    six motions give back, and how much of that rigid motion at the sensors is rotation
    about their middle."""
    history = layout.history(noise=0.03, bending=0.0)
    check = rc.rigid_check(history, geometry, (None, None))
    assert all(one.fitted for one in check.channels) and check.notes == ()
    lines = middled(layout)
    rows = np.asarray(history.ordinate, dtype=float)
    motion = np.linalg.lstsq(lines, rows, rcond=None)[0]
    given = lines @ motion
    assert check.rigid == pytest.approx(1.0 - np.sum((rows - given) ** 2) / np.sum(rows ** 2),
                                        rel=1e-9)
    assert 0.99 < check.rigid < 0.9999, 'the noise is not rigid'
    turning = lines[:, 3:] @ motion[3:]
    assert check.rotation == pytest.approx(np.sqrt(np.sum(turning ** 2) / np.sum(given ** 2)),
                                           rel=1e-9)
    for k in (0, 13):
        one = check.channels[k]
        left = rows[k] - check.comparison.ordinate[2 * one.station + 1]
        assert one.residual == pytest.approx(np.sqrt(np.mean(left ** 2) / np.mean(rows[k] ** 2)))
        assert one.level == pytest.approx(
            np.sqrt(np.mean(check.comparison.ordinate[2 * one.station + 1] ** 2))
            / max(np.sqrt(np.mean(check.comparison.ordinate[2 * other.station + 1] ** 2))
                  for other in check.channels))


@pytest.mark.parametrize('seed', [1, 2, 3])
def test_noise_on_every_channel_is_not_called_an_error(layout, geometry, seed):
    """A tenth of the motion in noise on every channel: the quieter channels are less like
    what the others give them, more than a tenth of several is not given, and none stands
    out from the rest. No channel is said to be off, and none is left out of the fit."""
    check = rc.rigid_check(layout.history(noise=0.1, bending=0.0, seed=seed), geometry,
                           (None, None))
    assert max(one.residual for one in check.scored) > rc.NOT_GIVEN
    assert not any(one.off for one in check.channels)
    assert all(one.fitted for one in check.channels) and check.notes == ()


def test_a_channel_is_left_out_of_the_fit_past_a_tenth_in_sensitivity(layout, geometry):
    """What a channel a tenth high leaves is where the fit is made again without it: one
    just past it is left out, and one just short of it is kept and not said."""
    quiet = layout.history(bending=0.0)
    for gain, kept in ((1.105, False), (1.08, True)):
        check = rc.rigid_check(changed(quiet, lambda rows, gain=gain: rows[3].__imul__(gain)),
                               geometry, (None, None))
        one = check.channels[3]
        assert one.strac == pytest.approx(gain, abs=2e-3) and one.fitted is kept
        assert bool(one.off) is not kept
        assert [other.dof for other in check.channels if not other.fitted] == (
            [] if kept else [one.dof])


def test_five_channels_off_alike_are_each_found(layout, geometry):
    """Several channels off by as much do not hide each other. What the others leave
    without one of them still holds the other four, so each is measured against the
    median channel, which they are not."""
    off = (3, 9, 14, 17, 21)

    def spoil(rows):
        for k in off:
            rows[k] *= 1.3

    check = rc.rigid_check(changed(layout.history(bending=0.0), spoil), geometry, (None, None))
    wrong = [layout.dofs[k] for k in off]
    assert [one.dof for one in check.channels if not one.fitted] == wrong
    assert [one.dof for one in check.channels if one.off] == wrong
    assert all(one.off == 'reads 1.30 times what the others give'
               for one in check.channels if one.off)


def test_with_few_channels_to_spare_one_off_is_found_or_said_not_to_be_told():
    """Nine channels, three more than the motions: the one that is off is found, against
    what the others leave without it. Eight, two more: which is off cannot be told, and a
    note says so."""
    nine = Layout(kinds=('XYZ', 'XYZ', 'XYZ'))
    history = nine.history(bending=0.0)
    check = rc.rigid_check(changed(history, lambda rows: rows[1].__imul__(1.5),
                                   response_dof=list(nine.dofs)), nine.geometry(),
                           (None, None))
    assert [one.dof for one in check.channels if one.off] == [nine.dofs[1]]
    assert not check.channels[1].fitted
    assert not any(note.startswith('the 9 channels are only') for note in check.notes)
    eight = Layout(kinds=('XYZ', 'XYZ', 'XY'))
    history = eight.history(bending=0.0)
    check = rc.rigid_check(changed(history, lambda rows: rows[1].__imul__(1.5),
                                   response_dof=list(eight.dofs)), eight.geometry(),
                           (None, None))
    assert check.notes[0] == ('the 8 channels are only 2 more than the 6 rigid motions they '
                              'read: one that is off cannot be told from the ones it pulls '
                              'with it')
    # one is left out, and no more: seven are needed to check one against the others
    assert sum(not one.fitted for one in check.channels) == 1


def deleted(data, lines):
    """By fitting again without each channel: what the others do not give of it as a share
    of its mean square, what leaving it out takes off the sum of squares, and what that is
    measured against."""
    count, motions = lines.shape
    whole = np.sum((data - lines @ np.linalg.lstsq(lines, data, rcond=None)[0]) ** 2)
    share, drops = [], []
    for k in range(count):
        others = [row for row in range(count) if row != k]
        motion = np.linalg.lstsq(lines[others], data[others], rcond=None)[0]
        drops.append(whole - np.sum((data[others] - lines[others] @ motion) ** 2))
        share.append(np.sum((data[k] - lines[k] @ motion) ** 2) / np.sum(data[k] ** 2))
    against = [min(np.median(drops), (whole - drop) / (count - motions - 1)) for drop in drops]
    return np.array(share), np.array(drops), np.array(against)


@pytest.mark.parametrize(('off', 'count'), [((0,), 11), ((0, 1, 2), 30)])
def test_standing_out_is_nine_times_what_the_others_leave(off, count):
    """`_spread` against fitting again without each channel. One channel off is measured
    against what the others leave without it; three off alike against the median, since
    what the others leave still holds two of them. Just under nine times it does not stand
    out, and just over it does."""
    rng = np.random.default_rng(3)
    lines = rng.standard_normal((count, 6))
    basis = np.linalg.svd(lines, full_matrices=False)[0]
    rigid = lines @ rng.standard_normal((6, 400)) * 5.0
    noise = rng.standard_normal((count, 400))
    extra = rng.standard_normal((len(off), 400))

    def made(size):
        data = rigid + noise
        data[list(off)] += size * extra
        return data

    def ratio(size):
        _share, drops, against = deleted(made(size), lines)
        return drops[0] / against[0]

    which = {(0,): 'others', (0, 1, 2): 'median'}[off]
    for times, stands in ((8.5, False), (9.5, True)):
        data = made(brentq(lambda size, times=times: ratio(size) - times, 0.0, 50.0))
        share, drops, against = deleted(data, lines)
        assert drops[0] / against[0] == pytest.approx(times)
        is_median = against[0] == np.median(drops)
        assert is_median == (which == 'median'), 'the case does not read what it is for'
        found_share, found = rc._spread(data @ data.T, list(range(count)), basis)
        assert np.allclose(found_share, share)
        assert bool(found[0]) is stands
        assert found.tolist() == (drops > 9.0 * against).tolist()


def test_a_long_record_is_checked_with_little_beside_its_comparison(layout, geometry):
    """The check copies the channels once, into the comparison it returns (each trace and
    what the others give it, twice the channels' samples), and works there: 87 channels of
    2.4 million samples took four times the comparison's size beside it before, and the
    browser lost its connection to a service paging that much."""
    import tracemalloc

    from test_motion_geometry import RATE

    count = 60_000
    rng = np.random.default_rng(11)
    rows = layout.lines() @ rng.standard_normal((6, count)) + 1e-3 * rng.standard_normal(
        (len(layout.dofs), count))
    history = TimeHistory(np.arange(count) / RATE, rows, response_dof=list(layout.dofs),
                          ordinate_dim='acceleration', ordinate_unit='m/s**2')
    rc.rigid_check(history, geometry, BAND)        # the filter's threads born first
    tracemalloc.start()
    try:
        check = rc.rigid_check(history, geometry, BAND)
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(check.scored) == len(layout.dofs) == 24
    comparison = np.asarray(check.comparison.ordinate).nbytes
    assert comparison == 2 * rows.nbytes
    assert peak < 2.0 * comparison, f'{peak / comparison:.2f} x the comparison'
