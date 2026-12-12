"""Fitting modes by hand on the connection's project: the
fitting screen over the protocol (`fit.*`).

One mode at a time, on the residual. Find Mode moves the cursor to the
most prominent peak left in the residual mode indicator (CMIF or QMIF,
`fit.indicator`) inside the frequencies on screen, `fit.fit` fits wherever the cursor lands without adding the mode,
so its synthesis can be judged, and Confirm Mode adds it; Refine fits every confirmed mode's
residues again together, and Publish puts the fit in the project as a
shape set. The session is the core's `ModalFitSession`, so a fit made
here and one made in a script are the same fit. A session started from a
shape set adopts it (Edit Fit), and publishing replaces that set.

Every answer carries the session's state and one `spectrum` view: each
measured singular value of the indicator solid, the synthesis's following it dashed in
its color, and the pending mode's curve under the cursor. The residual's own curves and the
saved set's are drawn when asked for (`fit.residual`, `fit.saved_set`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import views as v
from .projects import kind_of
from .protocol import bad_request, core_refusals, not_found, refused
from .waterfalls import unit_text

FIT_METHODS = ('fit.start', 'fit.find', 'fit.move', 'fit.damping', 'fit.fit',
               'fit.confirm', 'fit.refine', 'fit.delete', 'fit.edit', 'fit.scale', 'fit.residual',
               'fit.saved_set', 'fit.indicator', 'fit.complex', 'fit.publish', 'fit.end')

#: the most measured singular values drawn: the rest are noise floor
CMIF_LINES = 4

#: the kinds a fit can be weighted by
COHERENCES = ('coherence', 'multiple_coherence')


@dataclass
class Fit:
    """A fitting session on one FRF of the project, and what it was
    started from."""

    session: Any
    frf: str
    shapes: str | None
    #: the measured singular values (k, lines) under each indicator drawn, computed once each
    measured: dict[str, np.ndarray] = field(repr=False)
    #: the coherence the least squares is weighted by, or None
    coherence: str | None = None
    #: whether the view draws the residual's own CMIF
    residual: bool = False
    #: the set the fit was started from or last published, or None
    saved: Any = field(default=None, repr=False)
    #: whether the view draws the resynthesis of `saved` alone
    saved_set: bool = False
    #: whether the fit added `shapes` to the project, rather than starting from it
    created: bool = False


def _number(params: Mapping[str, Any], key: str, method: str) -> float:
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not np.isfinite(value):
        raise bad_request(f'{method} needs "{key}", a number')
    return float(value)


def start(project: Any, params: Mapping[str, Any]) -> Fit:
    """`fit.start`: a session on the FRF `frf`, on the `records` picked when
    given, from the shape set `shapes` when given (Edit Fit), on the records
    that set holds. Its least squares is weighted by the coherence `coherence`
    names, or else by the one the project chooses (`Project.fit_coherence`),
    with nothing to choose, as the earlier toolset weighted a fit (Brandon,
    2026-11-14); none when no coherence covers the fit's responses, or when
    `coherence` is empty."""
    from hertzforge.core.data import Frf
    from hertzforge.core.modal_fit import ModalFitSession, adoptable_records, fit_refusal
    from hertzforge.core.shapes import ShapeSet

    name = params.get('frf')
    if not isinstance(name, str) or not name:
        raise bad_request('fit.start needs "frf", an FRF\'s name')
    if name not in project:
        raise not_found(f'the project has no object named {name!r}')
    if not isinstance(project[name], Frf):
        raise refused(f'{name} is not an FRF; modes are fitted to an FRF')
    shapes = params.get('shapes')
    if shapes is not None and (not isinstance(shapes, str) or shapes not in project
                               or not isinstance(project[shapes], ShapeSet)):
        raise refused(f'{shapes!r} is not a shape set in the project')
    records = params.get('records') or None
    if records is not None and (
            not isinstance(records, list)
            or not all(isinstance(r, int) and 0 <= r < project[name].num_records for r in records)):
        raise refused(f'{name} has records 0 to {project[name].num_records - 1}; '
                      f'not {records!r}')
    coherence = params.get('coherence')
    unweighted = coherence == ''
    if unweighted:
        coherence = None
    elif coherence is not None and (not isinstance(coherence, str) or coherence not in project
                                    or kind_of(project[coherence]) not in COHERENCES):
        raise refused(f'{coherence!r} is not a coherence in the project')
    with core_refusals():
        if shapes is not None:
            # a set is edited on the records it says something about: the
            # rest are not read as a mode shape of zero
            why = fit_refusal(project[name], records, project[shapes])
            if why:
                raise refused(why)
            records = adoptable_records(project[name], project[shapes], records)
        if coherence is None and not unweighted:
            coherence = project.fit_coherence(name, records)
        session = ModalFitSession(project[name], records=records, coherence=None if coherence is None
                                  else project[coherence])
        if session.weights is None:
            coherence = None
        if shapes is not None:
            session.adopt(project[shapes])
    measured = session.measured_singular_values()
    return Fit(session, name, shapes, {'cmif': measured[:CMIF_LINES]}, coherence,
               saved=None if shapes is None else project[shapes])


def act(fit: Fit, method: str, params: Mapping[str, Any]) -> None:
    """One step of the fit, in the core's words when it refuses."""
    session = fit.session
    with core_refusals():
        if method == 'fit.find':
            low, high = params.get('low'), params.get('high')
            within = None
            if low is not None or high is not None:
                within = (_number(params, 'low', method), _number(params, 'high', method))
            session.suggest(within)
        elif method == 'fit.move':
            session.move_to(_number(params, 'frequency', method))
        elif method == 'fit.damping':
            session.override_damping(_damping(params, method))
        elif method == 'fit.fit':
            session.fit_pending()
        elif method == 'fit.confirm':
            description = params.get('description')
            if description is not None and not isinstance(description, str):
                raise bad_request('fit.confirm "description" is text')
            session.confirm(description=description)
        elif method == 'fit.refine':
            if not session.modes:
                raise refused('there are no confirmed modes to refine')
            session.refine_residues()
        elif method == 'fit.delete':
            delete(session, _indices(params, method, len(session.modes)))
        elif method == 'fit.edit':
            edit(session, params)
        elif method == 'fit.scale':
            scale(session, params)
        elif method == 'fit.residual':
            show = params.get('show')
            if not isinstance(show, bool):
                raise bad_request('fit.residual needs "show", true or false')
            fit.residual = show
        elif method == 'fit.saved_set':
            show = params.get('show')
            if not isinstance(show, bool):
                raise bad_request('fit.saved_set needs "show", true or false')
            fit.saved_set = show
        elif method == 'fit.indicator':
            indicator = params.get('indicator')
            if not isinstance(indicator, str):
                raise bad_request('fit.indicator needs "indicator", "cmif" or "qmif"')
            session.set_indicator(indicator)
            if indicator not in fit.measured:
                fit.measured[indicator] = session.measured_singular_values()[:CMIF_LINES]
        elif method == 'fit.complex':
            complex_modes = params.get('complex')
            if not isinstance(complex_modes, bool):
                raise bad_request('fit.complex needs "complex", true or false')
            session.set_complex(complex_modes)


def _indices(params: Mapping[str, Any], method: str, count: int) -> list[int]:
    modes = params.get('modes')
    if (not isinstance(modes, list) or not modes
            or not all(isinstance(k, int) and not isinstance(k, bool) for k in modes)):
        raise bad_request(f'{method} needs "modes", a list of mode indices from 0')
    outside = [k for k in modes if not 0 <= k < count]
    if outside:
        raise refused(f'the fit has {count} confirmed mode{"s" * (count != 1)}; '
                      f'there is no mode {outside[0] + 1}')
    return modes


def delete(session: Any, indices: list[int]) -> None:
    """`fit.delete`: confirmed modes taken back: each leaves the modes and the replay list, and the
    preview, fitted against a residual that is gone, is dropped."""
    for k in sorted(set(indices), reverse=True):
        pick = session.pick(k)
        if pick in session.confirmed:
            session.confirmed.remove(pick)
        del session.modes[k]
    session.preview = None


def _damping(params: Mapping[str, Any], method: str) -> float:
    """The fraction of critical `params` gives, within what a fit's modes can
    have (`modal_fit.DAMPING_LIMITS`), or refused in those words."""
    from hertzforge.core.modal_fit import DAMPING_LIMITS

    value = _number(params, 'damping', method)
    low, high = DAMPING_LIMITS
    if not low <= value <= high:
        raise refused(f'damping is a fraction of critical, from {low:g} ({low * 100:g} %) '
                      f'to {high:g} ({high * 100:g} %); not {value:g}')
    return value


def edit(session: Any, params: Mapping[str, Any]) -> None:
    """`fit.edit`: a confirmed mode's damping or description typed into its
    row. The replay list follows the
    damping, so taking the mode back or replaying the fit finds it."""
    k = params.get('mode')
    if isinstance(k, bool) or not isinstance(k, int):
        raise bad_request('fit.edit needs "mode", a mode index from 0')
    _indices({'modes': [k]}, 'fit.edit', len(session.modes))
    damping, description = params.get('damping'), params.get('description')
    if damping is None and description is None:
        raise bad_request('fit.edit needs "damping" or "description"')
    if damping is not None:
        value = _damping(params, 'fit.edit')
        pick = session.pick(k)
        if pick in session.confirmed:
            session.confirmed[session.confirmed.index(pick)] = (pick[0], value)
        session.modes[k]['pick'] = (pick[0], value)
        session.modes[k]['damping'] = value
    if description is not None:
        if not isinstance(description, str):
            raise bad_request('fit.edit "description" is text')
        session.modes[k]['description'] = description.strip()


def scale(session: Any, params: Mapping[str, Any]) -> None:
    """`fit.scale`: the reference the `modes` take their published scale from, or every
    record with `reference` empty (`ModalFitSession.set_scale_from`). Every mode is checked
    before any changes, so a refusal leaves them all as they were."""
    indices = _indices(params, 'fit.scale', len(session.modes))
    reference = params.get('reference')
    if not isinstance(reference, str):
        raise bad_request('fit.scale needs "reference", a reference DOF or "" for every record')
    before = [session.modes[k].get('scale_from') for k in indices]
    try:
        for k in indices:
            session.set_scale_from(k, reference)
    except ValueError:
        for k, was in zip(indices, before):
            session.modes[k].pop('scale_from', None)
            if was:
                session.modes[k]['scale_from'] = was
        raise


def publish(project: Any, fit: Fit, params: Mapping[str, Any]) -> str:
    """`fit.publish`: the confirmed modes added to the project as a shape
    set, or put in place of the set the fit was started from; its name."""
    from hertzforge.core.modal_test import note_window_damping

    if not fit.session.modes:
        raise refused('confirm a mode before publishing the fit')
    shapes = fit.session.shape_set()
    # an FRF estimated with an exponential window: each mode notes the damping it added
    note_window_damping(shapes, project[fit.frf])
    # what a simulated run gives is simulated, however far it is carried
    if getattr(project[fit.frf], 'source', None) is not None:
        shapes.source = project[fit.frf].source
    if fit.shapes is not None and fit.shapes in project:
        project[fit.shapes] = fit.saved = shapes
        _journal(project, fit)
        return fit.shapes
    name = params.get('name') or f'{fit.frf} Modes'
    if not isinstance(name, str) or not name.strip():
        raise bad_request('fit.publish "name" is a name')
    # the fit is the record of this stretch, as `_journal` writes it
    with project.journal_as(None):
        added = project.add(name.strip(), shapes)
        # in the FRF's group, as the core's own fit is (`Project.fit_modes`), so
        # it animates on that group's geometry
        try:
            project.link(fit.frf, added)
        except ValueError:
            pass
    fit.shapes = added
    fit.saved = shapes
    fit.created = True
    _journal(project, fit)
    return added


#: the steps that change the confirmed modes, after each of which the fit is saved
SAVES = ('fit.confirm', 'fit.refine', 'fit.delete', 'fit.edit', 'fit.scale')


def save(project: Any, fit: Fit) -> bool:
    """The fit kept in the project as it goes, as the earlier toolset kept it: the confirmed
    modes published after each change (`publish`), so nothing waits on a Publish and leaving
    the fit loses nothing (Brandon, 2026-11-14). A set the fit added goes again when its last
    mode is taken back; a set it was started from keeps what it had. Whether the project
    changed."""
    if fit.session.modes:
        publish(project, fit, {})
        return True
    if fit.created and fit.shapes is not None and fit.shapes in project:
        with project.journal_as(None):
            project.remove(fit.shapes)
        fit.shapes = fit.saved = None
        fit.created = False
        return True
    return False


def _journal(project: Any, fit: Fit) -> None:
    """The published fit as the line that replays it, settling in place as the
    fit grows."""
    line = project.fit_replay_line(fit.frf, fit.shapes, fit.session, fit.coherence)
    prefix = f'project.fit_modes({fit.frf!r}, at='
    journal = project.journal
    if journal and journal[-1].startswith(prefix) and journal[-1].endswith(f'name={fit.shapes!r})'):
        journal[-1] = line
    else:
        journal.append(line)


def state(fit: Fit) -> dict[str, Any]:
    """What the shell shows: the pending mode, the preview, the confirmed
    modes and the indicator's view."""
    from hertzforge.core.modal_fit import drive_point_warnings

    session = fit.session
    preview = session.preview
    pending = session.pending
    negative = session.negative_drive_points()
    out: dict[str, Any] = {
        'frf': fit.frf, 'shapes': fit.shapes,
        'pending': {'frequency': float(pending['frequency']),
                    'damping': float(pending['damping']),
                    'held': bool(pending['overridden'])},
        'preview': None if not preview else {
            'frequency': float(preview['frequency']),
            'damping': float(preview['damping']),
            'mpc': _mpc(preview)},
        'modes': [{'frequency': float(mode['frequency']),
                   'damping': float(mode['damping']),
                   'description': str(mode.get('description') or ''),
                   'mpc': _mpc(mode),
                   'scale': mode.get('scale_from', ''),
                   'scale_note': mode.get('scale_note', ''),
                   'negative_drive': negative[m]}
                  for m, mode in enumerate(session.modes)],
        'scale_references': session.scale_references(),
        # a few negative modes are marked on their rows; a drive point negative at most of
        # them is its sensor, which no one row says
        'drive_points': drive_point_warnings(
            [sign for sign in session.drive_point_signs() if sign.reversed]),
        'view': _view(fit),
        'mac': _mac(fit),
        'coherence': fit.coherence,
        'residual': fit.residual,
        'saved_set': fit.saved_set,
        'indicator': session.indicator,
        'complex': session.complex_modes,
        'half_power': _half_power(fit)}
    return out


def _mpc(mode: Mapping[str, Any]) -> float | None:
    """A mode's phase collinearity as the fit measured it, or None for a mode the fit did not
    measure (adopted from a set) or one whose shape was all zero."""
    value = mode.get('mpc')
    return None if value is None or not np.isfinite(value) else float(value)


def _half_power(fit: Fit) -> dict[str, Any]:
    """The half-power reading of the residual CMIF or QMIF peak under the cursor
    (`ModalFitSession.half_power`): the peak's frequency, the two crossings, Q and the damping they
    give, or why it could not be read. On the QMIF the crossings are read at half the peak, where
    the quadrature part falls at the half-power frequencies."""
    try:
        reading = fit.session.half_power(warn=False)
    except ValueError as error:
        # too few lines to hold a peak is a reading of nothing, not a failure
        return {'frequency': float(fit.session.pending['frequency']), 'low': None, 'high': None,
                'q': None, 'damping': None, 'notes': [str(error)]}

    def number(value: Any) -> float | None:
        return None if value is None or not np.isfinite(value) else float(value)

    return {'frequency': float(reading.frequency), 'low': number(reading.low),
            'high': number(reading.high), 'q': number(reading.q),
            'damping': number(reading.damping), 'notes': list(reading.notes)}


def _mac(fit: Fit) -> dict[str, Any] | None:
    """The auto-MAC of the confirmed modes, with the preview's row and
    column last: how alike the modes'
    shapes are, which a close pair or a mode split in two shows off the
    diagonal. None for fewer than two."""
    from hertzforge.core.shapes import mac_matrix

    session = fit.session
    modes = list(session.modes)
    ticks = [f'{k + 1}: {mode["frequency"]:.1f} Hz' for k, mode in enumerate(modes)]
    if session.preview is not None:
        modes.append(session.preview)
        ticks.append(f'New: {session.preview["frequency"]:.1f} Hz')
    if len(modes) < 2:
        return None
    values = mac_matrix(np.array([mode['shape'] for mode in modes]))
    axis = {'label': 'Mode', 'ticks': ticks}
    return v.matrix(f'{fit.frf}: MAC of the fit', axis, axis, values, 'MAC', (0.0, 1.0))


def _view(fit: Fit) -> dict[str, Any]:
    session = fit.session
    frf = session.frf
    f = session.frequencies
    unit = unit_text(frf.known_dim(session.rows[0])) if frf.num_records else None
    label = session.indicator.upper()
    lines = _indicator_lines(label, f, fit.measured[session.indicator],
                             session.synthesis_singular_values())
    if fit.residual and session.modes:
        residual = session.residual_singular_values()
        floor = residual.max() * 1e-10
        for k in range(min(len(residual), CMIF_LINES)):
            if residual[k].max() > floor:
                lines.append(v.series(f'{label} {k + 1}, residual', 'drive',
                                      *_finite(f, residual[k]), autoscale=False))
    if fit.saved_set and fit.saved is not None and session.modes:
        # the dash of a tolerance and not a follower's: a second dashed curve in the measured
        # color could not be told from the fit's, and a follower is not in the legend
        alone = session.shape_set_singular_values(fit.saved)
        for k in range(min(len(alone), CMIF_LINES)):
            lines.append(v.series(f'{label} {k + 1}, saved set', 'tolerance',
                                  *_finite(f, alone[k]), autoscale=False))
    curve = session.pending_curve()
    if curve is not None and len(curve[0]):
        lines.append(v.series('Pending mode', 'reference', *_finite(*curve), autoscale=False))
    return v.spectrum(f'{fit.frf}: {label}', v.axis('Frequency', 'Hz', 'linear'),
                      v.axis(label, unit, 'log'), lines, link='frequency')


def _indicator_lines(label: str, f: np.ndarray, measured: np.ndarray,
                     synthesized: np.ndarray | None) -> list[dict]:
    """Each measured singular value of the indicator solid, and the synthesis's following
    it dashed in its color: the fit's view and Mode Indicators on an FRF and a shape set
    draw the comparison alike. The measurement sets the plot's range: a synthesis with no
    rigid-body modes or residuals falls toward zero at low frequency, and is clipped there."""
    lines = [v.series(f'{label} {k + 1}', 'measured', *_finite(f, measured[k]))
             for k in range(len(measured))]
    if synthesized is not None:
        for k in range(min(len(synthesized), len(measured))):
            lines.append(v.series(f'{label} {k + 1}, synthesized', 'measured',
                                  *_finite(f, synthesized[k]), follows=k, autoscale=False))
    return lines


def resynthesized_indicators(project: Any, frf_name: str, records: list[int] | None,
                             shapes_name: str, modes: list[int] | None,
                             indicator: str, resynthesis: str = 'set') -> dict[str, Any]:
    """Mode Indicators on an FRF with a shape set: the FRF's CMIF or QMIF and the set's
    resynthesis of it, with no fit open.

    The set is read on the records it says something about (`adoptable_records`). With
    `resynthesis` "set" each mode participates as its shape says, residues phi phi^T / m:
    the set alone, as it resynthesizes wherever it is exported to, and the check of what
    was published. With "fitted" the set is read as Edit Fit opens it
    (`ModalFitSession.adopt`): each mode's shape and participation fitted to the FRFs with
    its pole held, weighted by the coherence the project would weight a fit by
    (`Project.fit_coherence`), so the curves are the ones Edit Fit opens on, for a set
    fitted here or imported. The two differ by however far the FRFs are from reciprocal (a
    force gauge's calibration, a shaker's interaction with the structure). `modes` (picked
    under the set) limit the synthesis to them; `records` (picked under the FRF) limit the
    matrix."""
    from hertzforge.core.modal_fit import ModalFitSession, adoptable_records, fit_refusal

    frf = project[frf_name]
    with core_refusals():
        shapes = project[shapes_name].kept(modes)
        why = fit_refusal(frf, records, shapes)
    if why:
        raise refused(why)
    with core_refusals():
        records = adoptable_records(frf, shapes, records)
        coherence = project.fit_coherence(frf_name, records)
        session = ModalFitSession(frf, records=records, coherence=(
            None if coherence is None else project[coherence]))
        session.set_indicator(indicator)
        session.adopt(shapes, fit_participation=resynthesis == 'fitted')
    label = indicator.upper()
    lines = _indicator_lines(label, session.frequencies,
                             session.measured_singular_values()[:CMIF_LINES],
                             session.synthesis_singular_values(include_preview=False))
    count = shapes.num_shapes
    unit = unit_text(frf.known_dim(session.rows[0]))
    reading = 'fitted to the FRFs' if resynthesis == 'fitted' else 'from the set alone'
    return v.spectrum(f'{label} of {frf_name} with {shapes_name} resynthesized from {count} '
                      f'mode{"s" * (count != 1)}, {reading}', v.axis('Frequency', 'Hz', 'linear'),
                      v.axis(label, unit, 'log'), lines, link='frequency')


def _finite(x: Any, y: Any) -> tuple[np.ndarray, np.ndarray]:
    """A curve on a log value axis over a linear frequency axis (`views.drawable_points`)."""
    return v.drawable_points(x, y, positive=True)
