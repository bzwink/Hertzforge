"""A geometry checked against the motion its sensors measured: each
channel as the rigid motion of the others gives it, against what it
measured.

Below its first elastic mode a structure moves as a rigid body, so the
channels of a time history, filtered to a band below that mode, are the
six rigid-body shapes of the geometry they are on times six motions of
the body (`rigid.rigid_body_shapes`). The check goes from the channels
to those six motions and back: the motions are fitted to the channels by
least squares, and carried back out to each channel. Where the geometry
has a sensor where it is and turned as it is, and the channel reads what
it should, what comes back is what was measured.

The filter runs forward and back over the whole record and rings at
both ends, more where the record holds much above the band, and what
rings is not the rigid motion. `SETTLING` periods of the narrower of the
band's lowest edge and its width are left out of the scores at each end;
the comparison's scoring window is what is left.

With no band given, the band is the one the rigid motion is read in
(`motion_geometry.motion_bands`): the lowest run of bands of the
channels' spectra in which six motions, or three translations, stand
clear of the rest. That run usually starts at the record's first lines,
where a high-pass filter would ring for longer than the record, so its
lower edge is kept only where the filter settles within `SETTLES_IN` of
the record at each end, and the band is otherwise read as a low-pass.

A channel is in the fit that predicts it, so its own error pulls its
prediction toward itself, and a channel few others can speak for would
score well whatever it read. Each channel is therefore predicted from
the fit of all the others. That fit is not made again per channel: with
H the projector onto the shapes and e = (I − H) y what the fit of every
channel leaves, the prediction of channel i without it is
y_i − e_i / (1 − H_ii). H_ii is the channel's leverage, the share of its
own prediction it would have supplied.

Each channel's measured trace and its prediction are a pair of a
`TimeComparison`, scored as any two time responses are
(`time_compare.scores`). TRAC says whether the channel moves as a rigid
body with the others; it is blind to a gain and a sign. sTRAC is the
factor on the prediction that fits the measurement, so it is what the
channel reads over what the others say it should: 1.2 with a TRAC near
one is a channel reading a fifth high, as with a sensitivity entered a
fifth low, and −1 one whose polarity is reversed.

One channel that is far off pulls the fit of all the others, a reversed
one enough that channels that read right are scored as wrong. So the
fit is made again without such a channel, the worst first, while one
stands out and enough are kept to check each against the others. A
channel left out of the fit is scored against the fit of those kept, and
`ChannelScore.fitted` says which were kept.

A channel stands out when what the others do not give of it is both
more than a set share of the channel itself and `STANDS_OUT` times what
the fit leaves of the others, in the channels' own unit. The second is
what keeps noise from being called an error: with the same noise on
every channel, the quieter channels are less like what the others give
them, and none of them stands out from the rest. What is compared is
e² / (1 − h), what leaving the channel out takes off the fit's sum of
squares, which the same noise makes the same size at every channel. It
is measured against the smaller of its median over the channels and the
mean square per channel to spare that the others leave without it: the
first holds when several channels are off, and the second when there
are few channels and one of them is.

What the check cannot say. A sensor's position enters a channel's
reading only through the body's rotation, so where the body hardly
turns, a sensor in the wrong place scores as well as one in the right
place (`RigidCheck.rotation` is how much it turns). A geometry fitted to
the same data scores well on it for that reason alone when the data
holds fewer than six motions. With only a channel or two more than the
motions they read, the channels cannot say which of them is off, and a
note says so. A channel that reads little of the rigid
motion in the band, one across the only axis a test shook, is mostly
what the structure does besides: it scores low without being wrong, and
is not judged by its scores (`FAINT`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from .data import TimeComparison
from .filters import Filtering, design, threaded_sosfiltfilt
from .motion_geometry import (
    DEAD,
    MOTIONS,
    TRANSLATIONS,
    MotionBands,
    motion_bands,
    motion_channels,
)
from .rigid import MassProperties, rigid_body_shapes
from .time_compare import scores
from .transform import matrix_at

#: a channel whose TRAC against the rigid motion of the others is under this is said
TRAC_LOW = 0.9
#: one whose sTRAC is further than this from one is said: a tenth in sensitivity
GAIN_OFF = 0.1
#: a channel stands out when what the others do not give of it is this many times what
#: they do not give of the median channel
STANDS_OUT = 3.0
#: one that stands out, and is not what the others give by this share of its own
#: amplitude, is said
NOT_GIVEN = 0.1
#: the fit is made again without one that stands out and that it leaves more than this
#: share of the mean square of: what a sensitivity `GAIN_OFF` off leaves
LEFT = (GAIN_OFF / (1.0 + GAIN_OFF)) ** 2
#: a channel the others leave less than this share of to predict is not scored: no
#: other channel reads the motion it reads
ALONE = 1e-6
#: a channel the rigid motion gives less than this share of the strongest channel's is
#: not judged: what it reads is mostly what the structure does besides
FAINT = 0.1
#: with fewer channels than this beyond the motions they read, one that is off cannot be
#: told from the ones it pulls with it
SPARE = 3
#: a channel with more leverage than this is predicted from little
LEANS = 0.9
#: under this share of the rigid motion, the rotation says little of where a sensor is
TURNS_LITTLE = 0.01
#: the filter rings at each end of the record for about this many periods of the
#: narrower of its lowest edge and its width, and that ringing is not rigid motion
SETTLING = 8.0
#: a lower edge the band rule chooses is kept only where the filter settles at each end within
#: this share of the record; one lower than that, as at the record's first lines, is dropped
#: and the band read as a low-pass
SETTLES_IN = 0.25
#: what the two traces of a pair are called in the comparison
MEASURED, RIGID = 'Measured', 'Rigid body'


@dataclass(frozen=True)
class ChannelScore:
    """One channel of the check: its DOF, its TRAC, sTRAC and signed
    correlation against the rigid motion of the other channels,
    `residual` the RMS of what that motion does not give of it over its
    own RMS, `level` the RMS of that motion at it over the same at the
    channel it moves most, its leverage, and which pair of the
    comparison it is. `fitted` says it was kept in the fit that predicts
    the others, and `off` what its scores say is wrong, in a few words,
    '' when nothing is. A channel that was not scored has no numbers and
    no pair, and `reason` says why; one the rigid motion gives under
    `FAINT` of the strongest channel's has its numbers and is not
    judged by them, and `reason` says that."""

    dof: str
    trac: float | None = None
    strac: float | None = None
    correlation: float | None = None
    residual: float | None = None
    level: float | None = None
    leverage: float | None = None
    station: int | None = None
    fitted: bool = False
    off: str = ''
    reason: str = ''


def _off(trac: float, strac: float, residual: float, stands_out: bool) -> str:
    """What a channel's scores say is wrong with it."""
    if trac < TRAC_LOW:
        return 'does not move with the others'
    if strac < 0:
        return ('reversed' if abs(strac + 1.0) <= GAIN_OFF
                else f'reversed, and reads {abs(strac):.2f} times what the others give')
    if abs(strac - 1.0) > GAIN_OFF:
        return f'reads {strac:.2f} times what the others give'
    if residual > NOT_GIVEN and stands_out:
        return f'{residual:.0%} of it is not what the others give'
    return ''


@dataclass(frozen=True)
class RigidCheck:
    """A time history checked against a geometry (`rigid_check`).

    `comparison` holds a pair per channel scored, the measured trace in
    the band and the rigid motion of the other channels at it, on the
    history's clock. `channels` are every channel on the geometry, in
    record order, scored or not. `band` is the pass band, Hz, an edge
    None where there was none. `motions` is how many of the six rigid
    motions the sensors read. `rigid` is the share of the channels' mean
    square the rigid motion fitted gives back, and `rotation` the share
    of that rigid motion's amplitude at the sensors that comes from
    rotation about their middle. `notes` say what was left
    out and what the scores cannot say. `bands` are the channels' motions
    band by band, the evidence a band is chosen on, None where the record
    is too short to hold a band of lines, and `chosen` says the band is
    the one the rule chose."""

    comparison: TimeComparison
    channels: tuple[ChannelScore, ...]
    band: tuple[float | None, float | None]
    motions: int
    rigid: float
    rotation: float
    notes: tuple[str, ...] = ()
    bands: MotionBands | None = None
    chosen: bool = False

    @property
    def scored(self) -> tuple[ChannelScore, ...]:
        """The channels that have scores."""
        return tuple(one for one in self.channels if one.trac is not None)


def _spread(products: np.ndarray, rows: Sequence[int], shapes: np.ndarray
            ) -> tuple[np.ndarray, np.ndarray]:
    """Of each channel of a fit, what the fit of the others does not give of it as a share
    of the channel's mean square, and whether the channel stands out.

    `products` are the channels' summed products, `rows` the channels in the fit and
    `shapes` (rows, motions) an orthonormal basis of the rigid shapes at them. With e what
    the fit of every channel leaves of a channel and h its leverage, e² / (1 − h) is what
    leaving the channel out takes off the fit's sum of squares, which the same noise makes
    the same size at every channel, and e² / (1 − h)² is what the others do not give of it.
    A channel stands out when the first is `STANDS_OUT` squared times the smaller of its
    median over the channels and the mean square per channel to spare that the others
    leave without it. A channel of which the others say nothing (`ALONE`) has a share of
    zero and does not stand out."""
    free = 1.0 - np.sum(shapes ** 2, axis=1)
    rest = np.eye(len(rows)) - shapes @ shapes.T
    inside = products[np.ix_(rows, rows)]
    left = np.einsum('ij,jk,ik->i', rest, inside, rest)
    told = free > ALONE
    apart = np.where(told, left / np.maximum(free, ALONE), 0.0)
    share = apart / np.maximum(free, ALONE) / np.diag(inside)
    spare = len(rows) - shapes.shape[1] - 1
    others = (left.sum() - apart) / spare if spare >= 1 else np.full(len(rows), np.inf)
    against = np.minimum(np.median(apart[told]), others) if told.any() else others
    return share, told & (apart > STANDS_OUT ** 2 * against)


def lowest_edge(length: float) -> float:
    """The lowest band edge, Hz, at which the filter settles within
    `SETTLES_IN` of a record `length` seconds long at each end."""
    return SETTLING / (SETTLES_IN * length)


def _settled(band: tuple[float, float], length: float) -> tuple[float | None, float]:
    """A chosen band as the filter reads it: its lower edge dropped where
    the filter would take more than `SETTLES_IN` of the record's `length`
    to settle at each end (`lowest_edge`)."""
    low, high = band
    if min(low, high - low) >= lowest_edge(length):
        return low, high
    return None, high


def _listed(dofs: Sequence[str]) -> str:
    return ', '.join(dofs[:4]) + ' and others' * (len(dofs) > 4)


def rigid_check(history: Any, geometry: Any,
                band: tuple[float | None, float | None] | None = None, *,
                records: Sequence[int] | None = None, order: int = 4) -> RigidCheck:
    """Check a time history against a geometry: each channel against the
    rigid motion the other channels give it.

    The channels are the history's translations of one quantity
    (`motion_geometry.motion_channels`) at nodes the geometry holds, each
    along its node's displacement coordinate system. They are filtered
    to `band` at zero phase (`filters.Filtering`), fitted with the six
    rigid-body shapes of the geometry, and each is scored against its
    prediction from the others.

    Parameters
    ----------
    history : TimeHistory
        The measured responses.
    geometry : Geometry
        The geometry to check, holding the channels' nodes.
    band : tuple of (float or None, float or None), optional
        The pass band, Hz: both edges for a band-pass, one for a high- or
        a low-pass, neither for the history as it stands. When omitted,
        the band the rigid motion stands clear in (`motion_bands`), its
        lower edge dropped where the filter could not settle; a band below
        the first elastic mode is what a rigid body is read in.
    records : sequence of int, optional
        The records to read, from zero; every record when omitted.
    order : int, default 4
        The design order of the filter.

    Returns
    -------
    RigidCheck
        The comparison, every channel's scores and the notes.

    Raises
    ------
    ValueError
        If the channels are of more than one quantity, a channel has
        more than one record, none is at a node of the geometry, the
        channels do not move, a band edge is not below the Nyquist
        frequency, there are too few channels to check one against the
        others, or no band is given and the record is too short to
        choose one.
    """
    channels, said = motion_channels(history, records)
    notes = list(said)
    rows = range(history.num_records) if records is None else [int(r) for r in records]
    keys = {channel.key for channel in channels}
    where: dict[tuple, int] = {}
    for row in rows:
        key = history.channel_key(row)
        if key in where and key in keys:
            raise ValueError(f'{key[0]} has more than one record, each a capture of its own: '
                             'pick the records of one capture')
        where.setdefault(key, row)
    held = {int(node) for node in np.asarray(geometry.node_id)}
    away = [channel.dof for channel in channels if channel.node not in held]
    channels = [channel for channel in channels if channel.node in held]
    if not channels:
        raise ValueError('none of the channels is at a node of the geometry')
    if away:
        notes.append(f'not at a node of the geometry, and left out: {_listed(away)}')
    index = {int(node): k for k, node in enumerate(np.asarray(geometry.node_id))}
    nodes = sorted({channel.node for channel in channels})
    middle = np.asarray(geometry.node_xyz, dtype=float)[[index[node] for node in nodes]].mean(axis=0)
    shapes = rigid_body_shapes(geometry, MassProperties(point=tuple(middle)))
    phi = np.real(matrix_at(shapes, [channel.dof for channel in channels], 'shapes').values)

    clock = np.asarray(history.abscissa, dtype=float)
    ordinate = np.asarray(history.ordinate)
    chosen = [where[channel.key] for channel in channels]
    finite = np.array([bool(np.isfinite(ordinate[row]).all()) for row in chosen], dtype=bool)
    readable = [channel for channel, ok in zip(channels, finite, strict=True) if ok]
    bands = None
    if readable:
        try:
            bands = motion_bands(history, readable)
        except ValueError:
            if band is None:
                raise
    if band is None and bands is None:
        raise ValueError('every channel holds a sample that is not a number')
    if band is None:
        low, high = _settled(bands.band, float(clock[-1] - clock[0]))
    else:
        low, high = band[0] or None, band[1] or None
    in_band = ' in the band' if low is not None or high is not None else ''
    reasons = {k: 'holds a sample that is not a number' for k in np.flatnonzero(~finite)}
    # The comparison's rows: each channel's trace, and under it what the others give it. A
    # record can be gigabytes, so the traces are copied once, into the even rows, and filtered
    # there; every step after reads them in place (the history's own samples aside, 87 channels
    # of 2.4 million samples needed four times the traces' size beside them before).
    traces = np.empty((2 * int(finite.sum()), clock.size))
    values = traces[0::2]
    for k, row in enumerate(row for row, ok in zip(chosen, finite, strict=True) if ok):
        values[k] = np.real(ordinate[row])
    start, stop = float(clock[0]), float(clock[-1])
    if in_band:
        if len(values):
            threaded_sosfiltfilt(design(Filtering(low=low, high=high, order=order),
                                        history.sample_rate), values, out=values)
        width = min(low, high - low) if low is not None and high is not None else low or high
        settle = SETTLING / width
        start, stop = start + settle, stop - settle
        if not np.count_nonzero((clock >= start) & (clock <= stop)) >= 2:
            raise ValueError(f'the record is {clock[-1] - clock[0]:.3g} s long and the filter '
                             f'takes {settle:.3g} s to settle at each end, which leaves nothing '
                             'to score: raise the band\'s lower edge, or widen it')
    inside = np.flatnonzero((clock >= start) & (clock <= stop))
    # the clock runs forward, so the samples scored are one run of them, read as a view
    keep = slice(int(inside[0]), int(inside[-1]) + 1)
    steady = values[:, keep]
    power = (np.einsum('ij,ij->i', steady, steady) / steady.shape[1] if len(steady)
             else np.zeros(0))
    if not len(power) or not power.max() > 0:
        raise ValueError(f'the channels do not move{in_band}')
    moves = (power > DEAD * power.max()) & (np.ptp(steady, axis=1) > 0)
    for k, moving in zip(np.flatnonzero(finite), moves, strict=True):
        if not moving:
            reasons[int(k)] = f'does not move{in_band}'
    used = np.flatnonzero(finite)[moves]
    # the rows of `values` (and of `traces`, twice over) of the channels that move
    at = np.flatnonzero(moves)

    lines = phi[used].copy()
    length = float(np.sqrt(np.mean(np.sum(lines[:, TRANSLATIONS:] ** 2, axis=1)))) or 1.0
    lines[:, TRANSLATIONS:] /= length

    def read(rows: Sequence[int]) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
        """The rows' part of the shapes, as an orthonormal basis, its
        singular values and directions, and how many motions it holds."""
        u, singular, vt = np.linalg.svd(lines[list(rows)], full_matrices=False)
        count = int(np.count_nonzero(singular > 1e-9 * singular[0]))
        return u[:, :count], singular[:count], vt[:count], count

    kept = list(range(len(used)))
    basis, singular, directions, motions = read(kept)
    if len(used) <= motions:
        raise ValueError(f'{len(used)} channel{"s" * (len(used) != 1)} on the geometry, reading '
                         f'{motions} of the rigid motions: each channel is checked against the '
                         f'others, so at least {motions + 1} are needed')
    if motions < MOTIONS:
        notes.append(f'the sensors read {motions} of the six rigid motions: they are in a line, '
                     'or along too few directions, and the rest does not show at them')
    if len(used) - motions < SPARE:
        notes.append(f'the {len(used)} channels are only {len(used) - motions} more than the '
                     f'{motions} rigid motions they read: one that is off cannot be told from '
                     'the ones it pulls with it')
    # which channels the fit keeps is settled on the channels' mean products, which hold
    # everything a least-squares fit reads of them
    products = (steady @ steady.T)[np.ix_(at, at)]

    while len(kept) > motions + 1:
        share, stands = _spread(products, kept, basis)
        stands &= share > LEFT
        if not stands.any():
            break
        worst = int(np.argmax(np.where(stands, share, 0.0)))
        without = kept[:worst] + kept[worst + 1:]
        again = read(without)
        if again[3] < motions:
            break  # it alone reads a motion, and the others cannot be read without it
        kept = without
        basis, singular, directions = again[:3]
    out = [k for k in range(len(used)) if k not in kept]
    if out:
        dofs = [channels[used[k]].dof for k in out]
        notes.append('left out of the fit that predicts the others, and scored against it: '
                     + _listed(dofs))

    # the kept channels' part of the fit, as weights over every row, so no channel is copied
    weights = np.zeros((basis.shape[1], len(values)))
    weights[:, at[kept]] = basis.T
    coordinates = (directions.T / singular) @ (weights @ values)
    place = {k: row for row, k in enumerate(kept)}
    leverage = np.sum(basis ** 2, axis=1)
    judged = []
    for k in range(len(used)):
        fit = traces[2 * at[k] + 1]
        np.dot(lines[k], coordinates, out=fit)
        if k in place:
            free = 1.0 - leverage[place[k]]
            if not free > ALONE:
                reasons[int(used[k])] = 'no other channel reads the motion it reads'
                continue
            # the fit of the others at this channel: y − e / (1 − h), e = y − (the fit of all)
            fit -= values[at[k]]
            fit /= free
            fit += values[at[k]]
        judged.append(k)
    if not judged:
        raise ValueError('no channel can be checked against the others: each reads a motion '
                         'that no other channel reads')
    # what the fit of all gives every channel, a few channels at a time
    total = misfit = moved = turned = 0.0
    for first in range(0, len(used), 8):
        part = slice(first, first + 8)
        measured = values[at[part], keep]
        given = lines[part] @ coordinates[:, keep]
        total += float(np.sum(measured ** 2))
        misfit += float(np.sum((measured - given) ** 2))
        moved += float(np.sum(given ** 2))
        turned += float(np.sum((lines[part, TRANSLATIONS:] @ coordinates[TRANSLATIONS:, keep]) ** 2))
    rigid = max(0.0, 1.0 - misfit / total)
    rotation = float(np.sqrt(turned / moved)) if moved > 0 else 0.0

    picked = [where[channels[used[k]].key] for k in judged]
    doubled = [value for row in picked for value in (row, row)]
    shown = [row for k in judged for row in (2 * at[k], 2 * at[k] + 1)]
    comparison = TimeComparison(
        clock, traces if shown == list(range(len(traces))) else traces[shown],
        response_dof=[history.response_dof[row] for row in doubled],
        ordinate_dim=[history.ordinate_dim[row] for row in doubled],
        ordinate_unit=[history.ordinate_unit[row] for row in doubled],
        block=[MEASURED, RIGID] * len(judged),
        pairs=[[MEASURED, pair, RIGID, pair] for pair in range(len(judged))],
        sources=[MEASURED, RIGID], start=float(clock[keep][0]), stop=float(clock[keep][-1]))
    comparison.source = getattr(history, 'source', None)
    traces = comparison.ordinate

    scored = scores(comparison)
    residuals = [float(np.sqrt(np.mean((traces[2 * pair][keep] - traces[2 * pair + 1][keep]) ** 2)
                               / np.mean(traces[2 * pair][keep] ** 2)))
                 for pair in range(len(judged))]
    # a channel left out of the fit was left out for standing out; one kept can still
    # stand out where no more could be left out
    _share, standing = _spread(products, kept, basis)
    stands = {pair: k not in place or bool(standing[place[k]]) for pair, k in enumerate(judged)}
    given_here = np.array([np.sqrt(np.mean(traces[2 * pair + 1][keep] ** 2))
                           for pair in range(len(judged))])
    levels = given_here / given_here.max() if given_here.max() > 0 else given_here
    station = {int(used[k]): pair for pair, k in enumerate(judged)}
    lever = {int(used[k]): float(leverage[place[k]]) for k in kept}
    made = []
    for k, channel in enumerate(channels):
        pair = station.get(k)
        if pair is None:
            made.append(ChannelScore(channel.dof, leverage=lever.get(k), fitted=k in lever,
                                     reason=reasons[k]))
            continue
        row = scored[pair]
        if row['trac'] is None:
            made.append(ChannelScore(channel.dof, leverage=lever.get(k), station=pair,
                                     fitted=k in lever, reason=row['reason']))
            continue
        level = float(levels[pair])
        faint = level < FAINT
        made.append(ChannelScore(
            channel.dof, row['trac'], row['strac'], row['correlation'], residuals[pair], level,
            lever.get(k), pair, k in lever,
            '' if faint else _off(row['trac'], row['strac'], residuals[pair], stands[pair]),
            f'the rigid motion gives it {level:.0%} of what it gives the strongest channel: '
            'too little to judge it by' if faint else ''))
    leaning = [one.dof for one in made
               if one.trac is not None and one.leverage is not None and one.leverage > LEANS]
    if leaning:
        notes.append('the other channels fix little of the motion read here, so the scores '
                     f'here rest on little: {_listed(leaning)}')
    if rotation < TURNS_LITTLE:
        notes.append(f'the structure hardly turns{in_band}: rotation is {rotation:.1%} of its '
                     'rigid motion at the sensors. The scores check how each sensor is turned '
                     'and what it reads, and say little of where it is')
    return RigidCheck(comparison, tuple(made), (low, high), motions, rigid, rotation,
                      tuple(notes), bands, band is None)
