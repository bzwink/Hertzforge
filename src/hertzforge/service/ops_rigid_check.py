"""Rigid Body Check: a time history against a geometry, each channel
scored by TRAC and sTRAC against the rigid motion the other channels
give it (`Project.rigid_body_check`, `core.rigid_check`).

The reading is the geometry with an arrow at each channel, colored by
the score Color by names; the singular values of the channels' spectra
with the band read marked on them, dragged to read another; the picked
channel's measured trace over what the others give it; the scores as a
table; and what was and was not judged. An arrow clicked, or a row picked
in the table, draws that channel. Nothing is added to the project.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from hertzforge.core.rigid_check import (
    GAIN_OFF,
    MEASURED,
    NOT_GIVEN,
    RIGID,
    TRAC_LOW,
    TURNS_LITTLE,
    lowest_edge,
)
from hertzforge.drawing.theme import VIRIDIS

from . import views as v
from .descriptors import Operation, Option, Param
from .ops_motion import singular_values
from .ops_project import RECORDS, _source, picked_records
from .ops_time_compare import STRAC_SPAN, UNSCORED, _hex, _viridis, comparison_views
from .protocol import core_refusals

OP = 'project.rigid_body_check'

GEOMETRY = Param('geometry', 'Geometry (blank: the one it is drawn on)', 'enum', default='',
                 options_from='objects:geometry')
LOW = Param('low', 'Band from (0: no lower edge)', 'number', default=0.0, unit='Hz', min=0.0)
HIGH = Param('high', 'Band to (0 with from 0: chosen)', 'number', default=0.0, unit='Hz',
             min=0.0)
#: Not given by default: it is the one score that a wrong gain, a wrong sign and content the
#: rigid motion does not give (a sensor turned or out of place, a rattle) all raise; sTRAC
#: stays near 1 for the last, and TRAC near 1 for the first two
COLOR = Param('color', 'Color by', 'enum', default='residual',
              options=(Option('residual', 'Not given'), Option('strac', 'sTRAC'),
                       Option('trac', 'TRAC')))
#: the channel drawn, from 1 among those scored: set by clicking its arrow in the 3-D view or
#: picking its row in the score table
STATION = Param('station', 'Channel', 'integer', default=1, min=1, step=1, in_view=True)

#: the channels said one by one in the reading, at most
SAID = 12
#: the picked channel's arrow is drawn this much longer than the others
PICKED_LONGER = 1.6
#: what each Color by is called on the legend
LABELS = {'strac': 'sTRAC away from 1', 'trac': 'TRAC', 'residual': 'Not given [%]'}


def _percent(value: float | None) -> str:
    return '' if value is None else f'{100.0 * value:.1f}'


def _scale(color: str, values: np.ndarray) -> tuple[float, float]:
    """The color scale of the judged channels' `values` (as `_colored`
    gives them), from the color of a channel that reads right to that of
    the worst. The worst end is viridis's bright one: its dark end hardly
    shows on a thin arrow against the dark stage, and the arrow that needs
    a look is the one that must show. TRAC runs from 1 down to 0. sTRAC is
    drawn as its distance from 1, out to the farthest channel less than 1
    away, never narrower than `STRAC_SPAN`: a reversed channel, 2 away,
    would otherwise stretch the scale until a channel reading a fifth high
    is the color of one that reads right, so it is drawn at the bright end
    instead, and its note says reversed. Not given, in percent, runs from
    0 to the largest under 100 %, never under twice the share that is said
    (`NOT_GIVEN`), by the same rule: what is not given of a reversed
    channel is twice the channel, and a scale to there leaves a channel
    reading a fifth high, a sixth of it not given, as dark as one that
    reads right."""
    if color == 'trac':
        return 1.0, 0.0
    if color == 'residual':
        return 0.0, max(float(values[values < 100.0].max(initial=0.0)), 200.0 * NOT_GIVEN)
    upright = values[values < 1.0]
    return 0.0, max(float(upright.max(initial=0.0)), STRAC_SPAN)


def _colored(color: str, one: Any) -> float:
    """A judged channel's score as Color by draws it (`_scale`)."""
    if color == 'strac':
        return abs(one.strac - 1.0)
    if color == 'trac':
        return one.trac
    return 100.0 * one.residual


def _stage(project: Any, check: Any, name: str, on: str, color: str, picked: int,
           held: dict[str, Any]) -> dict:
    """The geometry `on` with an arrow at each channel of the check along
    the DOF it reads, in the color of its score: gray for a channel that was
    not scored or is not judged by its scores. The picked channel's arrow
    (`picked`, a pair of the comparison) is drawn longer, and a click on an
    arrow runs the check again with `held` and that channel picked."""
    from hertzforge.core.geometry import point_extent
    from hertzforge.drawing.viz.geometry import (
        dof_arrow_length,
        dof_arrow_solids,
        dof_arrow_vectors,
    )

    from .ops_geometry import _drawn

    geometry = project[on]
    channels = check.channels
    hits = dof_arrow_vectors(geometry, [one.dof for one in channels])
    shown = [(one, hit) for one, hit in zip(channels, hits, strict=True) if hit is not None]
    judged = np.array([one.trac is not None and not one.reason for one, _hit in shown], bool)
    values = np.array([_colored(color, one) if ok else np.nan
                       for (one, _hit), ok in zip(shown, judged, strict=True)], float)
    low, high = _scale(color, values[judged])
    colors = np.tile(np.asarray(UNSCORED, np.uint8), (len(shown), 1))
    if judged.any():
        colors[judged] = _viridis(values[judged], low, high)
    label = LABELS[color]
    view = _drawn(f'{name} on {on}, colored by {label}', geometry)
    if shown:
        xyz = np.asarray(geometry.node_xyz, dtype=float).reshape(-1, 3)
        length = dof_arrow_length(xyz[[hit[0] for _one, hit in shown]], point_extent(xyz))
        lengths = [length * (PICKED_LONGER if one.station == picked else 1.0)
                   for one, _hit in shown]
        view['arrows'] = dof_arrow_solids(xyz, [(False, hit) for _one, hit in shown], lengths,
                                          [one.dof for one, _hit in shown])
        view['arrows']['colors'] = colors
        view['pick'] = v.picking(OP, held, 'arrows', 'Click an arrow to draw its channel',
                                 param='station',
                                 values=[0 if one.station is None else one.station + 1
                                         for one, _hit in shown])
    view['legend'] = {'title': label, 'low': float(low), 'high': float(high),
                      'colors': [_hex(rgb) for rgb in VIRIDIS]}
    count = int(judged.sum())
    said = (f'{count} of {len(shown)} channels judged, colored by {label}: {low:.3g} purple, '
            f'{high:.3g} yellow, the worst')
    if count < len(shown):
        said += ', the rest gray'
    if color == 'strac' and any(one.strac < 0 for (one, _hit), ok in zip(shown, judged, strict=True)
                                if ok):
        said += '; a reversed channel is drawn yellow'
    view['note'] = said + '. Click an arrow to draw its channel.'
    return view


def _band_plot(check: Any, name: str) -> dict | None:
    """The singular values of the channels' spectra band by band
    (`ops_motion.singular_values`), with the band read marked on them and
    dragged to read another. A band with no lower edge is drawn from the
    lowest band and only its upper edge is dragged; a lower edge is typed.
    An edge let go is held above the lowest the filter settles at in the
    record (`rigid_check.lowest_edge`), so a drag is not refused for it."""
    bands = check.bands
    if bands is None:
        return None
    low, high = check.band
    clock = check.comparison.abscissa
    regions = []
    if low is not None or high is not None:
        only = 'high' if low is None else 'low' if high is None else None
        drag = v.dragging(OP, {}, 'low', 'high', only=only)
        regions.append(v.region(float(bands.bands[0]) if low is None else low,
                                float(bands.bands[-1]) if high is None else high, 'span',
                                'Band, chosen' if check.chosen else 'Band', drag, figures=3,
                                between=(lowest_edge(float(clock[-1] - clock[0])),
                                         float(bands.bands[-1]))))
    return singular_values(f'Singular values of {name}', bands.bands, bands.values,
                           check.motions, regions)


def _band_words(check: Any) -> str:
    """The band read, and how it was chosen when it was."""
    low, high = check.band
    band = ('as it stands, not filtered' if low is None and high is None
            else f'above {low:g} Hz' if high is None else f'below {high:g} Hz' if low is None
            else f'{low:g} to {high:g} Hz')
    if not check.chosen or check.bands is None:
        return band
    clear = check.bands.clear
    why = ('six rigid motions stand clear' if clear == 6
           else 'three translations stand clear' if clear == 3
           else 'the data starts to move: no run of bands holds six motions or three clear')
    band += f', chosen: the lowest band {why}'
    if low is None and check.bands.band[0] > 0:
        band += (f'. Its lower edge, {check.bands.band[0]:.3g} Hz, would not settle in the '
                 'record, so it is read as a low-pass')
    return band


def rigid_body_check(project: Any, params: dict[str, Any]) -> list[dict]:
    """`project.rigid_body_check`: the history's channels filtered to the
    band, taken to the six rigid motions of the geometry and back, and
    each scored against what the others give it. The views are the
    geometry with each channel's arrow colored by its score, the singular
    values with the band, the picked channel's two traces with the part
    scored marked, the score table and the summary."""
    name = params['source']
    band = None if not params['low'] and not params['high'] else (params['low'], params['high'])
    with core_refusals():
        check = project.rigid_body_check(
            name, params['geometry'] or None, band=band,
            records=picked_records(project, name, params['records']))
    on = params['geometry'] or project.geometry_for(name)[0]
    scored = check.scored
    judged = [one for one in scored if not one.reason]
    wrong = [one for one in judged if one.off]
    data = check.comparison
    pairs = len(data.pairs)
    picked = params['station'] - 1 if 0 < params['station'] <= pairs else 0

    # the channel drawn rides along, so a form run again keeps it
    held = {**params, 'station': picked + 1}
    stage = _stage(project, check, name, on, params['color'], picked, held)
    overlay = comparison_views(name, data, [picked], (MEASURED, RIGID), scored_only=True)[0]
    cells = [[str(one.station + 1), one.dof, f'{one.trac:.4f}', f'{one.strac:.3f}',
              _percent(one.residual), _percent(one.level),
              '' if one.leverage is None else f'{one.leverage:.2f}',
              'yes' if one.fitted else 'no', one.off or one.reason]
             for one in scored]
    table = v.table(f'{name} on {on}: scores, {data.start:g} s to {data.stop:g} s',
                    ['Channel', 'DOF', 'TRAC', 'sTRAC', 'Not given [%]', 'Level [%]', 'Leverage',
                     'In the fit', 'Note'], cells)
    table['select'] = {'op': OP, 'params': held, 'param': 'station', 'column': 0,
                       'current': str(picked + 1)}

    rows = [v.row('Geometry', on, None, 'info'),
            v.row('Band', _band_words(check), None, 'info'),
            v.row('Scored', f'{data.start:g} s to {data.stop:g} s'
                  + ('' if check.band == (None, None)
                     else ': the ends, where the filter settles, are left out'), None, 'info'),
            v.row('Channels', f'{len(judged)} judged of {len(check.channels)} on {on}', None,
                  'info' if len(judged) == len(check.channels) else 'warn'),
            v.row('Rigid motions read', f'{check.motions} of 6', None,
                  'info' if check.motions == 6 else 'warn'),
            v.row('Rigid part', f'{100.0 * check.rigid:.2f} % of the channels\' mean square', None,
                  'info'),
            v.row('Rotation', f'{100.0 * check.rotation:.1f} % of the rigid motion at the '
                  'sensors: what a sensor\'s position is checked by', None,
                  'info' if check.rotation >= TURNS_LITTLE else 'warn')]
    if not judged:
        rows.append(v.row('Result', 'no channel could be judged', None, 'warn'))
    else:
        rows.append(v.row('Result', f'{len(judged) - len(wrong)} of {len(judged)} channels '
                          'judged move with the others and read what they give'
                          + ('' if wrong else f': TRAC at least {TRAC_LOW:g}, sTRAC within '
                             f'{GAIN_OFF:g} of 1'), None, 'warn' if wrong else 'pass'))
    rows += [v.row(one.dof, one.off, None, 'warn') for one in wrong[:SAID]]
    if len(wrong) > SAID:
        rows.append(v.row('And', f'{len(wrong) - SAID} more, in the table', None, 'warn'))
    apart = [one for one in check.channels if one.reason]
    rows += [v.row(one.dof, ('not scored: ' if one.trac is None else 'not judged: ') + one.reason,
                   None, 'info') for one in apart[:SAID]]
    if len(apart) > SAID:
        rows.append(v.row('And', f'{len(apart) - SAID} more not judged', None, 'info'))
    rows += v.notes(check.notes, 'warn')
    plot = _band_plot(check, name)
    return [stage, *([plot] if plot is not None else []), overlay, table,
            v.reading(f'Rigid body check of {name} on {on}', rows)]


OPERATIONS = (
    Operation(
        id=OP, title='Rigid Body Check', workspace='signals',
        summary='A geometry checked against the motion its sensors measured: each channel, in '
                'a band below the first elastic mode, against the rigid motion the others give '
                'it, an arrow colored by its score. Drag the band on the singular values; '
                'click an arrow to draw its channel. A low TRAC is a sensor placed or turned '
                'wrong. An sTRAC away from 1 is a channel that reads too much or too little, '
                'and near -1 a reversed polarity.',
        params=(_source('rigid_body_check', 'Time history'), GEOMETRY, LOW, HIGH, COLOR, RECORDS,
                STATION),
        outputs=('shape3d', 'spectrum', 'spectrum', 'table', 'reading'), run=rigid_body_check),
)
