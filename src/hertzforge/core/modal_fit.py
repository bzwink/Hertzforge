"""Fit real normal modes to measured FRFs, one mode at a time.

The session holds the measured FRF matrix and the modes confirmed so far.
Everything it shows is computed on the residual, the measurement minus
the synthesis of the confirmed modes, so a confirmed mode removes its own
peak from the CMIF and the most prominent peak left is the next
suggestion.

One mode is fitted from the residual alone:

- the SVD at the peak line gives the shape direction (its first left
  singular vector, rotated to the nearest real vector, since these are
  real normal modes);
- the frequency and damping are the values that leave the least
  residual over a band around the peak, searched from a half-power
  estimate (`search`, `search_damping`);
- a least-squares fit of the SDOF term over a band around the peak gives
  one real residue per reference, which scales the unit shape into a
  mass-normalized one. A drive point (a reference also measured as a
  response) sets the scale. Without one the scale comes from the residue
  magnitudes, the synthesis still reproduces the measured records, and
  the shape set is marked unscaled.

A pole searched alone is biased where a neighbor's half-power width
overlaps its own, so Refine (`refine_residues`) fits modes whose bands
overlap together: their poles by one joint least squares over the band,
and their residues with those poles held.

While fitting, each mode keeps a participation per reference apart from
its shape, which is what lets the residual fall mode by mode on FRFs that
are not exactly reciprocal. A shape set holds the shape alone, so the set
published (`shape_set`) is solved for that: with the poles held, the
shapes whose residues phi_j phi_k best give back every FRF
(`_reciprocal_shapes`, `reciprocal_shapes`).

References
----------
The single-degree-of-freedom residue fit is standard; these are where
it and the indicator driving it are set out.

1. Ewins, D. J. (2000). *Modal Testing: Theory, Practice and
   Application*, 2nd ed. Research Studies Press. The residue form
   fitted here, and what neighboring modes leave behind as residuals.
2. Shih, C. Y., Tsuei, Y. G., Allemang, R. J., & Brown, D. L. (1988).
   "Complex Mode Indication Function and Its Application to Spatial
   Domain Parameter Estimation." *Mechanical Systems and Signal
   Processing*, 2(4), 367-377.
   [doi:10.1016/0888-3270(88)90060-X](https://doi.org/10.1016/0888-3270(88)90060-X)
   The CMIF, and shapes estimated in the spatial domain from its
   singular vectors: a mode is looked for at a peak, and its shape is
   taken from the singular vector there.
3. Allemang, R. J., & Brown, D. L. (1998). "A Complete Review of the
   Complex Mode Indicator Function (CMIF) with Applications."
   *Proceedings of ISMA*. The indicator whose peaks suggest the next
   mode, and whose peak drops away once that mode is confirmed.
4. Maia, N. M. M., & Silva, J. M. M. (1997). *Theoretical and
   Experimental Modal Analysis*. Research Studies Press. Residue to
   mode-shape scaling, including the unit-modal-mass convention.
5. Golub, G. H., & Pereyra, V. (1973). "The Differentiation of
   Pseudo-Inverses and Nonlinear Least Squares Problems Whose Variables
   Separate." *SIAM Journal on Numerical Analysis*. Variable
   projection: the joint pole search, in which the residues are solved
   linearly for each trial set of poles.

The way of working, one mode at a time with the analyst choosing each
pole, was inspired by SMAC; its computations are not the ones here.

5. Klenke, S. E., & Mayes, R. L. (1999). "The SMAC Modal Parameter
   Extraction Package." *International Modal Analysis Conference*,
   Orlando, FL. Synthesize Modes And Correlate, which fits modes one
   at a time by correlating a trial root's synthesized response with
   the measured data.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:                                    # pragma: no cover
    from .data import Frf

from ..units import UNKNOWN
from .data import _dof_sign, channel_quantities, drive_point_records
from .half_power import HALF_POWER, HalfPower, crossings, read_half_power
from .reciprocal_shapes import reciprocal_fit
from .shapes import ShapeSet, _split_sign

#: the fraction of critical a mode here can have: what the searches run
#: over, and what a hand may hold or type
DAMPING_LIMITS = (1e-4, 0.5)

_POWERS = {'length': 0, 'velocity': 1, 'acceleration': 2}

#: how far the reciprocal solve may move a mode's size from the fit's before the mode is
#: held at the fit's shape instead. A drive point's residue that noise has signed against
#: the rest lets a least squares shrink the shape there toward zero and grow it everywhere
#: else without bound; a real correction of scale has been a few tens of percent.
RECIPROCAL_REACH = 3.0

#: the mode indicators a fit draws and searches: the CMIF, the singular values of the complex
#: FRF matrix, and the QMIF, those of its quadrature part alone
INDICATORS = ('cmif', 'qmif')

#: the fraction of a peak's height its half-power crossings are read at, by indicator: a
#: magnitude falls to 0.707 at the half-power frequencies, the quadrature part to 0.5
INDICATOR_FRACTION = {'cmif': HALF_POWER, 'qmif': 0.5}


def measured_power(frf: Frf, rows: Sequence[int]) -> int:
    """The power of i omega the records measure, from the first that says: 0 for
    receptance (displacement over force), 1 for mobility (velocity), 2 for accelerance.
    Accelerance, the modal-test norm, when none says."""
    for i in rows:
        numerator = frf.known_dim(i).partition('/')[0]
        if numerator in _POWERS:
            return _POWERS[numerator]
    return 2


def quadrature(values: Any, power: int) -> np.ndarray:
    """The quadrature part of FRF values that measure the `power` of i omega
    (`measured_power`): the part a lightly damped real mode puts at its resonance, which the
    QMIF decomposes. Receptance and accelerance are imaginary there, mobility real.

    Most of the response of modes outside the band is in phase, in the other part, so the
    quadrature part's peaks stand sharper and two close modes separate more clearly. It
    assumes nearly real modes: a strongly complex mode, or a channel with a phase error, puts
    part of each mode in the part left out."""
    values = np.asarray(values)
    return values.real if power == 1 else values.imag


#: how far a drive point's peak stands over the median around it before its sign is read: noise
#: alone reaches this at fewer than one line in ten million
_CLEAR_PEAK = 5.0

#: how far the magnitude falls between two peaks for both to count
_APART = 2.0

#: how much of a peak is quadrature before its sign is read: within 45 degrees of it
_IN_QUADRATURE = np.sqrt(0.5)

#: the share of a mode's largest response a drive point must have before its sign is read,
#: since nearer a node the sign is the noise's
_OFF_NODE = 0.1


@dataclass(frozen=True)
class DrivePointSign:
    """How often one drive point is negative, which a force and the motion it drives at one
    point and in one direction cannot be.

    Parameters
    ----------
    name : str
        The drive point.
    negative, judged : int
        At how many places it is negative, of how many its sign could be read at.
    places : str
        What was read: 'peaks' of the FRF, or 'modes' of a fit.
    assumed : bool
        Whether the record does not say what it measures, so it was read as acceleration per
        force.
    """

    name: str
    negative: int
    judged: int
    places: str = 'peaks'
    assumed: bool = False

    @property
    def reversed(self) -> bool:
        """Whether it is negative at more than half of them, as a sensor turned around makes
        it."""
        return 2 * self.negative > self.judged

    @property
    def count(self) -> str:
        """'2 of 5 modes'."""
        places = self.places.removesuffix('s') if self.judged == 1 else self.places
        return f'{self.negative} of {self.judged} {places}'


def drive_point_warnings(signs: Sequence[DrivePointSign]) -> list[str]:
    """What the negative drive points among `signs` mean, a sentence for those that look
    reversed and one for those negative at some places only; empty when none is negative."""
    found = []
    for turned, meaning in (
            (True, ('the force gauge or accelerometer there is probably reversed, or a '
                    'direction is written with the wrong sign')),
            (False, ('a reversed sensor would turn most of them, so the drive point is '
                     'probably near a node or in noise there'))):
        these = [s for s in signs if s.negative and s.reversed == turned]
        if not these:
            continue
        one = 's' if len(these) > 1 else ''
        names = ', '.join(f'{s.name} ({s.count})' for s in these)
        read = ' (read as acceleration per force, which the records do not say)' * any(
            s.assumed for s in these)
        found.append(f'Negative drive point{one} {names}: {meaning}{read}')
    return found


def _motion_per_force(frf: Frf, record: int) -> bool:
    """Whether a record's sign at resonance is known: it measures a translation per force, or
    does not say what it measures, which the fit reads as acceleration per force."""
    dim = frf.known_dim(record)
    motion, _, reference = dim.partition('/')
    return dim == UNKNOWN or (motion in _POWERS and reference == 'force')


def drive_point_signs(frf: Frf, records: Sequence[int] | None = None) -> list[DrivePointSign]:
    """The sign of each drive-point FRF at its resonances.

    Each mode of a drive point adds the square of its shape there, so at resonance the
    quadrature part (`quadrature`) has one sign: positive for accelerance and mobility,
    negative for receptance, in the directions the two DOFs are written with. A reversed force
    gauge or accelerometer turns every one. The sign is read at each peak of the magnitude that
    stands clear of the lines around it and lies within 45 degrees of quadrature. A drive point
    with no such peak has 0 `judged`, and so has one that is not a translation per force.

    Parameters
    ----------
    frf : Frf
        The FRFs.
    records : sequence of int, optional
        The records to look among, every record when None.

    Returns
    -------
    list of DrivePointSign
        One per drive-point record, in the order given.
    """
    from scipy.signal import find_peaks

    found = []
    frequency = np.asarray(frf.abscissa)
    for i in drive_point_records(frf, records):
        values = np.asarray(frf.ordinate[i])
        kept = np.isfinite(values) & (frequency > 0.0)
        values = values[kept] * _dof_sign(frf.response_dof[i]) * _dof_sign(frf.reference_dof[i])
        size, power = np.abs(values), measured_power(frf, [i])
        part = quadrature(values, power) * (-1.0 if power == 0 else 1.0)
        # a dip between two peaks, so noise on the top of one is not read as several
        peaks = (find_peaks(np.log(np.maximum(size, 1e-300)), prominence=np.log(_APART))[0]
                 if _motion_per_force(frf, i) else np.zeros(0, int))
        clear = prominence(size, peaks, prominence_window(len(size))) >= np.log(_CLEAR_PEAK)
        peaks = peaks[clear & (np.abs(part[peaks]) >= _IN_QUADRATURE * size[peaks])]
        found.append(DrivePointSign(frf.record_label(i), int(np.sum(part[peaks] < 0.0)),
                                    len(peaks), assumed=frf.known_dim(i) == UNKNOWN))
    return found


#: what a residue that means mass-normalized shapes has over a force
_MOTIONS = (*_POWERS, 'angle', 'angular_velocity', 'angular_acceleration')


def _fit_table(frf: Frf, rows: Sequence[int]
               ) -> tuple[list[str], list[str], list[tuple[int, int, float]]]:
    """(responses, references, each record's (row, column, sign)) of a fit
    over these records.

    One row or column per physical DOF: '1Z-' is minus '1Z+', so a reference
    written 1Z- on a response written 1Z+ is that response's drive point. A
    DOF goes by the name it was first written with, responses first, and the
    sign turns each record into those directions.
    """
    named: dict[str, tuple[str, float]] = {}

    def place(dof: str, order: dict[str, int]) -> tuple[int, float]:
        base, sign = _split_sign(dof)
        name, first = named.setdefault(base, (dof, sign))
        return order.setdefault(name, len(order)), sign * first

    responses: dict[str, int] = {}
    references: dict[str, int] = {}
    down = [place(frf.response_dof[i], responses) for i in rows]
    across = [place(frf.reference_dof[i], references) for i in rows]
    return (list(responses), list(references),
            [(j, k, a * b) for (j, a), (k, b) in zip(down, across)])


def _missing_pairs(responses: list[str], references: list[str],
                   places: list[tuple[int, int, float]]) -> str:
    """Why these records cannot be fitted together, or '' when every response
    has a record against every reference. A pair no record holds would stand
    in the matrix as a measured zero, and the SVD would bend every shape
    toward it."""
    held = {(j, k) for j, k, _sign in places}
    if len(held) == len(responses) * len(references):
        return ''
    missing = [(responses[j], references[k]) for j in range(len(responses))
               for k in range(len(references)) if (j, k) not in held]
    more = f', and {len(missing) - 1} more' if len(missing) > 1 else ''
    return (f'no record measures {missing[0][0]} against {missing[0][1]}{more}: a fit needs '
            'every response against every reference, so pick records that fill that table')


def _named_modes(shapes: ShapeSet, bad: np.ndarray, value: str) -> str:
    """The modes `bad` marks, by frequency with their `value`, so the one to
    remove or refit can be found in a set of many. A frequency, not a mode
    number: the set may be a subset of the one in the tree."""
    found = np.flatnonzero(bad)
    named = [f'{shapes.frequency[m]:.4g} Hz ({value} {_mass_text(shapes.modal_mass[m])})'
             for m in found[:3]]
    more = f', and {len(found) - 3} more' if len(found) > 3 else ''
    return ', '.join(named) + more


def _mass_text(mass: complex) -> str:
    mass = complex(mass)
    return f'{mass:.4g}' if mass.imag else f'{mass.real:.4g}'


def _adoption_refusal(shapes: ShapeSet) -> str:
    """Why a fit cannot hold this set's modes as they are, or '', naming the
    modes that stand in the way."""
    mass = np.asarray(shapes.modal_mass)
    if shapes.is_complex:
        bad = ~np.isfinite(mass) | (mass == 0.0)
        if bad.any():
            return ('its modal A is not finite and nonzero for every mode, as a complex fit '
                    f'needs: {_named_modes(shapes, bad, "modal A")}')
        if np.any(np.asarray(shapes.frequency) == 0.0):
            return ('it holds a complex mode at 0 Hz, which has no pole pair for a complex fit '
                    'to hold')
        return ''
    bad = (mass.imag != 0.0) | ~(mass.real > 0.0)
    if bad.any():
        return ('its modal masses are not all real and positive, as a fit\'s scaling needs: '
                f'{_named_modes(shapes, bad, "modal mass")}')
    return ''


def adoptable_records(frf: Frf, shapes: ShapeSet,
                      records: Sequence[int] | None = None) -> list[int]:
    """The records (of `records` when given) a fit can start from this set
    on: those whose response and reference it holds. A record it says nothing
    about is left out of the fit rather than read as a mode shape of zero."""
    lookup = shapes._dof_lookup()
    return [i for i in (range(frf.num_records) if records is None else records)
            if _split_sign(frf.response_dof[i])[0] in lookup
            and _split_sign(frf.reference_dof[i])[0] in lookup]


def mixed_quantities(frf: Frf, rows: Sequence[int]) -> str:
    """Why these records cannot be fitted together for what they measure, or ''
    when they measure one quantity. The fit holds one power of i omega for all
    of them (accelerance, mobility or receptance), so a velocity record in an
    accelerance fit would be fitted in the wrong form, with nothing to show it
    (Brandon, 2026-11-11). Records that say nothing of their quantity pass."""
    seen: list[str] = []
    for i in rows:
        numerator = frf.known_dim(i).partition('/')[0]
        if numerator in _POWERS and numerator not in seen:
            seen.append(numerator)
    if len(seen) < 2:
        return ''
    words = ['displacement' if q == 'length' else q for q in seen]
    return (f'these records measure {", ".join(words[:-1])} and {words[-1]}: a fit takes one '
            'quantity, so pick the records of one')


def fit_refusal(frf: Frf, records: Sequence[int] | None = None,
                shapes: ShapeSet | None = None) -> str:
    """Why a fit of these records, from this set when given, cannot start,
    or '' when it can: what `ModalFitSession` and `adopt` would refuse, for a
    row to say before anyone asks."""
    rows = list(range(frf.num_records)) if records is None else list(records)
    if shapes is not None:
        why = _adoption_refusal(shapes)
        if why:
            return f'Edit Fit cannot take this set: {why}'
        rows = adoptable_records(frf, shapes, rows)
        if not rows:
            return 'The shape set has no value at the DOFs of any record of this FRF'
    why = _missing_pairs(*_fit_table(frf, rows)) or mixed_quantities(frf, rows)
    return why[0].upper() + why[1:] if why else ''


def prominence_window(lines: int) -> int:
    """How many lines either side a peak's prominence is measured
    over, for a search across `lines` lines: a twelfth of them, and at
    least 25."""
    return max(25, int(lines) // 12)


def prominence(values: Any, peaks: Any, window: int) -> np.ndarray:
    """How far each of `peaks` (line indices) stands above its
    surroundings: its log value less the median log value of the
    `window` lines either side of it.

    This is how a peak looks on a plot, and it is the ranking the
    fitting screen's suggestion uses. Ranked by raw height instead, the
    tallest line of an accelerance (which grows as frequency squared) is
    nearly always a shoulder of the highest dense cluster, never the
    first mode. One rule, so the suggestion and the signature
    comparison's mode finding (`signature.find_modes`) rank alike.
    """
    values = np.asarray(values, dtype=np.float64)
    logs = np.log(np.maximum(values, 1e-300))
    out = np.empty(len(peaks))
    for k, i in enumerate(peaks):
        lo, hi = max(0, i - window), min(len(values), i + window + 1)
        out[k] = logs[i] - np.median(logs[lo:hi])
    return out


def phase_collinearity(vector: np.ndarray) -> float:
    """The modal phase collinearity (MPC) of a complex shape, |v^T v|^2 / (v^H v)^2:
    1 when every DOF moves in phase or in antiphase (a real normal mode, at any overall
    phase), falling toward 0 as the DOFs' phases spread. NaN for an all-zero vector.

    It is the eigenvalue form of the collinearity of the shape's real and imaginary parts
    plotted against each other, (l1 - l2)^2 / (l1 + l2)^2, written without the eigenvalues.
    """
    vector = np.asarray(vector)
    size = float(np.vdot(vector, vector).real)
    if size == 0.0:
        return float('nan')
    return float(abs(np.sum(vector * vector)) ** 2 / size ** 2)


def _stacked(values: np.ndarray) -> np.ndarray:
    """The real parts over the imaginary ones along the first axis: the two statements
    complex equations make of real unknowns."""
    return np.concatenate([values.real, values.imag])


def _explained(left: np.ndarray, terms: np.ndarray, root: np.ndarray) -> np.ndarray:
    """The part of `left` (lines, responses, references) its least squares on `terms`
    (lines, count) takes up, a real amount of each per record. `root` is what each
    response's equations are weighted by (lines, responses or 1), `left` already weighted."""
    if not terms.shape[1]:
        return np.zeros_like(left)
    q, _r = np.linalg.qr(_stacked(terms[:, None, :] * root[:, :, None]).transpose(1, 0, 2))
    part = (q @ (q.transpose(0, 2, 1) @ _stacked(left).transpose(1, 0, 2))).transpose(1, 0, 2)
    return part[:len(left)] + 1j * part[len(left):]


def _first_curves(matrix: np.ndarray, count: int) -> np.ndarray:
    """The part of `matrix` (lines, responses, references) its first `count` CMIF curves
    hold: at each line those singular values with their singular vectors."""
    u, s, vh = np.linalg.svd(matrix, full_matrices=False)
    return (u[:, :, :count] * s[:, None, :count]) @ vh[:, :count]


class ModalFitSession:
    """An interactive fit of modes to one FRF set: real normal modes, or
    complex modes with `complex_modes` (`set_complex`).

    `frf` is the measured FRF. `records` picks which of its records
    take part, all of them when None; they must hold every response
    against every reference (ValueError), because a pair no record holds
    is not a measured zero. A line where a picked record is not finite
    (a rigid mode's receptance at 0 Hz) is left out of the session.
    `coherence`, when given, weights
    each response channel at each line in the least squares by
    γ²/(1 - γ²), the inverse of the FRF estimate's relative variance,
    with γ² capped at 0.999 and the weights scaled to a maximum of one.
    A channel with low coherence counts for less, and a response the
    coherence does not cover has weight one. That covers the frequency
    and damping search, the residues and Refine; a channel's own shape
    value still comes from that channel, from its better lines, since
    nothing else measured it. Find Mode reads the residual CMIF with each
    channel weighted by its median over the lines, because a dip in
    coherence at a resonance, which leakage gives every channel, must not
    turn the peak into two shoulders. A suggestion is made when the
    session is created, so `pending` already holds a frequency and
    damping.
    """

    def __init__(self, frf: Frf, records: Sequence[int] | None = None,
                 coherence: Any | None = None, complex_modes: bool = False) -> None:
        self.frf: Frf = frf
        self.rows: list[int] = (list(range(frf.num_records)) if records is None
                     else [int(i) for i in records])
        self.responses: list[str]
        self.references: list[str]
        self.responses, self.references, self._places = _fit_table(frf, self.rows)
        missing = (_missing_pairs(self.responses, self.references, self._places)
                   or mixed_quantities(frf, self.rows))
        if missing:
            raise ValueError(missing)
        # the measured quantity, from the first record that says;
        # accelerance is the modal-test norm when nothing does
        self.power: int = measured_power(frf, self.rows)
        #: the indicator drawn, searched by Find Mode and read for Q (`set_indicator`)
        self.indicator: str = 'cmif'
        #: whether the modes fitted are complex (`set_complex`)
        self.complex_modes: bool = bool(complex_modes)
        lines = np.asarray(frf.abscissa, dtype=np.float64)
        matrix = np.zeros((len(lines), len(self.responses), len(self.references)),
                          dtype=np.complex128)
        for i, (j, k, sign) in zip(self.rows, self._places):
            matrix[:, j, k] = sign * frf.ordinate[i]
        finite = np.isfinite(matrix).all(axis=(1, 2))
        if not finite.any():
            raise ValueError('every line of these records holds a NaN or an infinity')
        self.frequencies: np.ndarray = lines[finite]
        self.omega: np.ndarray = 2.0 * np.pi * self.frequencies
        self.matrix: np.ndarray = matrix[finite]
        # shapes cover every DOF seen, response or reference
        self.coordinate: list[str] = self.responses + [
            dof for dof in self.references if dof not in self.responses]
        #: a set's DOFs this fit does not cover, kept on its adopted modes
        self.kept: list[str] = []
        #: the set adopted, whose declared units its modes answer to
        self._adopted: ShapeSet | None = None
        #: one dict per confirmed mode: frequency, damping, shape,
        #: description — the published ShapeSet is built from these
        self.modes: list[dict[str, Any]] = []
        #: (frequency, damping) in the order confirmed — the residual
        #: is peeled sequentially, so order is part of the fit, and
        #: this is what `fit_modes(at=...)` replays and the session
        #: journal records. `refined` counts refine passes for the
        #: same reason.
        self.confirmed: list[tuple[float, float]] = []
        self.refined: int = 0
        #: per-(line, response) least-squares weight from a coherence
        #: object, or None. Coherence is the measurement's own statement
        #: of which channel to believe where: the variance of an FRF
        #: estimate goes as (1 - g2)/g2, so the weight is its inverse,
        #: capped — a line claiming perfect coherence must not carry
        #: infinite weight into a least squares.
        self.weights: np.ndarray | None = self._coherence_weights(coherence)
        #: each channel's standing over the whole band, for Find Mode
        self._trust: np.ndarray | None = (
            None if self.weights is None
            else np.sqrt(np.median(self.weights, axis=0)))
        self._trusted_cmif = None
        #: the residual and its CMIF, held against the mode count. Both
        #: are independent of the cursor, and dragging wants them every
        #: tick.
        self._residual = None
        self._residual_stamp = None
        self._cmif = None
        #: the residual's first QMIF singular value, plain and trusted, held as `_cmif` is
        self._qmif: dict[bool, np.ndarray] = {}
        self.pending: dict[str, Any] = {'frequency': 0.0, 'damping': 0.01,
                        'description': '', 'overridden': False}
        #: the pending mode once Fit Mode has run, before Confirm
        self.preview: dict[str, Any] | None = None
        #: the whole measured range; a suggestion never leaves it, and
        #: what narrows it is the plot's own x limits and nothing else
        self.span: tuple[float, float] = (float(self.frequencies[0]),
                                          float(self.frequencies[-1]))
        self.suggest()

    def _coherence_weights(self, coherence) -> np.ndarray | None:
        """(lines, responses) weights from a coherence object's curves.

        Matched to this fit's responses by DOF name and to its lines by
        interpolation; a response the coherence does not cover weighs
        1.0 — no statement is not a bad statement. Values are clipped
        into [0, 0.999] before the variance inversion so a perfect line
        cannot claim infinite weight, and normalized to a maximum of
        one so the weights say *relative* trust and nothing else.
        """
        if coherence is None:
            return None
        curves = {_split_sign(dof)[0]: i for i, dof in enumerate(coherence.response_dof)}
        out = np.ones((len(self.frequencies), len(self.responses)))
        found = False
        for j, dof in enumerate(self.responses):
            dof = _split_sign(dof)[0]
            if dof not in curves:
                continue
            found = True
            gamma = np.interp(self.frequencies,
                              np.asarray(coherence.abscissa, dtype=float),
                              np.asarray(coherence.ordinate[curves[dof]],
                                         dtype=float))
            gamma = np.clip(gamma, 0.0, 0.999)
            out[:, j] = gamma / (1.0 - gamma)
        if not found:
            return None
        peak = float(out.max())
        return out / peak if peak > 0 else None

    def adopt(self, shapes: ShapeSet, *, fit_participation: bool = True) -> None:
        """Start the fit from an existing shape set's modes.

        This is how a published fit is edited, or one fitted elsewhere and
        imported. A shape set holds the frequency, damping, shape, modal mass
        and description of each mode. Shapes are matched to this session's
        DOFs by DOF, sign applied. Each mode's participation, which the set
        does not hold, is fitted to the measurement with its pole held, and
        its shape at the responses with it (`_fit_participation`), so the
        residual is the one the set's poles and the FRFs give, wherever the
        set came from, and no larger than the fit it was published from had.
        With `fit_participation`
        false each mode participates as its shape says (residues phi phi^T / m),
        which is the set as any program that reads it resynthesizes it; Mode
        Indicators draws that reading. A shape set does not store
        the order its modes were confirmed in, so the adopted modes are
        replayed in frequency order. A new suggestion is made afterward.

        A complex set makes the session fit complex modes (`set_complex`),
        each mode carried with its own modal A; a real set, real ones. What
        the session cannot hold faithfully raises ValueError rather than be
        published over: a real set's modal mass that is not real and
        positive, a complex set's modal A that is zero or not finite or a
        complex mode at 0 Hz, and a set with no value at one of this
        session's DOFs (`adoptable_records` gives the records it can start
        on). A real set's modal mass other than one is carried as the same
        residues at unit modal mass and given back in `shape_set`. The set's DOFs this session
        does not fit are kept, scaled with their mode, and while there are
        any a new mode cannot be confirmed, since it would have no value
        there.
        """
        modes, kept = self._modes_of(shapes)
        self.kept = [shapes.coordinate[k] for k in kept]
        self._adopted = shapes
        self.complex_modes = shapes.is_complex
        self.preview = None
        self.modes += modes
        # a published set has lost its confirm order, so an
        # adopted session replays in frequency order — the one
        # canonical reading of a set whose sequence is gone
        self.confirmed += [mode['pick'] for mode in modes]
        # a mode scaled from one reference keeps that choice, when this fit has that
        # reference's drive point; otherwise every record sets it again
        choices = {_split_sign(dof)[0]: dof for dof in self.scale_references()}
        for mode, reference in zip(modes, getattr(shapes, 'scale_reference', ())):
            if reference and _split_sign(reference)[0] in choices:
                mode['scale_from'] = choices[_split_sign(reference)[0]]
        self.modes.sort(key=lambda mode: mode['frequency'])
        self.confirmed.sort()
        if fit_participation:
            self._fit_participation()
        self.suggest()

    def _modes_of(self, shapes: ShapeSet) -> tuple[list[dict[str, Any]], list[int]]:
        """(a shape set's modes as this session holds modes, the positions of the set's DOFs
        this session does not fit). Each mode participates as its shape says, the set holding
        nothing else. ValueError for a set the session cannot hold (`adopt`)."""
        why = _adoption_refusal(shapes)
        if why:
            raise ValueError(f'Edit Fit cannot take this set: {why}')
        lookup = shapes._dof_lookup()
        split = [_split_sign(dof) for dof in self.coordinate]
        lacking = [dof for dof, (base, _sign) in zip(self.coordinate, split)
                   if base not in lookup]
        if lacking:
            raise ValueError(f'the shape set has no value at {lacking[0]}'
                             f'{"" if len(lacking) == 1 else f" or {len(lacking) - 1} more DOFs"}')
        columns = [lookup[base][0] for base, _sign in split]
        signs = np.array([lookup[base][1] * sign for base, sign in split])
        ours = {base for base, _sign in split}
        kept = [k for k, dof in enumerate(shapes.coordinate)
                if _split_sign(dof)[0] not in ours]
        modes = []
        for m in range(shapes.num_shapes):
            pick = (float(shapes.frequency[m]), float(shapes.damping[m]))
            if shapes.is_complex:
                shape = shapes.shape_matrix[m, columns] * signs
                modal_a = complex(shapes.modal_mass[m])
                modes.append({
                    'frequency': float(shapes.frequency[m]),
                    'damping': float(shapes.damping[m]),
                    'shape': shape,
                    'participation': shape[[self.coordinate.index(dof)
                                            for dof in self.references]] / modal_a,
                    'modal_a': modal_a,
                    'scaled': not shapes.unscaled,
                    'description': shapes.description[m],
                    'comment': shapes.comment[m],
                    'modal_damping': (None if shapes.modal_damping is None
                                      else shapes.modal_damping[m]),
                    'adopted': shape.copy(),
                    'kept': shapes.shape_matrix[m, kept],
                    'pick': pick})
                continue
            mass = float(shapes.modal_mass[m])
            shape = shapes.shape_matrix[m, columns] * signs / np.sqrt(mass)
            modes.append({'frequency': float(shapes.frequency[m]),
                          'damping': float(shapes.damping[m]),
                          'shape': shape,
                          'scaled': not shapes.unscaled,
                          'description': shapes.description[m],
                          'comment': shapes.comment[m],
                          'modal_mass': mass,
                          'modal_damping': (None if shapes.modal_damping is None
                                            else shapes.modal_damping[m]),
                          'adopted': shape.copy(),
                          'kept': shapes.shape_matrix[m, kept] / np.sqrt(mass),
                          'pick': pick})
        return modes, kept

    def _fit_participation(self) -> None:
        """Fit each adopted mode's participation to the measurement, and its shape at the
        responses with it, its pole held.

        A shape set holds a mode's frequency, damping, shape and modal mass, and nothing
        else, whichever program fitted it. Read on its own, a mode participates as its shape
        at the references says, which is the reciprocal model: residues phi phi^T / m. A fit
        here keeps each reference's participation apart from the shape (`_participation`),
        because measured FRFs are not reciprocal (a force gauge's calibration, a shaker's
        interaction with the structure), and the residual it draws is the one that
        participation gives. Edited from its published set, the same fit drew a residual
        larger than the one it was published with, larger even than before Refine, and
        refining again did not bring it back. So each adopted mode's participation is the
        least squares answer on the measurement, the same for a set fitted here or imported:
        the residual of a set depends only on the set and the FRFs.

        The shape is fitted too because a published one is the reciprocal shape
        (`_reciprocal_shapes`), at a drive point a compromise between what that point's
        response says and what its reference's participation says. Held, it left a residual
        at the drive points, peaked at the modes, that the fit it came from did not have.

        The lines, the coupling and the fit are Refine's (`_bands`, `_clusters`,
        `_refit_shapes`): modes whose bands overlap are solved together, on the measurement
        less the other modes, three sweeps so each cluster's background is the others'
        fitted terms. A mode outside the measured band, or with no motion at the responses,
        keeps the participation its shape gives, since the measurement says nothing of it.
        """
        if not self.modes:
            return
        responses = len(self.responses)
        low, high = self.frequencies[0], self.frequencies[-1]
        fitted = [low <= mode['frequency'] <= high
                  and np.any(mode['shape'][:responses]) for mode in self.modes]
        for mode in self.modes:
            mode['participation'] = np.asarray(self._participation(mode), dtype=(
                np.complex128 if self.complex_modes else np.float64))
        bands = self._bands()
        clusters = [[r for r in members if fitted[r]] for members in self._clusters(bands)]
        clusters = [members for members in clusters if members]
        for _sweep in range(3):
            for members in clusters:
                lines = np.arange(min(bands[r][0] for r in members),
                                  max(bands[r][1] for r in members))
                target = self.matrix[lines].copy()
                for r, mode in enumerate(self.modes):
                    if r not in members:
                        target -= np.einsum('fc,cjk->fjk', self._basis(mode, self.omega[lines]),
                                            self._mode_flat(mode))
                root = (np.ones((len(lines), responses)) if self.weights is None
                        else np.sqrt(self.weights[lines]))
                basis = np.concatenate([self._basis(self.modes[r], self.omega[lines])
                                        for r in members], axis=1)
                pairs = self._refit_shapes(target, basis, self._outside_terms(lines), root,
                                           [self.modes[r]['shape'][:responses] for r in members])
                for r, (direction, residues) in zip(members, pairs or []):
                    self._keep_size(self.modes[r], direction, residues)
        self._residual = None
        self._cmif = None
        self._trusted_cmif = None
        self._qmif = {}

    def _keep_size(self, mode, direction, residues) -> None:
        """Give an adopted mode the shape at the responses and the participation fitted to
        it, its unit `direction` and `residues`. A mode's size is free between the two: the
        shape keeps the size it has along the set's, so the DOFs the fit does not cover
        still belong to it. With nothing of the set's shape in it, the set's stands."""
        responses = len(self.responses)
        held = mode['adopted'][:responses]
        along = np.vdot(held, direction)
        size = float(np.vdot(held, held).real)
        if abs(along) <= 1e-12 * np.sqrt(size):
            return
        factor = size / along
        shape = mode['shape'].copy()
        shape[:responses] = factor * direction
        mode['shape'] = shape
        mode['participation'] = residues / factor

    def _bands(self) -> list[tuple[int, int]]:
        """Each confirmed mode's lines, (first, past the last): 3 zeta f either side of its
        frequency, at least two lines, within the measurement."""
        bands = []
        for mode in self.modes:
            index = int(np.argmin(np.abs(self.frequencies - mode['frequency'])))
            half_width = 3.0 * mode['damping'] * mode['frequency']
            reach = max(round(half_width / self._spacing(index)), 2)
            bands.append((max(index - reach, 0),
                          min(index + reach + 1, len(self.frequencies))))
        return bands

    def _clusters(self, bands: list[tuple[int, int]]) -> list[list[int]]:
        """The confirmed modes in runs whose bands overlap, by index, in frequency order."""
        clusters, current = [], [0]
        for r in range(1, len(bands)):
            if bands[r][0] <= max(bands[i][1] for i in current):
                current.append(r)
            else:
                clusters.append(current)
                current = [r]
        clusters.append(current)
        return clusters

    # ---- the residual -------------------------------------------------------

    def _mode_term(self, mode):
        """This mode's contribution to the matrix, (freqs, resp, ref).

        An adopted rigid-body mode meets the 0 Hz line as 0/0 — the same
        cancellation ShapeSet.synthesize_frf handles: its denominator is
        exactly -w^2, so its accelerance there is the finite residue. For
        other powers that line is unbounded and contributes nothing here
        rather than a NaN that stops the whole residual's SVD converging.
        """
        return np.einsum('fc,cjk->fjk', self._basis(mode), self._mode_flat(mode))

    def _basis(self, mode, omega=None):
        """This mode's frequency response as the columns its residues multiply, (lines,
        columns), at every line or at `omega`.

        A real mode has one column, `_mode_scalars`, multiplied by its real residues. A complex
        mode with pole l and residue matrix R responds as (iw)^p [R/(iw - l) + conj(R)/(iw -
        conj(l))], the first-order form of `ShapeSet.synthesize_frf`. That is linear in the
        real and imaginary parts of R, so it has two columns, (iw)^p (g + g') and
        i (iw)^p (g - g') with g = 1/(iw - l) and g' its conjugate pole's, and the fit's and
        Refine's least squares stay linear and real.
        """
        if not self.complex_modes:
            return self._mode_scalars(mode, omega)[:, None]
        first, second = self._pole_terms(mode, omega)
        return np.stack([first + second, 1j * (first - second)], axis=1)

    def _pole_terms(self, mode, omega=None):
        """A complex mode's two pole terms, (iw)^p/(iw - l) and (iw)^p/(iw - conj(l)), with
        l = -z w_r + i w_r sqrt(1 - z^2), as `ShapeSet.synthesize_frf` places it."""
        omega = self.omega if omega is None else omega
        omega_r = 2.0 * np.pi * mode['frequency']
        zeta = mode['damping']
        pole = -zeta * omega_r + 1j * omega_r * np.sqrt(1.0 - zeta ** 2)
        lift = (1j * omega) ** self.power
        return lift / (1j * omega - pole), lift / (1j * omega - np.conj(pole))

    def _residue(self, mode):
        """This mode's residue matrix, (responses, references): its shape at the responses
        times its participation. Real for a real mode; the first-order residue for a complex
        one."""
        return np.outer(mode['shape'][:len(self.responses)], self._participation(mode))

    def _mode_flat(self, mode):
        """The residues each `_basis` column multiplies, (columns, responses, references): the
        residue matrix of a real mode, the real and imaginary parts of a complex one's."""
        residue = self._residue(mode)
        if not self.complex_modes:
            return residue[None]
        return np.stack([residue.real, residue.imag])

    def _participation(self, mode):
        """What this mode's shape at the responses is multiplied by, one value per
        reference, to give its residues: the residues its fit found, on the shape's scale.

        A fitted mode keeps these apart from its shape at the references. The shape is
        mass-normalized from the drive points' votes, which ties a drive point's
        participation to its own response value, and that reciprocal form is not what the
        least squares fitted: on the plate it differed from the fit by up to 46 %, and the
        residual rose with each mode confirmed after the eighth. The residual, the synthesis
        and Refine use the fit; the published set carries the shapes. An adopted mode's
        participation is fitted when it is adopted (`_fit_participation`); before that, and
        for a mode the measurement says nothing of, it participates as its shape says.
        """
        if 'participation' in mode:
            return mode['participation']
        shape = mode['shape']
        return np.array([shape[self.coordinate.index(dof)] for dof in self.references])

    def _fitted_participation(self, shape, direction, residues):
        """The participation that gives back `outer(direction, residues)` exactly with the
        shape `_shape_from` made of them, which is the direction times a signed scale."""
        along = float(direction @ shape[:len(self.responses)])
        return residues / along if along else np.zeros_like(residues)

    def _mode_scalars(self, mode, omega=None):
        """This mode's frequency response, one complex value per line, or at
        `omega` — the scalar half of `_mode_term`, shared with the factored
        CMIF, the fit and Refine so they cannot disagree about what a mode
        sounds like."""
        omega = self.omega if omega is None else omega
        omega_r = 2.0 * np.pi * mode['frequency']
        with np.errstate(divide='ignore', invalid='ignore'):
            q = ((1j * omega) ** self.power
                 / (omega_r ** 2 - omega ** 2
                    + 2j * mode['damping'] * omega_r * omega))
        if omega_r == 0.0:
            q[omega == 0.0] = 1.0 if self.power == 2 else 0.0
        return q

    def synthesis_matrix(self) -> np.ndarray:
        """The synthesis of the confirmed modes, (lines, responses,
        references), in the layout of `matrix`."""
        out = np.zeros_like(self.matrix)
        for mode in self.modes:
            out += self._mode_term(mode)
        return out

    def residual_matrix(self) -> np.ndarray:
        """The measured matrix minus the synthesis of the confirmed modes,
        (lines, responses, references).

        The result is cached against the confirmed modes' frequencies and
        dampings, so a damping typed into a mode's row is in the next
        residual. It does not depend on the cursor, and a drag asks for it
        on every mouse move.
        """
        # The SVD over the residual is 4.7 ms on the airplane's FRFs, a
        # third of a frame at 60 Hz, which is why the drag path must not
        # recompute it. Stamped by the count alone, a damping typed into a
        # confirmed mode's row left the old residual in place (2026-11-03).
        stamp = tuple((float(mode['frequency']), float(mode['damping']))
                      for mode in self.modes)
        if self._residual is None or self._residual_stamp != stamp:
            self._residual = self.matrix - self.synthesis_matrix()
            self._residual_stamp = stamp
            self._cmif = None
            self._trusted_cmif = None
            self._qmif = {}
        residual = self._residual
        assert residual is not None
        return residual

    def synthesis_singular_values(self, include_preview: bool = True
                                  ) -> np.ndarray | None:
        """The singular values of the synthesis CMIF, (k, lines),
        computed without building the synthesis matrix.

        The modal synthesis of m modes has rank m: each mode adds
        `q_k(w) * outer(shape, participation)` (a complex mode adds two such
        terms, `_factors`), so the whole matrix is `U diag(q(w)) V^T` with U
        and V constant over frequency.
        Singular values do not change under a matrix with orthonormal
        columns on the left or orthonormal rows on the right, so U and V
        are each QR-factored once, and the SVD at each line is taken of
        a core at most m by m built from the two R factors, in place of
        the full (responses x references) matrix. The values are the
        same as the full SVD gives, to rounding.

        `include_preview` adds the previewed mode (fitted, not yet
        confirmed). Under the QMIF (`set_indicator`) these are the
        singular values of the synthesis's quadrature part. The result is padded with zero rows up to
        min(responses, references), the number of rows the full SVD
        returns: the extra singular values of a rank-m matrix are zero,
        and the plot's floor test counts rows. None when there is no
        mode to synthesize.
        """
        modes = list(self.modes)
        if include_preview and self.preview is not None:
            modes.append(self.preview)
        return self._singular_values(modes, self.complex_modes) if modes else None

    def shape_set_singular_values(self, shapes: ShapeSet) -> np.ndarray:
        """The singular values of a shape set's own resynthesis of this session's records,
        (k, lines), under the indicator: the set alone, each mode participating as its shape
        says (residues phi phi^T / m).

        This is what any program that reads the set gets from it. The session's own synthesis
        (`synthesis_singular_values`) keeps each reference's participation apart from the
        shape, which the set does not hold, so the two part where the FRFs are not reciprocal.
        The session's modes are left as they are. ValueError for a set the session cannot hold
        (`adopt`).
        """
        return self._singular_values(self._modes_of(shapes)[0], shapes.is_complex)

    def _singular_values(self, modes, complex_modes) -> np.ndarray:
        """The synthesis of `modes` as `synthesis_singular_values` gives it."""
        # On the drone survey this is the difference between 6.5 s
        # (building a two-gigabyte record array and decomposing 1197x12
        # at every line) and a few milliseconds.
        left, right, scalars = self._factors(modes, complex_modes)
        full = min(len(self.responses), len(self.references))
        r_left = np.linalg.qr(left, mode='r')            # (min(nr,m), m)
        r_right = np.linalg.qr(right, mode='r')          # (min(nc,m), m)
        core = np.einsum('im,fm,jm->fij', r_left, scalars, r_right)
        singular = np.linalg.svd(core, compute_uv=False).T   # (k, freqs)
        if singular.shape[0] < full:
            singular = np.vstack([
                singular, np.zeros((full - singular.shape[0],
                                    singular.shape[1]))])
        return singular

    def _factors(self, modes, complex_modes):
        """The synthesis of `modes`, real or complex, as U diag(q(w)) V^T, under the indicator: (U, V, q), U
        (responses, n), V (references, n), q (lines, n).

        A real mode is one column: its shape, its participation and `_mode_scalars`, all of the
        first two real, so the quadrature part of the term is the quadrature part of the
        scalar. A complex mode is two, the residue's factors with the first pole term and their
        conjugates with the second (`_basis`). Its quadrature part, the real or the imaginary
        part of the term, is (T + conj T)/2 or (T - conj T)/2i, and conj T is the same two
        columns with the scalars conjugated and swapped, so the factoring holds with the
        scalars combined.
        """
        lefts, rights, scalars = [], [], []
        for mode in modes:
            shape = mode['shape'][:len(self.responses)]
            participation = self._participation(mode)
            if not complex_modes:
                q = self._mode_scalars(mode)
                lefts.append(shape)
                rights.append(participation)
                scalars.append(q if self.indicator == 'cmif' else quadrature(q, self.power))
                continue
            first, second = self._pole_terms(mode)
            if self.indicator != 'cmif':
                if self.power == 1:
                    first, second = ((first + np.conj(second)) / 2.0,
                                     (second + np.conj(first)) / 2.0)
                else:
                    first, second = ((first - np.conj(second)) / 2j,
                                     (second - np.conj(first)) / 2j)
            lefts += [shape, np.conj(shape)]
            rights += [participation, np.conj(participation)]
            scalars += [first, second]
        return np.stack(lefts, axis=1), np.stack(rights, axis=1), np.stack(scalars, axis=1)

    def synthesis_records(self, include_preview: bool = True) -> np.ndarray:
        """The synthesis of the confirmed modes, and of the previewed mode
        when `include_preview` is set, in the source FRF's record layout,
        (records, lines)."""
        modes = list(self.modes)
        if include_preview and self.preview is not None:
            modes.append(self.preview)
        total = np.zeros_like(self.matrix)
        for mode in modes:
            total += self._mode_term(mode)
        return np.stack([sign * total[:, j, k] for j, k, sign in self._places])

    def _residual_cmif(self):
        residual = self.residual_matrix()
        if self._cmif is None:
            self._cmif = np.linalg.svd(residual, compute_uv=False)[:, 0]
        return self._cmif

    def _search_cmif(self):
        """The residual CMIF a search reads: the drawn one, or with coherence
        each channel at its standing over the band, so a noisy channel's
        lines are not offered as modes."""
        if self._trust is None:
            return self._residual_cmif()
        residual = self.residual_matrix()
        if self._trusted_cmif is None:
            self._trusted_cmif = np.linalg.svd(
                residual * self._trust[None, :, None], compute_uv=False)[:, 0]
        return self._trusted_cmif

    # ---- the indicator drawn: CMIF or QMIF -----------------------------------

    def set_indicator(self, indicator: str) -> None:
        """Draw, search and read Q on the CMIF (`'cmif'`) or the QMIF (`'qmif'`), the
        singular values of the quadrature part (`quadrature`). The modes are always fitted to
        the complex FRFs, and the damping seeds and bands are read off the CMIF; a mode fitted
        with its damping held by hand is scaled to meet the curve drawn (`_fit_mode`)."""
        if indicator not in INDICATORS:
            raise ValueError(f'the indicator is one of {", ".join(INDICATORS)}; '
                             f'not {indicator!r}')
        self.indicator = indicator

    def set_complex(self, complex_modes: bool) -> None:
        """Fit complex modes (True) or real normal modes (False) from the next fit on.

        A complex mode has a complex shape and participation, and its pole and the pole's
        conjugate each carry a residue, the second the conjugate of the first, so the points'
        phases may spread as a non-proportionally damped structure's do (`_basis`). Its scale is
        modal A, set to 2i w_d (w_d the damped natural frequency) and fixed by the drive
        points, which gives a real mode the shape it has mass-normalized. Refused while modes
        are confirmed, since one set holds one kind; any preview is dropped.
        """
        if bool(complex_modes) == self.complex_modes:
            return
        if self.modes:
            raise ValueError(
                f'{len(self.modes)} {"mode is" if len(self.modes) == 1 else "modes are"} '
                f'confirmed as {"complex" if self.complex_modes else "real"} modes, and one '
                'set holds one kind; take them back to fit '
                f'{"real" if self.complex_modes else "complex"} modes')
        self.complex_modes = bool(complex_modes)
        self.preview = None

    def _indicated(self, matrix: np.ndarray) -> np.ndarray:
        """`matrix` as the indicator decomposes it: itself, or its quadrature part."""
        return matrix if self.indicator == 'cmif' else quadrature(matrix, self.power)

    def measured_singular_values(self) -> np.ndarray:
        """The measured matrix's singular values under the indicator, (k, lines)."""
        return np.linalg.svd(self._indicated(self.matrix), compute_uv=False).T

    def residual_singular_values(self) -> np.ndarray:
        """The residual's singular values under the indicator, (k, lines)."""
        return np.linalg.svd(self._indicated(self.residual_matrix()), compute_uv=False).T

    def _indicator_curve(self, trusted: bool = False) -> np.ndarray:
        """The residual's first singular value under the indicator: the curve drawn, or with
        `trusted` the one Find Mode searches, each channel weighted by its coherence
        (`_search_cmif`)."""
        if self.indicator == 'cmif':
            return self._search_cmif() if trusted else self._residual_cmif()
        residual = self.residual_matrix()
        trusted = trusted and self._trust is not None
        if trusted not in self._qmif:
            part = quadrature(residual, self.power)
            if trusted:
                part = part * self._trust[None, :, None]
            self._qmif[trusted] = np.linalg.svd(part, compute_uv=False)[:, 0]
        return self._qmif[trusted]

    # ---- suggesting where the next mode is ----------------------------------

    def searched(self,
                 within: tuple[float, float] | None = None
                 ) -> tuple[float, float]:
        """(low, high), the frequency range a suggestion may land in.

        `within` is the plot's view, (low, high) in Hz; zooming to a
        region is how the user says the next mode is in there. Without
        it the whole measured range is searched. The range is clamped to
        the measured range, so a view scrolled past the end of the data
        still searches data, and a view entirely outside the data gives
        the whole range.
        """
        # The view is the only way to narrow the search. There used to
        # be a pair of draggable bounds as well, shading the rest of the
        # plot out, and this intersected the two. They added nothing: the
        # answer was almost always the view, and saying the same thing
        # twice meant zooming and then dragging two bars to match.
        if within is None:
            return self.span
        near, far = sorted((float(within[0]), float(within[1])))
        low, high = max(self.span[0], near), min(self.span[1], far)
        # a view entirely off the end of the data leaves nothing between
        # them; there is no mode out there to find, so the whole range
        # answers rather than an empty one
        return (low, high) if low < high else self.span

    def suggest(self, within: tuple[float, float] | None = None,
                modes_only: bool = False) -> tuple[float, float] | None:
        """Move the pending mode to the most prominent residual CMIF peak
        and return its (frequency, damping).

        With `modes_only`, a peak must also hold `NEIGHBOR_FLOOR` of the
        measurement at its line to be offered, and when none does the
        pending mode stays and the answer is None: what a loop with no
        person watching reads as nothing left to fit.

        `within` is the plot's view, as for `searched`; without it the
        whole measured range is searched. Peaks are ranked by
        prominence, not height: how far a peak stands above the median
        of the log CMIF around it (at least 25 lines either side), which
        is how a peak looks on the plot. The CMIF of accelerance grows
        as frequency squared, so ranked by raw height the tallest
        residual line is nearly always a shoulder of the highest dense
        cluster.

        Lines inside a confirmed mode's half-power width are skipped,
        unless the residual there has a shape the confirmed modes do not
        explain (`_another_mode_at`). Subtracting a fitted mode is exact
        only when the mode is alone; in a cluster it leaves a ridge that
        keeps the shape of the mode that left it, while the second mode
        of a repeated pair, at the same frequency, has a shape of its
        own. When no local peak qualifies, the tallest free line is
        taken. The frequency and damping are then found by `search`, and
        the pending mode's held damping is released. The cursor can
        still be dragged anywhere by hand.
        """
        # Prominence, not height: ranked by height, ten
        # Confirms on a real survey all landed inside a single 1340 Hz
        # cluster and never reached the 64 Hz fundamental an engineer
        # would fit first. Ranked by prominence, the same ten Confirms
        # landed on the set of modes the survey's engineer had picked by
        # hand.
        #
        # The half-power exclusion exists because, without it, the ridge
        # a cluster's imperfect subtraction leaves kept the same line the
        # tallest, and the loop confirmed fourteen modes at one frequency
        # without moving on. Frequency alone cannot tell that ridge from
        # a real neighbor (a repeated pair's second mode was shadowed for
        # exactly that reason), and shape can.
        s1 = self._indicator_curve(trusted=True)
        low, high = self.searched(within)
        inside = (self.frequencies >= low) & (self.frequencies <= high)
        if not inside.any():
            # a view narrower than the line spacing, or one falling
            # between two lines: nothing to choose from, so widen to
            # everything rather than refuse to suggest
            inside = np.ones(len(s1), dtype=bool)
        free = inside.copy()
        for mode in self.modes:
            free &= np.abs(self.frequencies
                           - mode['frequency']) > self._claim(mode)
        if not free.any():
            free = inside
        interior = [i for i in range(1, len(s1) - 1)
                    if inside[i]
                    and s1[i] >= s1[i - 1] and s1[i] >= s1[i + 1]
                    and (free[i] or self._another_mode_at(i))]
        if modes_only:
            measured = np.linalg.svd(
                self._indicated(self.matrix)
                * (1.0 if self._trust is None else self._trust[None, :, None]),
                compute_uv=False)[:, 0]
            interior = [i for i in interior
                        if s1[i] >= self.NEIGHBOR_FLOOR * measured[i]]
            if not interior:
                return None
        if interior:
            rank = prominence(s1, interior,
                              prominence_window(int(np.count_nonzero(inside))))
            index = interior[int(np.argmax(rank))]
        else:
            candidates = np.where(free)[0]
            index = int(candidates[np.argmax(s1[candidates])])
        frequency, damping = self.search(index)
        self.pending = {'frequency': frequency,
                        'damping': damping,
                        'description': self.pending['description'],
                        'overridden': False}
        return self.pending['frequency'], self.pending['damping']

    #: how much of a residual peak's direction may lie in the confirmed
    #: modes' span before the peak is theirs. The threshold has to sit
    #: below the *blends*, not merely below pure ridge: measured on the
    #: plate's repeated pair, leftover ridge projects 0.99 onto the mode
    #: that left it and the pair's second tooth 0.002 — but in a dense
    #: worked-over cluster, an unfit neighbor's skirt mixed with fit
    #: error projects 0.25-0.30, and at 0.5 the loop fit one of those
    #: 0.26 Hz from a confirmed mode. 0.1 passes only what the confirmed
    #: modes explain almost none of, which is what a genuinely new mode
    #: looks like.
    RIDGE_FRACTION = 0.1

    #: how much of the measurement a residual peak must hold to be a
    #: mode of its own. Shape alone stopped being enough once a fit came
    #: out nearly exact (four search passes, 2026-10-11): a confirmed
    #: mode subtracted almost perfectly leaves at its own line only the
    #: tails of everything else, whose shape is nobody's confirmed mode
    #: — and log prominence makes a remainder that small look as tall
    #: as anything. The cruel cluster's 20 Hz mode then left 2.5 % of
    #: its line, offered as a second mode and fit at z = 0.26 on top of
    #: the first. A genuine neighbor is a mode, not a remainder: the
    #: second tooth of a repeated pair held 0.42 of the measurement on
    #: the synthetic pair and 0.39 on the plate's 1142 Hz pair, four
    #: times this floor, as the remainder is four times under it.
    NEIGHBOR_FLOOR = 0.1

    def _claim(self, mode: Mapping[str, Any]) -> float:
        """How far either side of a confirmed mode's frequency is its own,
        in Hz: its half-power half-width, damping times frequency, and
        never less than half the line spacing, so the line it sits on is
        always its own.

        Without the floor a mode whose damping collapsed to the search's
        least claimed less than a line. On FRFs 2 Hz apart with one line
        forty times its neighbors at 530 Hz, the fit confirmed five modes
        within half a hertz of it at 0.01 %, each a little off the line
        and so leaving it free to be offered again.
        """
        # found on the raw plate stream (2026-09-03), reproduced with a
        # planted spike and fixed 2026-10-18
        if self.frequencies.size < 2:
            return float(mode['damping'] * mode['frequency'])
        nearest = int(np.argmin(np.abs(self.frequencies - mode['frequency'])))
        half_line = 0.5 * self._spacing(nearest)
        return max(float(mode['damping'] * mode['frequency']), half_line)

    def _another_mode_at(self, index: int) -> bool:
        """Whether the residual at this line belongs to a mode not yet
        confirmed, judged by shape.

        Asked only for a peak inside a confirmed mode's half-power
        width. The test is against the *span* of every confirmed mode
        covering the line, not each shape one at a time: the ridge left
        in a worked-over cluster is a blend of the modes taken from it,
        and a blend can sit below any per-mode MAC threshold while
        lying entirely in their span. Two SVDs of one line, on a Find
        Mode click — never on the drag path.
        """
        # A confirmed mode narrower than a line is that line, not a
        # resonance with a width a second mode could share, so nothing more
        # is offered inside its claim by shape. A one-line spike forty times
        # its neighbors on the plate's FRFs took four of five automatic
        # modes, each at the search's least damping, once each confirm took
        # out exactly what its fit found: the real-mode fit leaves the
        # line's complex part, which lies outside the confirmed shapes' span
        # and so passed the test below. The plate's repeated pair at
        # 1142 Hz, 2 % wide, is still found.
        here = self.frequencies[index]
        if any(abs(here - mode['frequency']) <= self._claim(mode)
               and mode['damping'] * mode['frequency'] < 0.5 * self._spacing(index)
               for mode in self.modes):
            return False
        covering = [mode['shape'][:len(self.responses)]
                    for mode in self.modes
                    if abs(here - mode['frequency'])
                    <= self._claim(mode)]
        basis = np.array([shape for shape in covering
                          if np.vdot(shape, shape).real > 0.0]).T
        if basis.size == 0:
            # adopted modes with no shape on these DOFs: nothing to
            # compare, so the frequency exclusion stands
            return False
        rows = 1.0 if self._trust is None else self._trust[:, None]
        u, s, _vh = np.linalg.svd(self.residual_matrix()[index] * rows)
        measured = float(np.linalg.svd(self.matrix[index] * rows,
                                       compute_uv=False)[0])
        if not s[0] >= self.NEIGHBOR_FLOOR * measured:
            return False
        q, _ = np.linalg.qr(basis * rows)
        return float(np.linalg.norm(q.conj().T @ u[:, 0]) ** 2) \
            < self.RIDGE_FRACTION

    def move_to(self, frequency: float, damping: bool = True) -> None:
        """Move the pending mode to `frequency`, in Hz, where the cursor is.

        With `damping` True (the default), and the damping not held by
        hand, the damping is searched at the new frequency
        (`search_damping`). The residual is cached against the confirmed
        modes, so this costs one small SVD at the cursor line and a
        one-dimensional search over a few dozen lines. A caller that
        cannot afford even that, such as a drag that is already running
        behind, passes False and the damping is left as it was. Any
        preview is dropped. A frequency outside the measured range raises
        ValueError: there is nothing there to fit.
        """
        # This used to be free by necessity: the damping estimate meant
        # a full SVD of the residual on every mouse move, until the
        # residual was cached against the modes.
        if not self.span[0] <= float(frequency) <= self.span[1]:
            raise ValueError(f'{float(frequency):g} Hz is outside the {self.span[0]:g} to '
                             f'{self.span[1]:g} Hz these FRFs measure')
        self.pending['frequency'] = float(frequency)
        if damping and not self.pending['overridden']:
            # seeded from the half-power width *at this line*, never
            # from the previous tick's answer. The residual cost over
            # damping often has two minima — a sharp fit to the narrow
            # peak and a fat one that also swallows the shoulders — and
            # a search seeded from the last answer stayed in whichever
            # basin the drag entered first: the same line gave different
            # dampings depending on where the cursor had come from, and
            # the synthesis jumped between solutions mid-drag. Seeded
            # locally, the answer is a pure function of the line.
            self.pending['damping'] = self.search_damping(frequency)
        self.preview = None       # fitted somewhere else, if at all

    def override_damping(self, damping: float) -> None:
        """Hold the pending mode's damping at `damping` (a fraction of
        critical), clipped to 1e-4 to 0.5.

        The pending mode keeps this value until Find Mode suggests again
        or a confirm resets it. Where two solutions sit at nearly the
        same frequency they differ in damping, and the automatic search
        finds only one of them; holding the damping chooses which one
        the fit lands on. Any preview is dropped.
        """
        self.pending['damping'] = float(np.clip(damping, 1e-4, 0.5))
        self.pending['overridden'] = True
        self.preview = None

    def pending_curve(self, unit_system: Any | None = None
                      ) -> tuple[np.ndarray, np.ndarray]:
        """The SDOF magnitude curve of the pending (frequency, damping),
        as (frequencies, values).

        This is the curve drawn under the cursor to show how sharp a
        mode is about to be fitted. Its peak is scaled to meet the
        residual CMIF at the cursor's line, and its width shows the
        damping, which is what lets a vertical drag set the damping. It
        covers max(6ζ, 0.015) times the frequency either side of the
        cursor, and at least two lines. It is closed form (no SVD, no
        least squares), so it can be redrawn on every mouse move.

        `unit_system` converts the values the way the plotted CMIF is
        converted: the session works in SI and the plot draws display
        units. When no fit record has a defined dimension, the values
        are returned unconverted.
        """
        # Without the conversion, on in-lbf-s data the SI-valued curve
        # was drawn a couple of orders of magnitude below the curves it
        # was meant to meet, which on screen looks like not being drawn
        # at all. It passed every test, because the test fixture's units
        # were undefined and undefined values display as they stand.
        frequency = self.pending['frequency']
        damping = self.pending['damping']
        index = int(np.argmin(np.abs(self.frequencies - frequency)))
        band = self._search_band(index, max(2.0 * damping, 0.005))
        omega = self.omega[band]
        omega_r = 2.0 * np.pi * max(frequency, 1e-9)
        q = ((1j * omega) ** self.power
             / (omega_r ** 2 - omega ** 2 + 2j * damping * omega_r * omega))
        q = np.abs(self._indicated(q))
        peak = float(q.max()) or 1.0
        height = float(self._indicator_curve()[index])
        values = np.asarray(height * q / peak, dtype=np.float64)
        return self.frequencies[band], self._displayed(values, unit_system)

    def _displayed(self, values, unit_system):
        """CMIF-valued `values` in the units the plotted CMIF is drawn
        in, or unconverted when `unit_system` is None."""
        if unit_system is None:
            return values
        # the dimension the plotted CMIF was converted by: with one
        # dimension across the fit rows the CMIF scales by exactly this
        # factor, and mixed or undefined rows draw as they stand — the
        # same rule as display_ordinate
        dim = next((self.frf.ordinate_dim[i] for i in self.rows
                    if self.frf.ordinate_dim[i] != UNKNOWN), None)
        return values if dim is None else unit_system.from_si(values, dim)

    def estimate_damping(self, frequency: float) -> float:
        """The half-power damping estimate at the line nearest
        `frequency`, read from the residual CMIF.

        A side that never falls to half power borrows the other side's
        width; with no crossing on either side the estimate is 0.01. The
        result is clipped to 1e-4 to 0.5. This is the seed the searches
        start from, not the damping a fit uses.
        """
        s1 = self._residual_cmif()
        index = int(np.argmin(np.abs(self.frequencies - frequency)))
        return self._half_power(s1, index)

    def half_power(self, frequency: float | None = None, *,
                   unit_system: Any | None = None,
                   warn: bool = True) -> HalfPower:
        """Read Q from the half-power width of the residual CMIF peak
        under the cursor, or at `frequency`.

        This is the readout beside the fit: the peak the cursor sits on,
        its frequency, the two half-power crossings, Q and the damping
        ratio they give, read off the residual CMIF the cursor works on
        (`core.half_power.read_half_power`). For one FRF the CMIF is its
        magnitude, so the reading is that FRF's peak. It is a reading of
        the curve, not a fit, and it differs from the fitted damping
        where the curve is not one clean mode: a close pair reads as one
        wide peak, and the fit's search does not. Reading it costs a
        climb along the cached CMIF, so a cursor can show it on every
        move.

        Parameters
        ----------
        frequency : float, optional
            A frequency on the peak to read, in Hz; the pending mode's
            (the cursor's) when omitted.
        unit_system : UnitSystem, optional
            The height is converted to these units, as the plotted CMIF
            is (`pending_curve`); SI when omitted.
        warn : bool, default True
            Warn a missing crossing or too few lines as a
            `HalfPowerWarning`; the notes are kept on the reading either
            way.

        Returns
        -------
        HalfPower
            The reading.
        """
        near = (self.pending['frequency'] if frequency is None
                else float(frequency))
        reading = read_half_power(self.frequencies, self._indicator_curve(), near,
                                  fraction=INDICATOR_FRACTION[self.indicator],
                                  warn=warn, stacklevel=2)
        height = float(self._displayed(np.array([reading.height]),
                                       unit_system)[0])
        return replace(reading, height=height)

    def _half_power(self, s1, index):
        """Damping from the half-power points around a CMIF peak.

        A side that never crosses (a shoulder, or the edge of the band)
        borrows the other side's width; neither crossing falls back to a
        nominal 1 %.
        """
        # the crossings are found where the half-power readout finds
        # them (`core.half_power.crossings`); this kept its own loop
        # until the readout arrived, and two loops over one rule drift
        f = self.frequencies
        low, high = crossings(f, s1, index, s1[index] * HALF_POWER)
        peak = f[index]
        if low is None and high is None:
            return 0.01
        width = ((high - low) if low is not None and high is not None
                 else 2.0 * abs((high if high is not None else low) - peak))
        return float(np.clip(width / (2.0 * peak), 1e-4, 0.5)) if peak else 0.01

    # ---- fitting one mode ---------------------------------------------------

    def fit_pending(self) -> dict[str, Any]:
        """Fit the pending mode where the cursor is, without adding it,
        and return it.

        Unless the damping is held by hand, it is searched at the cursor
        first (`search_damping`, as `move_to` does), so the fit uses the
        damping the cursor's curve showed. The shape is then computed and
        the result held as `preview`: the synthesis and the MAC show it,
        and Confirm adopts it. With the damping held by hand, the mode's
        amplitude is scaled so its own CMIF at the cursor meets the
        residual CMIF there, by a factor between 0.25 and 4.

        The returned mode is a dict of `frequency`, `damping`, `shape`
        (over `coordinate`), `description` and `scaled` (False when no
        drive point set the scale).
        """
        if not self.pending['overridden']:
            # the residual search, as the cursor's own estimate is
            # (`move_to`): this read the half-power width, which the
            # search replaced, so a dragged fit took a damping other than
            # the one its parabola showed (2026-10-13, found by the
            # website pass)
            self.pending['damping'] = self.search_damping(
                self.pending['frequency'])
        self.preview = self._fit_mode(self.pending['frequency'],
                                      self.pending['damping'],
                                      self.pending['description'],
                                      pin=self.pending['overridden'])
        return self.preview

    def confirm(self, frequency: float | None = None,
                damping: float | None = None,
                description: str | None = None) -> dict[str, Any]:
        """Add the pending mode to the confirmed modes, and return it.

        `frequency`, `damping` and `description` replace the pending
        values when given. The preview is used when it was fitted at the
        same frequency and damping; otherwise the mode is fitted here.
        The modes are kept sorted by frequency, the confirm order is
        recorded in `confirmed`, and the pending description and any
        held damping are cleared. A session keeping DOFs of an adopted set
        it does not fit raises ValueError, since the new mode would have
        no value at them.
        """
        if self.kept:
            raise ValueError(
                f'the set also holds {self.kept[0]}'
                f'{"" if len(self.kept) == 1 else f" and {len(self.kept) - 1} more DOFs"}, '
                'which this fit does not measure, so a new mode would have no value there; '
                'fit a new set to add a mode')
        frequency = (self.pending['frequency'] if frequency is None
                     else float(frequency))
        damping = (self.pending['damping'] if damping is None
                   else float(damping))
        description = (self.pending['description'] if description is None
                       else description)
        mode = self.preview
        if (mode is None or mode['frequency'] != frequency
                or mode['damping'] != damping):
            mode = self._fit_mode(frequency, damping, description,
                                  pin=self.pending['overridden'])
        mode['description'] = description
        mode['pick'] = (float(mode['frequency']), float(mode['damping']))
        self.modes.append(mode)
        self.confirmed.append(mode['pick'])
        self.modes.sort(key=lambda entry: entry['frequency'])
        self.pending['description'] = ''
        self.pending['overridden'] = False
        self.preview = None
        return mode

    def _fit_mode(self, frequency, damping, description, pin=False):
        """One real normal mode from the residual.

        The shape direction is the residual's first left singular vector at
        the peak line, rotated to the nearest real vector; the residues
        come from a least-squares fit of the SDOF term over the half-power
        band, one per reference; a drive point ties down the
        mass-normalized scale. The residues are kept beside the shape as
        its participation (`_participation`), which is what the residual
        loses when the mode is confirmed.
        """
        index = int(np.argmin(np.abs(self.frequencies - frequency)))

        band = self._band(index)
        q = self._mode_scalars({'frequency': frequency, 'damping': damping}, self.omega[band])
        if self.weights is None:
            measured, weights = self._line_vector(index), 1.0
        else:
            measured, weights = self._band_vector(index, band, q)
        if self.complex_modes:
            return self._fit_complex_mode(frequency, damping, description, pin, index, band,
                                          measured)
        direction = self._nearest_real(measured, weights)
        projected, root = self._projected(direction, band)
        q = q * root
        weight = float(np.sum(np.abs(q) ** 2)) or 1.0
        residues = np.real(np.conj(q) @ projected) / weight   # one per ref

        # The parabola's crown is a promise the fit keeps — but only
        # for a fit the user *aimed*. With the damping held by hand,
        # the amplitude is scaled so this mode's own CMIF at the fitted
        # line meets the residual CMIF there, the very value the
        # cursor's parabola showed, or on the QMIF its QMIF meets the
        # residual QMIF, which the parabola shows there: the CMIF's
        # height there counts the in-phase response of modes outside the
        # band, which is not this mode's. The plain band LSQ traded that peak
        # away whenever the held damping differed from the data's, up
        # to 25 % low at twice the true width. For an *automatic* fit
        # the pin is exactly wrong, and it shipped on for one day: in a
        # dense cluster the residual's peak is several modes deep, and
        # pinning each rank-one fit to the whole of it let an auto loop
        # stack fourteen modes at one frequency, each inflated toward a
        # total forty times the measurement. The least squares knows
        # how much of the residual its one direction explains; the pin
        # only knows what the user meant — so it applies only when the
        # user has said what they mean.
        if pin:
            q_line = self._mode_scalars({'frequency': frequency, 'damping': damping},
                                        self.omega[[index]])[0]
            # the mode's singular value at the line, near enough: its scalar's size there under
            # the indicator times the residues' length, the direction being a unit vector
            base = float(np.abs(self._indicated(q_line)) * np.linalg.norm(residues))
            target = float(self._indicator_curve()[index])
            if base > 0 and np.isfinite(base) and target > 0:
                residues = residues * float(
                    np.clip(target / base, 0.25, 4.0))

        shape, scaled = self._shape_from(direction, residues)
        return {'frequency': frequency, 'damping': damping,
                'shape': shape, 'description': description,
                'scaled': scaled,
                'participation': self._fitted_participation(shape, direction, residues),
                'mpc': phase_collinearity(measured)}

    def _fit_complex_mode(self, frequency, damping, description, pin, index, band, measured):
        """One complex mode from the residual (`_fit_mode`, `set_complex`).

        The shape direction is the complex shape the residual gives at the
        line, kept complex. Each reference's participation is a complex
        least squares of the first-order term over the band, every response
        at its weight with coherence: the residual's column for that
        reference against direction times participation on the first pole
        term and their conjugates on the second, which is linear in the
        participation's real and imaginary parts. A held damping scales the
        result to meet the curve drawn, as for a real mode.
        """
        mode = {'frequency': frequency, 'damping': damping}
        norm = float(np.linalg.norm(measured))
        direction = measured / norm if norm else measured
        first, second = self._pole_terms(mode, self.omega[band])
        # (lines, responses) for the participation's real and imaginary parts
        along_real = (first[:, None] * direction[None, :]
                      + second[:, None] * np.conj(direction)[None, :])
        along_imag = 1j * (first[:, None] * direction[None, :]
                           - second[:, None] * np.conj(direction)[None, :])
        root = (np.ones((len(first), len(self.responses))) if self.weights is None
                else np.sqrt(self.weights[band]))
        columns = np.stack([(along_real * root).ravel(), (along_imag * root).ravel()], axis=1)
        stacked = np.vstack([columns.real, columns.imag])
        residual = self.residual_matrix()[band] * root[:, :, None]
        targets = residual.reshape(-1, len(self.references))
        solved = np.linalg.lstsq(stacked, np.vstack([targets.real, targets.imag]),
                                 rcond=None)[0]
        participation = solved[0] + 1j * solved[1]
        if not pin:
            participation = participation * self._whole_residual_share(mode, direction,
                                                                       participation)
        if pin:
            term = self._mode_term_at(mode, direction, participation, index)
            base = float(np.linalg.svd(self._indicated(term), compute_uv=False)[0])
            target = float(self._indicator_curve()[index])
            if base > 0 and np.isfinite(base) and target > 0:
                participation = participation * float(np.clip(target / base, 0.25, 4.0))
        shape, scaled, fitted, modal_a = self._complex_shape_from(direction, participation,
                                                                  frequency, damping)
        return {'frequency': frequency, 'damping': damping,
                'shape': shape, 'description': description,
                'scaled': scaled, 'participation': fitted, 'modal_a': modal_a,
                'mpc': phase_collinearity(measured)}

    def _whole_residual_share(self, mode, left, right):
        """The factor, from 0 to 1, a complex mode fitted over its band is
        scaled by so it explains the most of the whole residual: the least
        squares of one real scale over every line, each channel at its
        weight with coherence.

        The band's least squares cannot raise the residual over the band,
        but it says nothing of the lines outside it, and a complex mode's
        term does not die away there as a real mode's does. Any real part of
        its first-order residue answers in accelerance as a term growing in
        proportion to frequency above the pole, where a real mode's tends to
        its mass line. On the plate survey's FRFs the automatic loop picked
        complex modes at 3 to 18 Hz from noise, each fitted over a band a
        few lines wide, and their tails took the resynthesis error over the
        whole range to 4.7 times the measurement. Scaled so, a confirmed
        mode never raises the whole residual, and a mode the band fits well
        keeps a factor of one.
        """
        first, second = self._pole_terms(mode)
        residue = np.outer(left, right)
        with np.errstate(invalid='ignore', over='ignore'):
            term = (first[:, None, None] * residue[None]
                    + second[:, None, None] * np.conj(residue)[None])
        residual = self.residual_matrix()
        if self.weights is not None:
            root = np.sqrt(self.weights)[:, :, None]
            term, residual = term * root, residual * root
        size = float(np.sum(np.abs(term) ** 2))
        if not np.isfinite(size) or size <= 0.0:
            return 1.0
        share = float(np.real(np.vdot(term, residual))) / size
        return float(np.clip(share, 0.0, 1.0))

    def _mode_term_at(self, mode, left, right, index):
        """A complex mode's term at one line, (responses, references), from its residue's
        factors."""
        first, second = self._pole_terms(mode, self.omega[[index]])
        residue = np.outer(left, right)
        return first[0] * residue + second[0] * np.conj(residue)

    def _complex_shape_from(self, direction, residues, frequency, damping):
        """(shape over the coordinate, scaled?, participation, modal A) of a complex mode
        from a unit complex direction and one first-order residue per reference.

        Modal A is 2i w_d, the value that makes the first-order form of a real
        mass-normalized mode give its second-order FRF (`ShapeSet.synthesize_frf`), so a
        nearly real mode comes out with nearly its mass-normalized shape. A drive point's
        residue is psi_k^2 / A, and with psi = c * direction each drive point gives
        c^2 = A residue_k / direction_k; the votes are averaged weighted by |direction_k|^2,
        as `_shape_from` weights a real mode's, since a drive near a node has no standing on
        scale. Without a drive point, c is the root of |A| times the residues' length and the
        flag says the scale is a convention.
        """
        omega_d = 2.0 * np.pi * frequency * np.sqrt(1.0 - damping ** 2)
        modal_a = 2j * omega_d
        row = {dof: k for k, dof in enumerate(self.responses)}
        votes = [(modal_a * residues[k] / direction[row[dof]], abs(direction[row[dof]]) ** 2)
                 for k, dof in enumerate(self.references)
                 if dof in row and abs(direction[row[dof]]) > 1e-6]
        if votes:
            squared = sum(v * w for v, w in votes) / sum(w for _v, w in votes)
        else:
            squared = abs(modal_a) * float(np.linalg.norm(residues))
        scale = np.sqrt(complex(squared)) if squared != 0 else 1.0
        shape = np.empty(len(self.coordinate), dtype=np.complex128)
        shape[:len(self.responses)] = scale * direction
        participation = residues / scale
        for position, dof in enumerate(self.coordinate[len(self.responses):],
                                       start=len(self.responses)):
            shape[position] = modal_a * participation[self.references.index(dof)]
        return shape, bool(votes), participation, modal_a

    @staticmethod
    def _nearest_real(vector, weights=1.0):
        """The nearest real unit vector: rotate by half the phase of the
        (weighted) sum of squares."""
        direction = np.real(
            vector * np.exp(-0.5j * np.angle(np.sum(weights * vector ** 2))))
        norm = np.linalg.norm(direction)
        return direction / norm if norm else direction

    def _line_direction(self, index):
        """The shape direction the residual gives at one line, real (`_line_vector`)."""
        return self._nearest_real(self._line_vector(index))

    def _line_vector(self, index):
        """The complex shape the residual gives at one line. With coherence
        the references' pattern comes from the channels at their weights, and
        each channel's value is then its own least squares on that pattern,
        which no weight on the channel alone can change."""
        line = self.residual_matrix()[index]
        if self.weights is None:
            u, _s, _vh = np.linalg.svd(line)
            return u[:, 0]
        return line @ self._reference_pattern(index)

    def _reference_pattern(self, index):
        """The references' pattern at a line, the channels at their weights."""
        line = self.residual_matrix()[index]
        root = np.sqrt(self.weights[index])[:, None]
        _u, _s, vh = np.linalg.svd(line * root, full_matrices=False)
        return vh[0].conj()

    def _band_vector(self, index, band, q):
        """The complex shape over a band with coherence, and the channels'
        mean weights: each channel's weighted least squares on this mode's
        SDOF term, so the channel's better lines set its value where one
        line would carry its noise."""
        lines = self.weights[band]
        along = self.residual_matrix()[band] @ self._reference_pattern(index)
        above = np.sum(lines * np.conj(q)[:, None] * along, axis=0)
        below = np.sum(lines * (np.abs(q) ** 2)[:, None], axis=0)
        values = np.divide(above, below, out=np.zeros_like(above),
                           where=below > 0.0)
        return values, lines.mean(axis=0)

    def _projected(self, direction, band):
        """The residual over a band projected on a direction, (lines,
        references), and what the SDOF term is multiplied by to stand in the
        same least squares. Without coherence these are the plain projection
        and one. With it, each line's channels count by their weights, and
        the whitened projection and term give that weighted least squares
        through the plain formulas."""
        residual = self.residual_matrix()[band]
        if self.weights is None:
            return np.einsum('j,ljk->lk', direction, residual), np.ones(len(residual))
        lines = self.weights[band]
        root = np.sqrt(np.sum(lines * direction ** 2, axis=1))
        projected = np.einsum('lj,ljk->lk', lines * direction, residual)
        return (np.divide(projected, root[:, None], out=np.zeros_like(projected),
                          where=root[:, None] > 0.0), root)

    def _shape_from(self, direction, residues):
        """(shape over the coordinate, scaled?) from a unit direction
        and one residue per reference.

        Mass-normalized scale: residue_jk = phi_j phi_k, so a reference
        that was also measured as a response — a drive point — says
        what phi_k is: ratio_k = A_k / u_k is phi_k-squared up to the
        common scale. Each drive point votes, weighted by u_k squared —
        how much of the mode actually lives at that drive — because a
        drive point near a node has no standing on scale: the plate's
        647 Hz mode sat on one shaker's node, that drive's noise-signed
        ratio averaged the scale down by half, and the synthesis
        visibly missed the CMIF. A ratio still negative after the sign
        convention below is that same noise self-declared — a true
        drive-point residue is phi_k squared, never negative — and is
        discarded rather than voted.

        A shape is only defined up to sign, so when the *weighted
        consensus* is negative the SVD's sign was against the residues:
        both flip, and an all-negative vote scales normally. Without
        any usable vote — no drive point measured, or every one nodal —
        the residue magnitudes stand in and the returned flag says so.
        """
        row = {dof: k for k, dof in enumerate(self.responses)}
        votes = [(residues[k] / direction[row[dof]],
                  float(direction[row[dof]]) ** 2)
                 for k, dof in enumerate(self.references)
                 if dof in row and abs(direction[row[dof]]) > 1e-6]
        if sum(ratio * weight for ratio, weight in votes) < 0:
            direction, residues = -direction, -residues
            votes = [(-ratio, weight) for ratio, weight in votes]
        kept = [(ratio, weight) for ratio, weight in votes if ratio > 0]
        if kept:
            squared = (sum(ratio * weight for ratio, weight in kept)
                       / sum(weight for _ratio, weight in kept))
        else:
            squared = float(np.linalg.norm(residues))
        scale = np.sqrt(squared) if squared > 0 else 1.0

        shape = np.empty(len(self.coordinate))
        shape[:len(self.responses)] = scale * direction
        for position, dof in enumerate(self.coordinate[len(self.responses):],
                                       start=len(self.responses)):
            k = self.references.index(dof)
            shape[position] = residues[k] / scale if scale else 0.0
        return shape, bool(kept)

    def refine_residues(self) -> int:
        """Fit the confirmed modes again, neighbors together, and return
        how many modes were refined (0 with none confirmed).

        Each mode was fit on the residual as it stood when it was
        confirmed, so the first of a close pair was fit on data that
        still held the second mode's tail, and its residues took up part
        of it. Its pole was searched alone too, within 1.5 lines and short
        of each confirmed neighbor's half-power width (`search`), so where
        half-power widths overlap the poles come out biased as well, and
        the amplitudes with them. Here modes whose bands (3ζf either side,
        at least two lines) overlap are fitted together as a cluster, on
        the measurement minus the other modes at their current residues.
        Lines far from every mode are left out, because they hold only
        what was never fitted, and a full-band solve would spread that
        into the shapes.

        In each cluster the poles are first searched together
        (`_joint_poles`). The residues are then fitted with the poles
        held. Where close modes have similar shapes that least squares is
        badly conditioned and noise moves amplitude between them, so each
        cluster compares five candidates: the plain least-squares answer,
        three answers regularized toward the current residues (ridge
        weights 0.01, 0.05 and 0.2 of the mean diagonal), and the current
        residues themselves. The shapes and participations of the best of
        them are then fitted to every record at once (`_refit_shapes`). All
        are tried at the current poles and at the jointly searched ones, and
        the candidate whose synthesized CMIF is closest to the measured CMIF
        over the cluster's band is kept, poles and all, so refining cannot
        make that score worse. The score compares the curves' heights and
        the shapes their singular vectors give, on as many curves as the
        cluster has modes, since the weaker of two close modes often peaks
        on the second alone. The curves count in proportion to their height,
        so the first has the most say.

        Modes outside the band leave a mass line and a stiffness line in it,
        which the refit and the score both allow for. The synthesis drawn is
        of the confirmed modes alone, so where such modes are strong a
        refined fit can leave a gap under the measured curve that closing
        would bend the shapes.

        A mode alone in its cluster has its pole searched and its shape
        fitted again the same way (`_lone_pole`), so a frequency placed a
        little off the peak is moved to it. The shapes are then fitted twice
        more, each cluster against the others as refined. With coherence
        weights, each response channel's equations are weighted by its
        coherence weight.

        Any preview is dropped. Each mode keeps the pole it was confirmed
        at as its pick (`pick`), which is what `confirmed` holds, so taking
        a refined mode back or replaying the fit still finds it.
        """
        # Why a ladder of candidates and not one solve: the plain joint
        # solve shipped first and its failure was caught by eye. With
        # close poles and similar shapes, the least squares turned
        # measurement noise into amplitude swaps between the pair; the
        # shapes' directions stayed right while the synthesized CMIF
        # moved visibly away from the measured one. Regularizing toward
        # the sequential answer reduces the swap, but no fixed weight
        # suits both a parallel pair and a well-separated one. The
        # residues are optimized on the FRFs and the candidate is chosen
        # on the CMIF, the curve the fit is judged by.
        #
        # Why the poles move here: on a simulated plate test with three
        # modes at 1 % damping whose half-power widths overlap, the
        # one-at-a-time search gave 0.88 %, 0.50 % and 0.68 %, and the
        # amplitudes came out 1.2 to 1.6 times too small, while every
        # mode standing alone came out at 1.00 % (2026-11-15). Residues
        # refitted at those poles cannot make up for them.
        if not self.modes:
            return 0
        self.refined += 1
        bands = self._bands()
        # Modes couple through the solve only when their bands overlap.
        # An accelerance SDOF term tends to a constant at frequencies
        # far above its pole — the mass line — so a low mode's basis
        # column has presence across every higher cluster's lines, and
        # the global joint solve inflated a 64 Hz fundamental fivefold
        # to shim milli-errors across a 1400 Hz cluster's hundreds of
        # lines. Clustered by band overlap, distant modes are not
        # solved for together — but their tails are still in each
        # cluster's lines, so each cluster is solved on the measurement
        # less the other modes at their sequential residues, the same
        # fixed background its ladder judges against. Solved on the
        # measurement as it stood, a 50/53 Hz pair that refits exactly
        # alone came back 1.2 % and 4.0 % off beside a 75 Hz mode
        # (2026-10-11): the pair's residues absorbed the third mode's
        # tail. Overlapping bands make each cluster one run of lines.
        clusters = self._clusters(bands)

        count = len(self.modes)
        refined = [(mode['frequency'], mode['damping'], {}) for mode in self.modes]
        for members in clusters:
            lines, background, basis, prior = self._cluster(members, bands)
            poles = [(self.modes[r]['frequency'], self.modes[r]['damping']) for r in members]
            if len(members) == 1:
                lone = self._lone_pole(members[0], lines, background, basis, prior, poles[0])
                if lone is not None:
                    refined[members[0]] = lone
                continue
            score, shapes = self._ladder(lines, background, basis, prior, poles)
            searched = self._joint_poles(lines, self.matrix[lines] - background, poles)
            if searched is not None:
                trial = np.concatenate([self._basis({'frequency': f, 'damping': z},
                                                    self.omega[lines])
                                        for f, z in searched], axis=1)
                moved, moved_shapes = self._ladder(lines, background, trial, prior, searched)
                # better by more than rounding: poles that were already
                # right must not drift by a last digit from one machine's
                # arithmetic to another's
                if moved < score - 1e-9:
                    poles, shapes = searched, moved_shapes
            for r, (frequency, damping), fitted in zip(members, poles, shapes):
                refined[r] = (frequency, damping, fitted)

        for mode, (frequency, damping, fitted) in zip(self.modes, refined):
            mode['frequency'] = float(frequency)
            mode['damping'] = float(damping)
            mode.update(fitted)
        # Each cluster was fitted against the others as they stood before any of them
        # moved. The shapes are fitted again against where they moved to, so one Refine
        # settles what took two, and Edit Fit, which fits the same way, opens on it.
        for _sweep in range(2):
            for members in clusters:
                fit = *self._cluster(members, bands), [
                    (self.modes[r]['frequency'], self.modes[r]['damping']) for r in members]
                score, _shapes = self._ladder(*fit, rungs=(None,), refit=False)
                moved, shapes = self._ladder(*fit, rungs=(None,))
                if moved < score - 1e-9:
                    for r, fitted in zip(members, shapes):
                        self.modes[r].update(fitted)
        self.modes.sort(key=lambda entry: entry['frequency'])
        # the caches stamp on the frequencies and dampings, which may not
        # have changed — the shapes did, so the residual is stale and must
        # be dropped by hand or the plot goes on drawing the unrefined world
        self._residual = None
        self._cmif = None
        self._trusted_cmif = None
        self._qmif = {}
        self.preview = None
        return count

    def _cluster(self, members, bands):
        """(lines, background, basis, prior) of the modes at `members`: the lines their
        `bands` cover, the other modes' response there (lines, responses, references), the
        modes' own terms (lines, columns; `_basis`: one column a real mode, two a complex
        one) and the residues those columns multiply now (columns, responses x
        references)."""
        lines = np.arange(min(bands[r][0] for r in members),
                          max(bands[r][1] for r in members))
        background = np.zeros((len(lines), len(self.responses), len(self.references)),
                              dtype=np.complex128)
        for r, mode in enumerate(self.modes):
            if r not in members:
                background += np.einsum('fc,cjk->fjk', self._basis(mode, self.omega[lines]),
                                        self._mode_flat(mode))
        basis = np.concatenate([self._basis(self.modes[r], self.omega[lines])
                                for r in members], axis=1)
        prior = np.concatenate([self._mode_flat(self.modes[r]).reshape(
            basis.shape[1] // len(members), -1) for r in members])
        return lines, background, basis, prior

    def _lone_pole(self, r, lines, background, basis, prior, pole):
        """(frequency, damping, what the mode's dict takes) for mode `r`,
        alone in its cluster, at its searched pole, or None when it keeps
        the pole it has (`refine_residues` then fits its shape again there).

        The pole is searched over the mode's `lines` with the other modes
        taken out (`_joint_poles`, which holds it inside two half-power
        half-widths and a factor of four in damping). The shape at the
        searched pole starts as the one Confirm would fit there
        (`_fit_mode`), on the residual of the other modes. At either pole
        the shape is also fitted again (`_refit_shapes`). `basis` and
        `prior` are the mode's terms and residues at its current `pole`.
        Each answer is scored as `_ladder` scores it, and the searched pole
        is kept only when it brings the CMIF over the lines closer.
        """
        # No plain least squares of the residues here, as a cluster's ladder has: a quiet
        # fundamental under a loud cluster came back fourfold inflated from it, because
        # absorbing the cluster's stiffness-line tail fits the measurement better. The
        # shapes' refit allows for that tail, and brings such a mode closer.
        #
        # The pole was not searched at all at first, which left a frequency placed by
        # hand half a line off the peak where it was put, with a damping and amplitude
        # fitted to the wrong frequency.
        searched = self._joint_poles(lines, self.matrix[lines] - background, [pole])
        if searched is None:
            return None
        score, _shapes = self._ladder(lines, background, basis, prior, [pole], rungs=(None,))
        frequency, damping = searched[0]
        mode = self.modes.pop(r)
        try:
            fitted = self._fit_mode(frequency, damping, mode['description'])
        finally:
            self.modes.insert(r, mode)
        trial = self._basis({'frequency': frequency, 'damping': damping}, self.omega[lines])
        width = 2 if self.complex_modes else 1
        moved, (shaped,) = self._ladder(lines, background, trial,
                                        self._mode_flat(fitted).reshape(width, -1),
                                        [(frequency, damping)], rungs=(None,))
        # better by more than rounding, as a cluster's poles must be
        if moved >= score - 1e-9:
            return None
        return frequency, damping, shaped | {'mpc': fitted['mpc']}

    def _ladder(self, lines, background, basis, prior, poles,
                rungs=(0.0, 0.01, 0.05, 0.2, None), refit=True):
        """(score, [what each mode's dict takes]) of the refine's best
        candidate for one cluster, at `poles`, the (frequency, damping) the
        columns of `basis` hold.

        `lines` are the cluster's lines, `background` the other modes over
        them (lines, responses, references), `basis` the cluster's terms
        (lines, columns; `_basis`) and `prior` its current residues
        (columns, responses x references). The score is how far the synthesized
        CMIF lies from the measured one over these lines, relative to the
        measured one, in height and in the shapes its singular vectors give
        (`_first_curves`), on as many curves as the cluster has modes. What
        modes outside the band leave in it counts as explained
        (`_outside_terms`), so a candidate is not passed over for leaving that
        part alone. `rungs` are the ridge fractions tried, None for the
        `prior` residues themselves; with `refit` the best of them then has its
        shapes fitted again (`_refit_shapes`), kept where that scores closer.
        """
        # Each cluster judges its own ladder, on its own band. A
        # global score was tried twice and failed twice: linearly, a
        # quiet fundamental's fivefold inflation cost nothing against a
        # loud cluster's lines; and in log, the noise floor's vote came
        # back. Locally, the mode being judged dominates the lines
        # doing the judging, so a weak mode's sequential rung wins
        # whenever the refit would only be chasing noise — and the
        # never-worse guarantee holds cluster by cluster, in the score
        # each cluster is chosen by. The other clusters stand as a
        # fixed background at their prior residues while one is judged.
        responses, references = len(self.responses), len(self.references)
        target = self.matrix[lines] - background
        if self.weights is None:
            trust = None
            judged = self.matrix[lines]
        else:
            trust = np.sqrt(self.weights[lines])[:, :, None]
            judged = self.matrix[lines] * trust
        # Height and shape, on as many curves as the cluster has modes. Two fits can
        # draw the same CMIF with different shapes, so a pick by height alone can take
        # the worse shapes; and the weaker of two close modes often peaks on the second
        # curve only. The singular vectors are not the mode shapes (they are orthogonal
        # at every line, which close modes are not), but the synthesis's are mixed the
        # same way, so the two sets compare directly. Past the cluster's count a curve
        # holds noise and the modes never fitted. On 60 simulated close pairs fitted as
        # real modes and as complex ones, a pick on the curves' heights left the worst
        # mode's MAC further out by over 0.005 in 15 and 18, and nearer in 3 and 5.
        curves = len(poles)
        measured = _first_curves(judged, curves)
        scale = float(np.linalg.norm(measured)) or 1.0
        root = np.ones((len(lines), 1)) if trust is None else trust[:, :, 0]
        outside = self._outside_terms(lines)

        def scored(pairs):
            """(score, what each mode's dict takes, the pairs) of a candidate, its
            (unit direction, residues) pairs one per mode."""
            entries, adopted = [], []
            for (direction, residues), (frequency, damping) in zip(pairs, poles):
                entry, rows = self._as_mode(direction, residues, frequency, damping)
                entries.append(entry)
                adopted += rows
            synthesis = background + (basis @ np.stack(adopted)).reshape(
                len(lines), responses, references)
            if trust is not None:
                synthesis = synthesis * trust
            synthesis = synthesis + _explained(judged - synthesis, outside, root)
            score = float(np.linalg.norm(_first_curves(synthesis, curves) - measured) / scale)
            return score, entries, pairs

        best = None
        for fraction in rungs:
            flat = (prior if fraction is None
                    else self._cluster_residues(lines, basis, target, prior, fraction))
            pairs = []
            for rows in flat.reshape(len(poles), -1, responses, references):
                matrix = rows[0] if len(rows) == 1 else rows[0] + 1j * rows[1]
                u, _s, _vh = np.linalg.svd(matrix)
                pairs.append((u[:, 0], np.conj(u[:, 0]) @ matrix))
            candidate = scored(pairs)
            if best is None or candidate[0] < best[0]:
                best = candidate
        if refit:
            pairs = self._refit_shapes(target, basis, outside, root,
                                       [direction for direction, _residues in best[2]])
            if pairs is not None:
                candidate = scored(pairs)
                if candidate[0] < best[0]:
                    best = candidate
        return best[:2]

    def _as_mode(self, direction, residues, frequency, damping):
        """(what a mode's dict takes, the residues its `_basis` columns multiply) of a mode
        from its unit direction at the responses and its residue at each reference."""
        responses = len(self.responses)
        if self.complex_modes:
            shape, scaled, participation, modal_a = self._complex_shape_from(
                direction, residues, frequency, damping)
            residue = np.outer(shape[:responses], participation)
            return ({'shape': shape, 'scaled': scaled, 'participation': participation,
                     'modal_a': modal_a}, [residue.real.ravel(), residue.imag.ravel()])
        shape, scaled = self._shape_from(direction, residues)
        participation = self._fitted_participation(shape, direction, residues)
        return ({'shape': shape, 'scaled': scaled, 'participation': participation},
                [np.outer(shape[:responses], participation).ravel()])

    def _outside_terms(self, lines):
        """What modes below and above a band leave in it, (lines, 2): a mass line and a
        stiffness line, each of unit norm, which every record takes its own amount of. No
        columns over a band that holds the 0 Hz line, where one of them has no value."""
        omega = self.omega[lines]
        if np.any(omega <= 0.0):
            return np.zeros((len(lines), 0), dtype=np.complex128)
        terms = [(1j * omega) ** self.power / omega ** 2, (1j * omega) ** self.power]
        return np.stack([term / np.linalg.norm(term) for term in terms], axis=1)

    def _refit_shapes(self, target, basis, outside, root, shapes):
        """The (unit direction, residues) of each mode of a cluster fitted to every record
        of `target` at once, starting from its `shapes` at the responses, or None when there
        is nothing to solve.

        `target` is the measurement less the modes outside the cluster (lines, responses,
        references), `basis` the cluster's terms (`_basis`), `outside` the terms each record
        takes its own amount of (`_outside_terms`) and `root` the weight of each response's
        equations (lines, responses or 1). With every mode's residues held, the shapes are a
        linear least squares, one per response, and with the shapes held, the residues are
        one per reference; the two take turns until neither moves the fit.
        """
        # The ladder's least squares gives each mode a free residue at every record, then
        # keeps the nearest shape times participation of it. What that drops is fitted by
        # nothing: the modes it was shared with are not asked again. Here the product is
        # the unknown throughout. The outside terms matter as much as the refit: without
        # them the tails of modes outside the band bend the shapes, a complex mode's most,
        # whose imaginary part is free to follow them. A refit tried without them on
        # simulated close pairs bettered the worst mode's MAC by over 0.005 in 39 of 233
        # complex fits and worsened it in 9; with them, 107 and none.
        shapes = np.stack(shapes)
        count, width = len(shapes), basis.shape[1] // len(shapes)
        if 2 * len(target) <= basis.shape[1] + outside.shape[1]:
            return None
        columns = _stacked(np.concatenate([basis, outside], axis=1)[:, None, :]
                           * root[:, :, None]).transpose(1, 0, 2)
        records = _stacked(target * root[:, :, None]).transpose(1, 0, 2)
        q, _r = np.linalg.qr(columns[:, :, basis.shape[1]:])
        columns = columns[:, :, :basis.shape[1]]
        columns = columns - q @ (q.transpose(0, 2, 1) @ columns)
        records = records - q @ (q.transpose(0, 2, 1) @ records)
        gram = columns.transpose(0, 2, 1) @ columns                # (responses or 1, m, m)
        moment = columns.transpose(0, 2, 1) @ records              # (responses, m, references)

        def mixing(values):
            """The columns' residues as a linear map of one factor of the product, the other
            being `values` (modes, places): (places, m, m)."""
            out = np.zeros((values.shape[1], count * width, count * width))
            for i, row in enumerate(values):
                at = i * width
                if width == 1:
                    out[:, at, at] = row
                    continue
                out[:, at, at] = out[:, at + 1, at + 1] = row.real
                out[:, at + 1, at], out[:, at, at + 1] = row.imag, -row.imag
            return out

        def values(solved):
            """The unknowns (m, places) as one value per mode and place."""
            return solved if width == 1 else solved[::2] + 1j * solved[1::2]

        def solve(normal, right):
            # each unknown to its own size: an unscaled solve between a strong mode and a
            # weak one loses the weak one's digits
            size = np.sqrt(np.diagonal(normal, axis1=-2, axis2=-1))
            scaled = normal / (size[..., :, None] * size[..., None, :])
            return np.linalg.solve(scaled, right / size[..., None]) / size[..., None]

        def residues_of(shapes):
            """(each mode's residue at each reference, how much of the records they take up)"""
            maps = mixing(shapes)
            right = np.sum(maps.transpose(0, 2, 1) @ moment, axis=0)
            solved = solve(np.sum(maps.transpose(0, 2, 1) @ gram @ maps, axis=0), right)
            return values(solved), float(np.sum(right * solved))

        def shapes_of(residues):
            maps = mixing(residues)
            normal = np.sum(maps.transpose(0, 2, 1)[:, None] @ gram[None] @ maps[:, None], axis=0)
            right = np.einsum('kba,jbk->ja', maps, moment)
            shapes = values(solve(normal, right[:, :, None])[:, :, 0].T)
            return shapes / np.linalg.norm(shapes, axis=1)[:, None]

        total = float(np.sum(records ** 2))
        try:
            residues, before = residues_of(shapes)
            for _turn in range(300):
                shapes = shapes_of(residues)
                residues, fitted = residues_of(shapes)
                if not fitted - before > 1e-12 * total:
                    break
                before = fitted
        except np.linalg.LinAlgError:
            return None
        if not (np.all(np.isfinite(shapes)) and np.all(np.isfinite(residues))):
            return None
        return list(zip(shapes, residues))

    def _cluster_residues(self, lines, basis, target, prior, fraction):
        """One cluster's residues (modes, responses x references) fitted to
        `target` with its poles held: plain least squares when `fraction`
        is 0, otherwise regularized toward `prior` by that fraction of the
        mean diagonal."""
        # real residues: the real and imaginary parts are two statements
        # of the same unknowns, stacked into one real least squares.
        # With coherence weights the solve runs per response, each
        # channel's equations scaled by the root of its weight — the
        # measurement's own statement of which channel to believe where,
        # which is what keeps one bad channel from voting noise into
        # every mode's residues.
        n = basis.shape[1]
        responses, references = len(self.responses), len(self.references)

        def solve(stacked, rhs, toward):
            if fraction == 0.0:
                return np.linalg.lstsq(stacked, rhs, rcond=None)[0]
            g = stacked.T @ stacked
            u = float(np.trace(g)) / n
            return np.linalg.solve(g + fraction * u * np.eye(n),
                                   stacked.T @ rhs + fraction * u * toward)

        if self.weights is None:
            block = target.reshape(len(lines), -1)
            return solve(np.vstack([basis.real, basis.imag]),
                         np.vstack([block.real, block.imag]), prior)
        answer = np.empty_like(prior)
        for j in range(responses):
            root = np.sqrt(self.weights[lines, j])[:, None]
            block = target[:, j, :]
            cols = [j * references + k for k in range(references)]
            answer[:, cols] = solve(np.vstack([basis.real * root, basis.imag * root]),
                                    np.vstack([block.real * root, block.imag * root]),
                                    prior[:, cols])
        return answer

    def _joint_poles(self, lines, target, poles):
        """The poles of one cluster of overlapping modes searched together
        over its `lines`, as [(frequency, damping)], or None when the
        search gives nothing to trust.

        `target` is the measurement over the lines with the other modes
        taken out (lines, responses, references), and `poles` the current
        (frequency, damping) of each mode. Only the poles are nonlinear:
        for each trial set, the residues, one real value per mode and
        record (one complex value for complex modes, `_basis`), are a linear least squares, and so are a mass line and a
        stiffness line per record for what modes below and above the band
        leave in it. The poles are then the ones whose least squares
        leaves the least behind (variable projection). With coherence,
        each response counts by its weight's median over the band, as
        Find Mode counts it.

        Each frequency may move two of its current half-power half-widths,
        and no further than its neighbors' current poles (or the band's
        edges), and each damping a factor of four. A mode whose search
        stops on one of those limits or gives a damping outside
        `DAMPING_LIMITS` keeps its pole, and the others are searched again
        with it held. So does a mode whose pole ends within a line of
        another's: with free residues one pole can stand for two modes
        with different shapes, and two poles meeting is that, not two
        modes. The answer is None when the search fails or no mode is
        left to move.
        """
        # The residues here are one free value per record, not a shape
        # times a participation: the rank-one form would make the shapes
        # nonlinear too. `_ladder` then fits the rank-one shapes at these
        # poles, and keeps them only where the CMIF agrees.
        #
        # A mode that cannot move is held rather than the whole cluster
        # refused: a sequential loop on noisy data had put a 50 % mode
        # among three real ones, and refusing the cluster for it left the
        # real ones as biased as before.
        from scipy.optimize import least_squares

        omega = self.omega[lines]
        start = np.array(poles, dtype=np.float64)
        n = len(start)
        width = 2 if self.complex_modes else 1
        if (np.any(omega <= 0.0) or np.any(start[:, 0] <= 0.0)
                or 2 * len(lines) <= width * n + 2):
            return None
        width = start[:, 0] * start[:, 1]
        residual_terms = list(self._outside_terms(lines).T)

        block = target
        if self._trust is not None:
            block = target * self._trust[None, :, None]
        block = block.reshape(len(lines), -1)
        # the leftover has the norm it has on the measurement's left
        # singular vectors scaled, which are far fewer columns than the
        # records
        u, s, _vh = np.linalg.svd(np.vstack([block.real, block.imag]), full_matrices=False)
        values = u * s
        low, high = DAMPING_LIMITS
        # each pole stays between its neighbors' current poles, the band's
        # edges at the ends: a pole passing a neighbor is a mode trading
        # places, not one refined
        order = np.argsort(start[:, 0])
        fences = np.concatenate([[self.frequencies[lines[0]]], start[order, 0],
                                 [self.frequencies[lines[-1]]]])
        between = np.empty((n, 2))
        between[order, 0], between[order, 1] = fences[:-2], fences[2:]
        line = float(np.median(np.diff(self.frequencies[lines])))
        free = list(range(n))
        while free:
            def found(x, free=free):
                out = [tuple(pole) for pole in start]
                for k, i in enumerate(free):
                    out[i] = (start[i, 0] + width[i] * x[k],
                              start[i, 1] * np.exp(x[len(free) + k]))
                return out

            def leftover(x, found=found):
                columns = [column for f, z in found(x)
                           for column in self._basis({'frequency': f, 'damping': z}, omega).T]
                stacked = np.stack(columns + residual_terms, axis=1)
                q, _r = np.linalg.qr(np.vstack([stacked.real, stacked.imag]))
                return (values - q @ (q.T @ values)).ravel()

            limit = np.concatenate([np.full(len(free), 2.0), np.full(len(free), np.log(4.0))])
            try:
                result = least_squares(leftover, np.zeros(2 * len(free)), bounds=(-limit, limit))
            except (ValueError, np.linalg.LinAlgError):
                return None
            if not result.success:
                return None
            answer = found(result.x)
            # on a limit, or within rounding of one: least squares reports
            # a bound it stops a hair short of as inactive
            held = np.abs(result.x) >= limit - 1e-6
            stuck = [i for k, i in enumerate(free)
                     if held[k] or held[len(free) + k]
                     or not between[i, 0] < answer[i][0] < between[i, 1]
                     or not low <= answer[i][1] <= high
                     or any(abs(answer[i][0] - answer[j][0]) < line
                            for j in range(n) if j != i)]
            if not stuck:
                break
            free = [i for i in free if i not in stuck]
        if not free:
            return None
        return [(float(f), float(z)) for f, z in answer]

    def _spacing(self, index: int) -> float:
        """The line spacing at a line, in Hz, from its two neighbors: a log
        grid's spacing at one end says nothing of its spacing at the other."""
        f = self.frequencies
        if len(f) < 2:
            return 1.0
        low, high = max(index - 1, 0), min(index + 1, len(f) - 1)
        return float(f[high] - f[low]) / (high - low)

    def _search_band(self, index, widest):
        """Lines to search over: three half-power widths of the widest
        damping considered, at least five lines, clipped to the data.

        Wider than the band a fit uses, because the search has to be
        able to move the damping out to `widest` and still be looking
        at the shoulders that would tell it to.
        """
        half_width = 3.0 * widest * self.frequencies[index]
        lines = max(round(half_width / self._spacing(index)), 2)
        return slice(max(index - lines, 0),
                     min(index + lines + 1, len(self.frequencies)))

    def _residual_cost(self, index, widest):
        """A function of (frequency, damping) saying what a mode there
        would leave behind, and the cheapest possible one.

        Everything that does not depend on the two parameters is worked
        out once: the shape direction from the residual's first left
        singular vector at the peak, and the residual projected onto it
        over the band. What is left per candidate is one SDOF term over
        a couple of dozen lines, a dot product for the residues, and a
        norm — microseconds, where a full `_fit_mode` is six
        milliseconds on the airplane's FRFs.

        That is the whole reason a grid search is affordable here: only
        the frequency and the damping are nonlinear. Given them, the
        residues are a linear least squares, so the two-parameter
        surface can be walked directly rather than handed to an
        optimizer that would have to rediscover the same structure.
        Returns a cost normalized by the projected residual's own size,
        so 0 is a perfect mode and 1 is having explained nothing.
        """
        if self.complex_modes:
            return self._complex_residual_cost(index, widest)
        direction = self._line_direction(index)

        band = self._search_band(index, widest)
        omega = self.omega[band]
        projected, root = self._projected(direction, band)
        total = float(np.sum(np.abs(projected) ** 2)) or 1.0

        def cost(frequency: float, damping: float) -> float:
            omega_r = 2.0 * np.pi * frequency
            with np.errstate(divide='ignore', invalid='ignore'):
                q = root * ((1j * omega) ** self.power
                            / (omega_r ** 2 - omega ** 2
                               + 2j * damping * omega_r * omega))
            if not np.all(np.isfinite(q)):
                return 1.0
            weight = float(np.sum(np.abs(q) ** 2))
            if weight <= 0.0:
                return 1.0
            residues = np.real(np.conj(q) @ projected) / weight
            left = projected - q[:, None] * residues[None, :]
            return float(np.sum(np.abs(left) ** 2)) / total

        return cost

    def _complex_residual_cost(self, index, widest):
        """`_residual_cost` for complex modes: the residual over the band is
        projected on the complex shape at the line, and each trial pole's
        first-order term (`_basis`) is fitted with a complex participation.

        The projection of the conjugate pole's term on the direction is not
        the direction's own: with d the unit shape, d^H conj(d) = sum
        conj(d)^2, which is 1 for a real shape and falls toward 0 as its
        phases spread. Projected, the mode is root * L * g + beta * conj(L)
        * g' per line, root and beta carrying each channel's weight with
        coherence, linear in L's real and imaginary parts. A real-mode cost
        put a 45-degree mode 0.03 Hz off at 50 Hz and 1 %, leaving 5 % of the
        measurement in the residual.
        """
        vector = self._line_vector(index)
        norm = float(np.linalg.norm(vector))
        direction = vector / norm if norm else vector
        band = self._search_band(index, widest)
        omega = self.omega[band]
        residual = self.residual_matrix()[band]
        if self.weights is None:
            projected = np.einsum('j,ljk->lk', np.conj(direction), residual)
            root = np.ones(len(omega))
            beta = np.full(len(omega), np.sum(np.conj(direction) ** 2))
        else:
            lines = self.weights[band]
            root = np.sqrt(np.sum(lines * np.abs(direction) ** 2, axis=1))
            safe = np.where(root > 0.0, root, 1.0)
            projected = np.einsum('lj,ljk->lk', lines * np.conj(direction), residual) / safe[:, None]
            beta = np.sum(lines * np.conj(direction) ** 2, axis=1) / safe
        total = float(np.sum(np.abs(projected) ** 2)) or 1.0
        stacked_target = np.vstack([projected.real, projected.imag])

        def cost(frequency: float, damping: float) -> float:
            with np.errstate(divide='ignore', invalid='ignore', over='ignore'):
                first, second = self._pole_terms({'frequency': frequency, 'damping': damping},
                                                 omega)
            if not (np.all(np.isfinite(first)) and np.all(np.isfinite(second))):
                return 1.0
            columns = np.stack([root * first + beta * second,
                                1j * (root * first - beta * second)], axis=1)
            stacked = np.vstack([columns.real, columns.imag])
            solved, *_ = np.linalg.lstsq(stacked, stacked_target, rcond=None)
            left = stacked_target - stacked @ solved
            return float(np.sum(left ** 2)) / total

        return cost

    @staticmethod
    def _vertex(low, middle, high):
        """Where three costs put the minimum, as a fraction of a step.

        Zero when they do not bracket one — a flat or rising triple has
        no vertex to find, and pretending otherwise is how interpolation
        invents an answer.
        """
        curvature = low - 2.0 * middle + high
        if curvature <= 0.0:
            return 0.0
        return float(np.clip(0.5 * (low - high) / curvature, -0.5, 0.5))

    def search_damping(self, frequency: float, seed: float | None = None,
                       refine: int = 4, steps: int = 5) -> float:
        """The damping that leaves the least residual at `frequency`,
        with the frequency held.

        This is the one-dimensional form of `search`, for a cursor being
        dragged: the user sets the frequency by hand, so only the damping
        is searched. `seed` is where the search starts (the half-power
        estimate when None or zero). Each of the `refine` passes tries
        `steps` dampings across the current span, starting at the seed
        plus or minus the seed, and fits a parabola through the best
        and its neighbors; each pass then narrows the span to a fifth.
        The result is clipped to 1e-4 to 0.5.

        It is cheap enough to run on every mouse move: the residual is
        cached against the confirmed modes, so a call costs one small
        SVD at the cursor line and a few dozen SDOF evaluations.
        """
        index = int(np.argmin(np.abs(self.frequencies - frequency)))
        seed = float(seed) if seed else self._half_power(
            self._search_cmif(), index)
        seed = float(np.clip(seed, 1e-4, 0.5))
        cost = self._residual_cost(index, min(seed * 4.0, 0.5))
        best, span = seed, seed
        for _pass in range(max(int(refine), 1)):
            candidates = np.clip(best + np.linspace(-span, span, steps),
                                 1e-4, 0.5)
            costs = [cost(frequency, z) for z in candidates]
            j = int(np.argmin(costs))
            offset = (self._vertex(costs[j - 1], costs[j], costs[j + 1])
                      if 0 < j < steps - 1 else 0.0)
            step = candidates[1] - candidates[0]
            best = float(np.clip(candidates[j] + offset * step, 1e-4, 0.5))
            span /= 5.0
        return best

    def search(self, index: int, damping: float | None = None,
               refine: int = 4, steps: int = 5) -> tuple[float, float]:
        """The (frequency, damping) near line `index` that leave the least
        residual.

        The search runs coarse to fine. The first pass is a `steps` by
        `steps` grid over half a line either side in frequency and the
        seed plus or minus the seed in damping; each later pass repeats
        the grid around the best point at a fifth of the span, `refine`
        passes in all. Each pass ends with a parabola through the best
        point and its neighbors in each direction. A pass whose best
        frequency is on the edge of its grid moves the grid and looks
        again (up to eight times) instead of narrowing, as long as the
        best frequency stays within 1.5 lines of the starting line and
        short of every confirmed mode's half-power width. A start inside
        a confirmed mode's half-power width does not move the grid at
        all. The damping is clipped to 1e-4 to 0.5.

        This is used in place of reading the damping from two
        half-power crossings. Those are two points on a curve and assume
        the peak is one isolated mode; where two modes are close, the
        width they measure is the pair's, and the damping comes out too
        high with nothing to show it. A residual minimum does not assume
        either.

        `damping` seeds the span when the user has typed one; otherwise
        the half-power estimate seeds it, which is a good enough start
        even where it is a poor answer.
        """
        # Four passes (2026-10-11): the cost is not quite a parabola at a
        # pass's spacing, so the vertex lands a little off the minimum,
        # and two passes read the damping of exact data 0.46 % high in
        # every case tried. Each pass reduces that about twenty-five
        # times (three left 0.02 %, four 0.001 %) for under a millisecond
        # more per search, against a residual whose SVD costs far more.
        line = float(self.frequencies[index])
        df = self._spacing(index)
        seed = (float(damping) if damping
                else self._half_power(self._search_cmif(), index))
        seed = float(np.clip(seed, 1e-4, 0.5))
        widest = min(seed * 4.0, 0.5)
        cost = self._residual_cost(index, widest)

        best = (line, seed)
        span_f, span_z = 0.5 * df, seed
        # The frequency may walk; the damping may not, and the leash on
        # each is a measured decision (2026-08-28). The fixed schedule
        # used to stop *on* its frequency edge when the minimum lay
        # just outside and answer the edge as though converged — on the
        # plate's own recording the 823 Hz mode came back 0.29 Hz low
        # from an unpadded FRF and right from a padded one, which is a
        # grid artifact in an estimator that should not have one. So a
        # pass whose winner sits on the frequency edge re-centers and
        # looks again rather than shrinking around a point that only
        # won by being nearest the door. Bounded twice: never further
        # than `farthest` from the picked line (a search that can
        # wander past the next line can slide onto a neighboring
        # mode), and never into a confirmed mode's own half-power span
        # — the rule `suggest` already speaks about its motion, spoken
        # here about this one, because a cluster's imperfect
        # subtraction leaves ridge enough to walk home on and stack a
        # second pole over the first.
        #
        # The damping axis is different: in a cluster a fatter mode
        # always explains more of the band, so a walking damping
        # inflated fits into blends that swallowed their neighbors —
        # measured, not feared: the four-mode cluster in
        # test_a_confirmed_peak_is_not_offered_again came back as one
        # z=0.027 blend the moment damping could roam.
        farthest = 1.5 * df
        for mode in self.modes:
            width = self._claim(mode)
            edge_low = mode['frequency'] - width
            edge_high = mode['frequency'] + width
            if line < edge_low:
                farthest = min(farthest, edge_low - line)
            elif line > edge_high:
                farthest = min(farthest, line - edge_high)
            else:
                # starting inside a claim: a line `suggest` offers only
                # when the ridge's shape belongs to a mode not yet
                # confirmed. A delicate cluster case — no roaming.
                farthest = 0.0
        passes = max(int(refine), 1)
        completed = 0
        walked = 0
        while completed < passes:
            # a frequency cannot be negative, however near 0 Hz the peak
            frequencies = np.maximum(best[0] + np.linspace(-span_f, span_f, steps), 0.0)
            dampings = np.clip(best[1] + np.linspace(-span_z, span_z, steps),
                               1e-4, 0.5)
            grid = [[cost(f, z) for z in dampings] for f in frequencies]
            i, j = np.unravel_index(int(np.argmin(grid)), (steps, steps))
            # a parabola through the winner and its neighbors, in each
            # direction independently — the surface is separable enough
            # near its minimum for that, and it costs nothing
            step_f = frequencies[1] - frequencies[0]
            step_z = dampings[1] - dampings[0]
            offset_f = (self._vertex(grid[i - 1][j], grid[i][j],
                                     grid[i + 1][j])
                        if 0 < i < steps - 1 else 0.0)
            offset_z = (self._vertex(grid[i][j - 1], grid[i][j],
                                     grid[i][j + 1])
                        if 0 < j < steps - 1 else 0.0)
            best = (max(float(frequencies[i] + offset_f * step_f), 0.0),
                    float(np.clip(dampings[j] + offset_z * step_z,
                                  1e-4, 0.5)))
            if (i in (0, steps - 1) and walked < 8
                    and abs(best[0] - line) < farthest):
                walked += 1
                continue
            span_f, span_z = span_f / 5.0, span_z / 5.0
            completed += 1
        return best

    def _band(self, index):
        """Frequency lines around a peak worth fitting over: three
        half-power widths, at least five lines, clipped to the data."""
        s1 = self._search_cmif()
        zeta = self._half_power(s1, index)
        half_width = 3.0 * zeta * self.frequencies[index]
        lines = max(round(half_width / self._spacing(index)), 2)
        return slice(max(index - lines, 0),
                     min(index + lines + 1, len(self.frequencies)))

    # ---- what the fit is ----------------------------------------------------

    def pick(self, index: int) -> tuple[float, float]:
        """The (frequency, damping) mode `index` was confirmed at, as
        `confirmed` holds it: its pole until Refine moved it."""
        mode = self.modes[index]
        return mode.get('pick', (float(mode['frequency']), float(mode['damping'])))

    def replay(self) -> dict[str, Any] | None:
        """What `Project.fit_modes` takes to fit these modes again: `at`,
        `refine`, `records`, `complex_modes` and `scale_from`. None when no call can: an adopted set's other
        DOFs or modal mass are not in the FRF."""
        if self.kept or any(mode.get('modal_mass', 1.0) != 1.0 for mode in self.modes):
            return None
        described = {self.pick(k): mode['description'] for k, mode in enumerate(self.modes)}
        at = [(*pick, described[pick]) if described.get(pick) else pick
              for pick in self.confirmed]
        every = self.rows == list(range(self.frf.num_records))
        scale_from = [mode.get('scale_from', '') for mode in self.modes]
        return {'at': at, 'refine': self.refined, 'records': None if every else list(self.rows),
                'complex_modes': self.complex_modes,
                'scale_from': scale_from if any(scale_from) else None}

    def shape_set(self) -> ShapeSet:
        """The confirmed modes as a ShapeSet, ready for the project.

        The shapes are the reciprocal ones (`_reciprocal_shapes`): with the poles the
        fit found, the one value per DOF and mode whose residues phi_j phi_k best give
        back every FRF, since that product is all a shape set holds and all it is read
        as, here or wherever it is exported to. The fit itself keeps each reference's
        participation apart from the shape; that is what it draws while fitting, and it
        is not in the set. Where no reference is also a response, or the lines say too
        little, the shapes are the fit's own. A mode given a reference to take its scale
        from (`set_scale_from`) keeps that shape and takes its size from that reference
        alone (`_scaled_from`).

        The mass unit is kg when every fit record has a defined dimension
        of a motion per force, and None otherwise, since shapes fitted to
        raw values are raw and a residue per volt says nothing of mass. The
        set is marked unscaled when any mode had no drive point to set its
        scale, or a record says it is not a motion per force. Adopted modes
        keep what the session does not fit: the set's other DOFs, modal mass, complex damping and
        comment, and the set's mass unit stands. The references not also
        measured as responses are listed in `reference_only`: their values
        are the references' participation, on the shapes' scale only when a
        drive point set it.
        """
        # defined, not merely hinted: known_dim falls back to the file's
        # claim, and a hint scales nothing — shapes fitted to raw values
        # are raw, whatever the file said they measured
        known = all(self.frf.ordinate_dim[i] != UNKNOWN for i in self.rows)
        # the hint counts here: a file saying volts is a statement about
        # what the reference was, whether or not its numbers are in SI
        quantities = [channel_quantities(self.frf.known_dim(i)) for i in self.rows
                      if self.frf.known_dim(i) != UNKNOWN]
        per_force = {response in _MOTIONS and reference in ('force', 'moment')
                     for response, reference in quantities}
        unit = 'kg' if known and per_force == {True} else None
        if self._adopted is not None and unit is not None:
            unit = self._adopted.mass_unit
        carried = any(mode.get('modal_damping') is not None for mode in self.modes)
        kept = set(self.kept)
        adopted = [] if self._adopted is None else [
            dof for dof in self._adopted.reference_only if dof in kept]
        reciprocal = self._reciprocal_shapes()
        rows = self._scaled_from(np.array([mode['shape'] for mode in self.modes])
                                 if reciprocal is None else reciprocal)
        modes = [{**mode, 'shape': shape} for mode, shape in zip(self.modes, rows)]
        return ShapeSet(
            frequency=[mode['frequency'] for mode in self.modes],
            damping=[mode['damping'] for mode in self.modes],
            coordinate=self.coordinate + self.kept,
            shape_matrix=np.array([self._published_shape(mode) for mode in modes]),
            description=[mode['description'] for mode in self.modes],
            comment=[mode.get('comment', '') for mode in self.modes],
            # what was done: a mode its reference could not scale was scaled by every record
            scale_reference=['' if mode.get('scale_note') else mode.get('scale_from', '')
                             for mode in self.modes],
            # a complex mode's scale is its modal A (`_complex_shape_from`)
            modal_mass=[mode['modal_a'] if self.complex_modes else mode.get('modal_mass', 1.0)
                        for mode in self.modes],
            # a mode the source never saw has no estimate of it
            modal_damping=([mode.get('modal_damping', np.nan) for mode in self.modes]
                           if carried else None),
            mass_unit=unit,
            unscaled=(False in per_force
                      or any(not mode.get('scaled', True) for mode in self.modes)),
            reference_only=self.coordinate[len(self.responses):] + adopted)

    def _drive_point_table(self) -> tuple[list[str], list[list[bool | None]]]:
        """(the references with a drive point, whether each is negative at each confirmed mode,
        None where its sign is not read).

        A mode's residue at a drive point is the square of its shape there (over its modal A,
        for a complex mode), so it is never negative. A mode whose drive point is near its node,
        under a tenth of its largest response, is not read, nor one whose participation was not
        fitted. Empty when the records are not a motion per force, whose sign is not known."""
        if not all(_motion_per_force(self.frf, i) for i in self.rows):
            return [], []
        responses, dofs, table = len(self.responses), [], []
        for k, dof in enumerate(self.references):
            at = self.coordinate.index(dof)
            if at >= responses:
                continue
            row: list[bool | None] = []
            for mode in self.modes:
                shape = mode['shape'][:responses]
                if ('participation' not in mode
                        or abs(shape[at]) <= _OFF_NODE * np.abs(shape).max()):
                    row.append(None)
                    continue
                residue = mode['participation'][k] * shape[at]
                residue = residue * (mode['modal_a'] if self.complex_modes else 1.0)
                row.append(bool(np.real(residue) < 0.0))
            dofs.append(dof)
            table.append(row)
        return dofs, table

    def drive_point_signs(self) -> list[DrivePointSign]:
        """The sign of each drive point in the confirmed modes, one per reference also measured
        as a response (`DrivePointSign`, `_drive_point_table`).

        The fit's shape is right either way, since each reference keeps its own participation,
        but the set published from a reversed one is not: one reference of several bends the
        shapes, and all of them turn every FRF the set resynthesizes around.
        """
        assumed = any(self.frf.known_dim(i) == UNKNOWN for i in self.rows)
        dofs, table = self._drive_point_table()
        return [DrivePointSign(dof, sum(sign is True for sign in row),
                               sum(sign is not None for sign in row), 'modes', assumed)
                for dof, row in zip(dofs, table)]

    def negative_drive_points(self) -> list[list[str]]:
        """For each confirmed mode, the drive points its residue is negative at, which a mode
        cannot have: the drive point is near a node or in noise there, or, where it is negative
        at most modes, its sensor is reversed (`drive_point_signs`)."""
        dofs, table = self._drive_point_table()
        return [[dof for dof, row in zip(dofs, table) if row[m]]
                for m in range(len(self.modes))]

    def scale_references(self) -> list[str]:
        """The references a mode's scale can be taken from (`set_scale_from`): those also
        measured as responses, so each has a drive point. None when fewer than two are,
        since then every record already takes a mode's scale from the one drive point."""
        found = [dof for dof in self.references
                 if self.coordinate.index(dof) < len(self.responses)]
        return found if len(found) > 1 else []

    def set_scale_from(self, index: int, reference: str | None) -> None:
        """Take mode `index`'s published scale from one reference, or from every record
        again when `reference` is None or ''.

        Every record sets a mode's scale by default, which is the steadier answer when the
        FRFs are reciprocal. Where they are not (a force gauge out of calibration, a shaker
        loading the structure near some modes), least squares splits the difference, and
        every mode's size carries part of the error. Scaled from the reference trusted, the
        mode's shape is still the one every record gives, and only its size comes from that
        reference's drive point (`_source_scale`, `_scaled_from`); the modal mass stored with
        it does not move. The size then carries that reference's calibration, and modes scaled
        from different references differ by their gauges' errors.

        `reference` is a DOF of `scale_references`, either sign. ValueError names the cause
        for any other, and for a reference that gives this mode no scale: its drive point at
        the mode's node, or a real mode's drive-point residue of the wrong sign, which a
        reciprocal mode cannot have.
        """
        mode = self.modes[index]
        if not reference:
            mode.pop('scale_from', None)
            mode.pop('scale_note', None)
            return
        choices = self.scale_references()
        if not choices:
            raise ValueError('fewer than two references are also measured as responses, so '
                             'every record already takes the scale from the one drive point')
        found = [dof for dof in choices
                 if _split_sign(dof)[0] == _split_sign(str(reference))[0]]
        if not found:
            raise ValueError(f'{reference} is not a reference with a drive point in this fit; '
                             f'the scale can come from {", ".join(choices)}')
        _factor, why = self._source_scale(mode, found[0])
        if why:
            raise ValueError(f'the mode at {mode["frequency"]:.4g} Hz cannot take its scale '
                             f'from {found[0]}: {why}')
        mode['scale_from'] = found[0]
        mode.pop('scale_note', None)

    def _source_scale(self, mode: Mapping[str, Any], reference: str) -> tuple[Any, str]:
        """(c, '') that scales the fit's shape of `mode` to what `reference` says of its
        size, or (1, why) when it says nothing.

        The fit's residues with reference k are s_j P_k, its shape times the reference's
        participation. A reciprocal mode's are phi_j phi_k / A (A is one for a real mode),
        so with phi = c s the drive point, where j is k, gives c^2 = A P_k / s_k.
        """
        shape = mode['shape'][:len(self.responses)]
        size = float(np.sqrt(np.vdot(shape, shape).real))
        at = shape[self.coordinate.index(reference)]
        if size == 0.0 or abs(at) <= 1e-6 * size:
            return 1.0, 'its drive point is at a node of this mode'
        participation = self._participation(mode)[self.references.index(reference)]
        squared = (mode['modal_a'] if self.complex_modes else 1.0) * participation / at
        if self.complex_modes:
            if squared == 0:
                return 1.0, 'it carries none of this mode'
            return np.sqrt(complex(squared)), ''
        squared = float(np.real(squared))
        if not squared > 0.0:
            return 1.0, ('its drive-point residue has the wrong sign for this mode, which '
                         'a reciprocal mode cannot have: the drive point is near a node or '
                         'the residue there is noise')
        return float(np.sqrt(squared)), ''

    def _scaled_from(self, rows: np.ndarray) -> np.ndarray:
        """The published shapes, (modes, DOFs), each mode given a reference sized as that
        reference says.

        The size comes from the fit's own shape, scaled at the reference's drive point
        (`_source_scale`): the fit keeps each reference's participation apart, so a gauge
        error changes that reference's participation and not the shape, while the
        reciprocal shape takes part of the error into its values at the drive points. The
        published shape is then the reciprocal one at the size that matches the fit's so
        scaled, by least squares over the responses. A mode whose reference no longer gives
        a scale (after Refine) keeps the size every record gives, and says why in its
        `scale_note`."""
        rows = rows.copy()
        responses = len(self.responses)
        for r, mode in enumerate(self.modes):
            mode.pop('scale_note', None)
            reference = mode.get('scale_from')
            if not reference:
                continue
            factor, why = self._source_scale(mode, reference)
            if why:
                mode['scale_note'] = f'scaled by every record, since {reference}: {why}'
                continue
            target = factor * mode['shape'][:responses]
            published = rows[r, :responses]
            size = np.vdot(published, published)
            if size == 0:
                continue
            along = np.vdot(published, target) / size
            rows[r] = (along if self.complex_modes else float(np.real(along))) * rows[r]
        return rows

    def _reciprocal_shapes(self) -> np.ndarray | None:
        """Every mode's shape over the coordinate as the reciprocal model best fits the
        FRFs, the poles held, (modes, DOFs); None when there is nothing to solve.

        The fit's shapes take their direction from the residual one mode at a time and
        their scale from the drive points alone, and each reference's participation is
        fitted apart from them. A shape set keeps none of that: read anywhere, its
        residues are phi_j phi_k. So what is published is the least squares answer under
        that model (`reciprocal_shapes.reciprocal_fit`): all modes together, on every FRF,
        each response at its coherence weight, over the lines of the modes' own bands
        (`_bands`), with a lower and an upper residual term per FRF for the modes outside
        them. A reference near a mode's node then no longer sets that mode's scale alone;
        every reference's FRFs to that point do.

        A mode outside the measured band, or with no motion at the responses, keeps its
        shape and is taken from the measurement as the set gives it. So is a mode the solve
        would move by more than `RECIPROCAL_REACH` in size, and the rest are solved again
        without it. Nothing is solved when no reference is also a response, since then
        nothing ties a shape's scale to its participation; the fit's shapes stand.
        """
        responses = len(self.responses)
        reference_at = [self.coordinate.index(dof) for dof in self.references]
        drive = {j: k for k, j in enumerate(reference_at) if j < responses}
        if not self.modes or not drive:
            return None
        low, high = self.frequencies[0], self.frequencies[-1]
        solved = [r for r, mode in enumerate(self.modes)
                  if low <= mode['frequency'] <= high and np.any(mode['shape'][:responses])]
        bands = self._bands()
        shapes = np.array([mode['shape'] for mode in self.modes])

        def alone(mode: Mapping[str, Any]) -> np.ndarray:
            """What a mode's shape says its participation is: the set's own reading."""
            at = mode['shape'][reference_at]
            return at / mode['modal_a'] if self.complex_modes else at

        while solved:
            keep = np.zeros(len(self.frequencies), dtype=bool)
            for r in solved:
                keep[bands[r][0]:bands[r][1]] = True
            omega = self.omega[keep]
            target = self.matrix[keep].copy()
            for r, mode in enumerate(self.modes):
                if r not in solved:
                    residue = np.outer(mode['shape'][:responses], alone(mode))
                    flat = (np.stack([residue.real, residue.imag]) if self.complex_modes
                            else residue[None])
                    target -= np.einsum('fc,cjk->fjk', self._basis(mode, omega), flat)
            basis = np.stack([self._basis(self.modes[r], omega) for r in solved], axis=1)
            # the residual terms: a mass line below and a stiffness line above, each scaled
            # to one; the mass line is a rigid-body mode's own response, so it is left out
            # where one is solved, and where a line is at 0 Hz
            lift = (1j * omega) ** self.power
            terms = [lift]
            if omega.min() > 0.0 and all(self.modes[r]['frequency'] > 0.0 for r in solved):
                terms.append(lift / -(omega ** 2))
            terms = np.stack([term / np.abs(term).max() for term in terms], axis=1)
            fit = reciprocal_fit(
                basis, terms, target,
                None if self.weights is None else np.sqrt(self.weights[keep]), drive,
                np.array([alone(self.modes[r]) for r in solved]),
                (np.array([self.modes[r]['modal_a'] for r in solved])
                 if self.complex_modes else None))
            if fit is None or not fit[3] <= fit[2]:
                return None if len(solved) == len(self.modes) and fit is None else shapes
            participation, at_responses, _before, _after = fit
            trial = shapes.copy()
            for n, r in enumerate(solved):
                trial[r, :responses] = at_responses[n]
                for k, j in enumerate(reference_at):
                    if j >= responses:
                        trial[r, j] = (participation[n, k] * self.modes[r]['modal_a']
                                       if self.complex_modes else participation[n, k])
                # a mode's sign is free: its residues are the same either way
                if np.vdot(self.modes[r]['shape'], trial[r]).real < 0:
                    trial[r] = -trial[r]
            size = np.linalg.norm(trial[solved], axis=1) / np.linalg.norm(shapes[solved], axis=1)
            far = [r for r, ratio in zip(solved, size)
                   if not 1.0 / RECIPROCAL_REACH <= ratio <= RECIPROCAL_REACH]
            if not far:
                return trial
            solved = [r for r in solved if r not in far]
        return shapes

    def _published_shape(self, mode: Mapping[str, Any]) -> np.ndarray:
        """A mode's row in the published set: back at its own modal mass,
        with the DOFs the fit does not cover moved by what Refine did to the
        ones it does, so the mode stays one shape, whichever sign it took."""
        shape = mode['shape']
        if self.kept:
            before = mode['adopted']
            size = float(np.vdot(before, before).real)
            factor = np.vdot(before, shape) / size if size > 0.0 else 1.0
            if not self.complex_modes:
                factor = float(np.real(factor))
            shape = np.concatenate([shape, factor * mode['kept']])
        if self.complex_modes:
            return shape
        return shape * np.sqrt(mode.get('modal_mass', 1.0))
