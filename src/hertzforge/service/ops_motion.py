"""Infer Geometry: the sensors of time histories placed and turned
by the rigid motion they measured, or turned alone where the data holds
only the three translations, shown before the geometry is made. A
geometry that holds some of the nodes gives those their places and the
coordinate systems it measures them in, and the others are placed with
them held."""

from __future__ import annotations

from typing import Any

import numpy as np

from hertzforge.core.motion_geometry import AGREES, CLEAR, POOR_MISFIT, NotClear, nearest_slide
from hertzforge.drawing.viz.geometry import dof_arrow_solids

from . import views as v
from .descriptors import Operation, Param
from .mesh import SEE_THROUGH, drawn_mesh
from .ops_project import MORE, MORE_RECORDS, RECORDS, _more_picks, _source, more_histories
from .ops_scan import _colors
from .parsing import parse_picks
from .protocol import core_refusals, refused

LOW = Param('low', 'Band from', 'number', default=0.0, unit='Hz', min=0.0)
HIGH = Param('high', 'Band to (0 with from 0: chosen)', 'number', default=0.0, unit='Hz',
             min=0.0)
KNOWN = Param('known', 'Geometry holding some of the nodes', 'enum', default='',
              options_from='objects:geometry')
SPAN = Param('span', 'Span of the two farthest sensors [m] (0: not known)', 'number',
             default=0.0, unit='m', min=0.0, length=True)
MIRROR = Param('mirror', 'The other mirror image', 'boolean', default=False)
MODEL = Param('model', 'Model drawn behind the sensors', 'enum', default='',
              options_from='objects:geometry')
KEEP = Param('keep', 'Create the geometry', 'boolean', default=False)
#: how far each one-axis sensor is slid along its axis, in meters, as '90: 0.05, 100: -0.02':
#: set by clicking in the 3-D view where the sensor sits, and kept with the form
SLIDES = Param('slides', 'One-axis sensors slid along their axes', 'string', default='',
               in_view=True)
#: the place last clicked in the 3-D view, in meters, and the one already acted on: a click
#: is a place that is not the one seen, so the form run again does not act on it twice
X = Param('x', 'Clicked X', 'number', default=0.0, in_view=True)
Y = Param('y', 'Clicked Y', 'number', default=0.0, in_view=True)
Z = Param('z', 'Clicked Z', 'number', default=0.0, in_view=True)
SEEN = Param('seen', 'Place acted on', 'string', default='', in_view=True)
#: the one-axis sensor the arrow in the 3-D view is on (0: the first), and how far the arrow
#: was just dragged along its axis, in meters
HANDLE = Param('handle', 'One-axis sensor with the arrow', 'integer', default=0, in_view=True)
SLIDE_BY = Param('slide_by', 'Dragged along its axis', 'number', default=0.0, in_view=True)

#: a one-axis sensor's line, which it may sit anywhere along (sRGB)
SLIDE = (139, 148, 158)
#: the amplitudes drawn are cut off this far under the strongest, so a motion
#: that is exactly zero still has a place on a log axis
FLOOR = 1e-6


def _settings(params: dict[str, Any], project: Any) -> dict[str, Any]:
    """The keywords `Project.motion_sensors` takes, from the form's values."""
    name = params['source']
    more = more_histories(params)
    text = params['records'].strip()
    records = parse_picks(text, project[name].num_records, 'record') if text else None
    picks = _more_picks(project, name, records, more, params.get('more_records', ''))
    low, high = params['low'], params['high']
    return {'band': (low, high) if low or high else None, 'records': picks or None,
            'known': params['known'] or None, 'span': params['span'] or None,
            'mirror': params['mirror'], 'slides': _slides(params['slides']) or None}


def _slides(text: str) -> dict[int, float]:
    """{node: distance} from '90: 0.05, 100: -0.02', refused where a piece is not a node
    and a number."""
    out: dict[int, float] = {}
    for piece in filter(None, (part.strip() for part in text.split(','))):
        node, colon, distance = piece.partition(':')
        try:
            if not colon:
                raise ValueError(piece)
            out[int(node)] = float(distance)
        except ValueError:
            raise refused(f'{piece!r} is not a node and how far it is slid, as 90: 0.05') from None
    return out


def _handle(recovered: Any, node: int) -> int | None:
    """The one-axis sensor the arrow is on: `node` where it is one that has a position, or
    else the first that has; None where there is none."""
    sliding = [one.node for one in recovered.sensors if one.slides and one.placed]
    return node if node in sliding else sliding[0] if sliding else None


def _clicked(params: dict[str, Any]) -> str:
    """The place the params hold as clicked, as `seen` keeps it."""
    return f"{params['x']:.9g}, {params['y']:.9g}, {params['z']:.9g}"


def _behind(project: Any, name: str, recovered: Any, known: str | None) -> Any:
    """The geometry to draw behind the sensors, refused where the two are
    not in one frame at one size: the sensors are in a known geometry's
    frame only once it has set them there (`Recovered.framed`), and
    coordinates with a unit are not the numbers of ones without."""
    model = project[name]
    if not recovered.framed:
        how = ('holds the nodes' if recovered.turned_only
               else 'holds three of the nodes, not in a line,')
        raise refused(f'the sensors are in a frame of their own, so {name} cannot be drawn '
                      f'behind them: a geometry that {how} sets them in its frame'
                      + (f', and {known} does not' if known else ''))
    if model.units_defined != (recovered.length_unit is not None):
        without, other = (name, known) if not model.units_defined else (known, name)
        raise refused(f'{without} has no length unit, so its coordinates cannot be drawn with '
                      f'those of {other}: define its units')
    return model


def _scene(title: str, recovered: Any, model: Any = None) -> dict:
    """The sensors where they were placed: a point each, colored by how
    much of its motion the fit leaves unexplained, an arrow along each
    channel the way the data has it reading, and through a one-axis
    sensor the line it may sit anywhere along. A sensor a known geometry
    holds is drawn on the axes the geometry measures its node in, an
    arrow reversed where its channel reads against its axis there.

    Sensors that were turned and not placed are drawn at the positions a
    known geometry gave them, those it does not hold left out. With no
    such geometry they are set out on a grid, one apart, in the order of
    their channels, so each one's arrows can be read. A one-axis sensor
    kept at its node while the others were placed has no line through
    it: it is at the node.

    `model` is a geometry in the sensors' frame, drawn behind them: its
    nodes follow the sensors' in the scene, with its faces and lines, and
    the view opens see-through so a sensor inside it shows."""
    sensors = [one for one in recovered.sensors if one.placed]
    centers = np.array([one.position for one in sensors])
    length = None
    if not sensors:
        sensors = list(recovered.sensors)
        side = int(np.ceil(np.sqrt(len(sensors))))
        centers = np.array([[k % side, -(k // side), 0.0] for k in range(len(sensors))])
        length = 0.4
    reach = float(np.linalg.norm(np.ptp(centers, axis=0))) or 1.0
    nodes, ids, mesh = centers, np.array([one.node for one in sensors]), {}
    if model is not None:
        rows, triangles, lines = drawn_mesh(model)
        nodes = np.vstack([centers, np.asarray(model.node_xyz, dtype=float)[rows]])
        ids = np.concatenate([ids, np.asarray(model.node_id)[rows]])
        mesh = {'triangles': triangles + len(centers), 'lines': lines + len(centers),
                'opacity': SEE_THROUGH}
    view = v.shape3d(title, 'm' if recovered.length_unit else 'undefined', nodes, [],
                     node_ids=ids, **mesh)
    view['points'] = [{'xyz': np.ascontiguousarray(centers, np.float32),
                       'colors': _colors(np.array([one.misfit for one in sensors]),
                                         POOR_MISFIT / 2),
                       'size': 8.0}]
    rows = {one.node: row for row, one in enumerate(sensors)}
    drawn, labels = [], []
    for channel in recovered.motion.channels:
        # as the data has it: a sensor that is left-handed as labeled is drawn left-handed,
        # and a channel left out of its node's sensor has no arrow
        along = recovered.reads_along(channel)
        if along is not None and channel.node in rows:
            drawn.append((False, (rows[channel.node], along, channel.axis)))
            labels.append(channel.dof)
    view['arrows'] = dof_arrow_solids(centers, drawn, length or 0.08 * reach, labels)
    at_nodes = _at_nodes(recovered)
    # a one-axis sensor at its node in a known geometry is there, not anywhere on its line
    ends = [end for one in sensors
            if one.slides and not recovered.turned_only and one.node not in at_nodes
            for end in (one.position - 0.25 * reach * one.frame[one.axes[0]],
                        one.position + 0.25 * reach * one.frame[one.axes[0]])]
    if ends:
        view['segments'] = [{'xyz': np.ascontiguousarray(ends, np.float32), 'color': list(SLIDE)}]
    return view


def singular_values(title: str, bands: Any, values: Any, count: int,
                    regions: list[dict]) -> dict:
    """The eight largest singular values of the channels' spectra in each
    narrow band, as the response data's own mode indicator function,
    relative to the largest, each drawn flat across its band, with
    `regions` behind them. Six stand above the rest where the structure
    moves as a rigid body, three where it only translates, and a mode
    shows where the first one rises; the `count` read are drawn as
    measured."""
    edges = np.asarray(bands, dtype=float)
    density = np.asarray(values) / np.sqrt(np.diff(edges))[:, None]
    top = float(density.max()) or 1.0
    centers = (edges[:-1] + edges[1:]) / 2.0
    lines = [v.series(f'Singular value {k + 1}', 'measured' if k < count else 'other', centers,
                      np.maximum(density[:, k] / top, FLOOR), 'steps', edges)
             for k in range(density.shape[1])]
    return v.spectrum(title, v.axis('Frequency', 'Hz', 'log'),
                      v.axis('Singular value, of the largest', None, 'log'), lines,
                      regions=regions)


def _motions(title: str, bands: Any, values: Any, count: int,
             band: tuple[float, float] | None, label: str, spacing: float) -> dict:
    """The evidence the band rests on (`singular_values`), with `band`
    marked as `label`.

    The band is dragged on the plot, an edge or the whole of it: the
    form's Band from and Band to take the new edges and the preview is
    drawn again from them. An edge stops only midway between two lines
    `spacing` apart, where the band's edges are taken
    (`motion_geometry.line_edges`), so the band drawn is the lines read."""
    drag = v.dragging('project.geometry_from_motion', {}, 'low', 'high')
    grid = (spacing / 2, spacing) if spacing > 0 else None
    regions = [] if band is None else [v.region(band[0], band[1], 'span', label, drag, grid=grid)]
    return singular_values(title, bands, values, count, regions)


def _not_clear(title: str, error: NotClear) -> list[dict]:
    """A preview that cannot place the sensors: the motions in each band, so the band where
    a sixth one rises, if any, can be seen and typed, and why, with nothing made."""
    label = 'Band, three stood clear' if error.count else 'Band judged'
    said = str(error)
    return [_motions(f'Singular values of {title}', error.bands, error.values, error.count, error.band,
                     label, error.spacing),
            v.reading(f'Geometry from the motion of {title}', [
                v.row('Sensors', said[0].upper() + said[1:], None, 'fail'),
                v.row('Bands', 'the singular values of the channels\' spectra are drawn: six '
                      f'that stand {CLEAR:g} times above the rest place the sensors, and a band '
                      'dragged on the plot, or typed in Band from and Band to, is read there',
                      None, 'info'),
                v.row('Not created', 'nothing is made until the sensors can be placed', None,
                      'info')])]


def _turned_table(title: str, recovered: Any) -> dict:
    """Sensors that were turned and not placed: the direction each
    channel reads along, as the data has it, and, against a known
    geometry, the most any of the sensor's channels is off its direction
    there."""
    compared = recovered.agree is not None
    rows = []
    for one in recovered.sensors:
        # rounded before it is written, so a zero is not written as minus zero
        along = ['(' + ', '.join(f'{round(float(value), 3) + 0.0:.3f}'
                                 for value in one.reads_along(axis)) + ')'
                 if axis in one.axes else '' for axis in range(3)]
        off = [recovered.off[channel.dof] for channel in recovered.motion.channels
               if channel.node == one.node and channel.dof in recovered.off]
        rows.append([str(one.node), ' '.join('XYZ'[axis] for axis in one.axes), *along,
                     f'{100 * one.misfit:.2f}',
                     *([f'{max(off):.1f}' if off else ''] if compared else []), one.note])
    return v.table(title, ['Node', 'Axes', 'X reads along', 'Y reads along', 'Z reads along',
                           'Misfit [%]', *(['Off [deg]'] if compared else []), 'Note'], rows)


def _turned_readings(recovered: Any, names: list[str], settings: dict[str, Any]) -> list[dict]:
    """What was and was not settled of sensors that were turned and not
    placed."""
    motion = recovered.motion
    counts = [sum(len(one.axes) == axes for one in recovered.sensors) for axes in (3, 2, 1)]
    kinds = ', '.join(f'{count} of {word}' for count, word in
                      zip(counts, ('three axes', 'two axes', 'one axis'), strict=True) if count)
    low, high = motion.band
    labeled = not any(one.note for one in recovered.sensors)
    placed = sum(one.placed for one in recovered.sensors)
    known = settings['known']
    rows = [v.row('Sensors', f'{len(recovered.sensors)} turned, not placed: {kinds}', None,
                  'pass' if labeled else 'warn'),
            v.row('Histories', ', '.join(names), None, 'info'),
            v.row('Band', f'{low:.4g} to {high:.4g} Hz'
                  + (_between_lines(motion.spacing) if settings['band'] else
                     ', the lowest in which three motions stand '
                     f'{CLEAR:g} times above the fourth and stay the same three'), None, 'info'),
            v.row('Lines in the band', str(motion.lines), None, 'info'),
            # what is left is the shear a rotation in step with the table gives a sensor's
            # axes, and it turns them by about as much
            v.row('Motion not explained', f'{100 * recovered.misfit:.2f} %: most directions '
                  f'are within about {np.degrees(recovered.misfit):.1f} degrees, and the worst '
                  'about twice that', None,
                  'pass' if recovered.misfit <= POOR_MISFIT else 'warn'),
            v.row('Positions', 'not in the data, which holds three translations and no rotation: '
                  + (f'{placed} of {len(recovered.sensors)} sensors are at their nodes in {known}'
                     if known else 'a geometry that holds the nodes gives them'), None,
                  'info' if known else 'warn')]
    if recovered.agree is not None:
        agreeing, compared = recovered.agree
        rows.append(v.row('Frame', f'fitted to {known}: {agreeing} of {compared} channels read '
                          f'within {AGREES:g} degrees of their directions there', None,
                          'pass' if agreeing == compared else 'warn'))
    else:
        first = max(recovered.sensors, key=lambda one: len(one.axes))
        rows.append(v.row('Frame', f'not known: the axes of sensor {first.node} are taken as the '
                          'global ones. A geometry that holds the nodes gives it', None, 'warn'))
    rows.append(v.row('Mirror image',
                      'open: with no sensor of three axes, the directions and their mirror '
                      'image fit the data alike' if recovered.image_open
                      else 'settled', None, 'warn' if recovered.image_open else 'pass'))
    return rows + v.notes(recovered.notes, 'warn')


def _at_nodes(recovered: Any) -> set[int]:
    """The sensors a known geometry holds, kept at their nodes while the
    others were placed (`hold`); none where no geometry held any."""
    return set(recovered.held)


def _table(title: str, recovered: Any, known: str | None = None) -> dict:
    """The sensors as placed. Where some were kept at their nodes in
    `known` and the others placed, each says which it is, and a sensor
    whose channels were compared with `known` has the most any of them
    is off its direction there."""
    unit = ' [m]' if recovered.length_unit else ''
    at_nodes = _at_nodes(recovered)
    compared = bool(at_nodes) and recovered.agree is not None
    guess = 'a guess' if not recovered.relied else 'placed from the data'
    rows = []
    for one in recovered.sensors:
        axes = ' '.join('XYZ'[axis] for axis in one.axes)
        # a one-axis sensor at its node is where the geometry has it, not anywhere on its line
        where = (f'at its node in {known}' if one.node in at_nodes
                 else guess if at_nodes else '')
        note = '; '.join(filter(None, [where, '' if not one.slides or one.node in at_nodes
                                       else f'slid along its {axes} to where it was put'
                                       if one.node in recovered.slid
                                       else f'anywhere along its {axes}', one.note]))
        off = [recovered.off[channel.dof] for channel in recovered.motion.channels
               if channel.node == one.node and channel.dof in recovered.off]
        rows.append([str(one.node), axes, *(f'{value:.6g}' for value in one.position),
                     f'{100 * one.misfit:.2f}',
                     *([f'{max(off):.1f}' if off else ''] if compared else []), note])
    return v.table(title, ['Node', 'Axes', f'X{unit}', f'Y{unit}', f'Z{unit}', 'Misfit [%]',
                           *(['Off [deg]'] if compared else []), 'Note'], rows)


def _between_lines(spacing: float) -> str:
    """Where a band given is read: its edges are taken midway between lines."""
    return f', each edge midway between two lines {spacing:.4g} Hz apart'


def _readings(recovered: Any, names: list[str], settings: dict[str, Any]) -> list[dict]:
    motion = recovered.motion
    counts = [sum(len(one.axes) == axes for one in recovered.sensors) for axes in (3, 2, 1)]
    kinds = ', '.join(f'{count} of {word}' for count, word in
                      zip(counts, ('three axes', 'two axes', 'one axis'), strict=True) if count)
    low, high = motion.band
    # placed, but not as labeled: the notes below say which DOFs
    labeled = not recovered.left_out and not any(one.note for one in recovered.sensors)
    at_nodes = _at_nodes(recovered)
    known = settings['known']
    others = len(recovered.sensors) - len(at_nodes)
    how = 'from the data' if recovered.relied else 'at a guess'
    rows = [v.row('Sensors', (f'{len(at_nodes)} at their nodes in {known} and {others} placed '
                              f'{how}: {kinds}' if at_nodes
                              else f'{len(recovered.sensors)} placed: {kinds}'), None,
                  'pass' if labeled else 'warn'),
            v.row('Histories', ', '.join(names), None, 'info'),
            v.row('Band', f'{low:.4g} to {high:.4g} Hz'
                  + (_between_lines(motion.spacing) if settings['band'] else
                     ', the lowest the data moves in'
                     if recovered.unclear else ', the lowest in which six motions stand '
                     f'{CLEAR:g} times above the seventh'), None, 'info'),
            v.row('Lines in the band', str(motion.lines), None, 'info'),
            v.row('Motion not explained', f'{100 * recovered.misfit:.2f} %', None,
                  'pass' if recovered.misfit <= POOR_MISFIT else 'warn')]
    turned = recovered.as_turned
    if turned is not None:
        # the directions were read as three translations, in a band of their own
        was_low, was_high = turned.motion.band
        rows.append(v.row('Directions', f'read as three translations in {was_low:.4g} to '
                          f'{was_high:.4g} Hz, which leave {100 * turned.misfit:.2f} % of that '
                          f'motion unexplained: most are within about '
                          f'{np.degrees(turned.misfit):.1f} degrees', None,
                          'pass' if turned.misfit <= POOR_MISFIT else 'warn'))
        if recovered.agree is not None:
            agreeing, compared = recovered.agree
            rows.append(v.row('Frame', f'fitted to {known}: {agreeing} of {compared} channels '
                              f'read within {AGREES:g} degrees of their directions there', None,
                              'pass' if agreeing == compared else 'warn'))
    elif at_nodes and recovered.agree is not None:
        agreeing, compared = recovered.agree
        rows.append(v.row('Frame', f'from {known}: the sensors at its nodes in coordinate systems of '
                          f'their own are given those systems, and {agreeing} of {compared} of '
                          f'their channels read within {AGREES:g} degrees of their directions '
                          'there', None,
                          'pass' if agreeing == compared else 'warn'))
    whose = f'The sensors {known} does not hold' if at_nodes else 'The sensors'
    if recovered.unclear:
        # placed all the same: what the placing rests on is said where it is read
        rows += [v.row('Six motions', recovered.unclear[0].upper() + recovered.unclear[1:]
                       + f' {whose} are placed on the six strongest all the same', None,
                       'warn'),
                 v.row('Positions', (f'of the sensors {known} does not hold: ' if at_nodes
                                     else '')
                       + (f'rest on the three weaker motions, '
                          f'{100 * recovered.weak_rigid:.1f} % of which is rigid motion of this '
                          'layout' if recovered.relied else 'a guess, not to be relied on: the '
                          'notes say why. Rigid Check scores the geometry against the data'),
                       None, 'info' if recovered.relied else 'warn')]
    pair = recovered.span_nodes
    between = f'nodes {pair[0]} and {pair[1]}' if pair else 'the farthest two'
    if known:
        rows.append(v.row('Size', f'from {known}', None, 'pass'))
    elif settings['span']:
        rows.append(v.row('Size', f'the span typed, between {between}', None, 'pass'))
    else:
        rows.append(v.row('Size', f'not known: {between} are one apart. Give a geometry that '
                          'holds some of the nodes, or the span between those two', None, 'warn'))
    rows.append(v.row('Mirror image',
                      'open: the other image fits the data as well. Four known nodes that '
                      'are not in a plane settle it' if recovered.image_open
                      else f'settled by {settings["known"]}', None,
                      'warn' if recovered.image_open else 'pass'))
    if any(one.slides for one in recovered.sensors):
        slid = [str(one.node) for one in recovered.sensors if one.node in recovered.slid]
        rows.append(v.row('One-axis sensors', 'each is somewhere on the line drawn through it; '
                          'its node in the known geometry places it'
                          + ('. Click in the 3-D view where one sits, on the model or beside '
                             'it, and the nearest slides along its axis to there, or drag the '
                             'arrow on it' if recovered.framed else '')
                          + (f'. Slid: {", ".join(slid)}' if slid else ''), None, 'info'))
    return rows + v.notes(recovered.notes, 'warn')


def geometry_from_motion(project: Any, params: dict[str, Any]) -> list[dict]:
    """`project.geometry_from_motion`: the sensors of one or several time
    histories, placed and turned by the rigid motion in their low band
    (`Project.motion_sensors`). The first view is the sensors where they
    were placed, each channel an arrow; the second the singular values of
    the channels' spectra, with the band read marked on it to be dragged; then the sensors
    as a table and what was and was not settled.
    Where the data holds three translations and no rotation the sensors
    are turned and not placed, and the views say so: the table gives the
    direction each channel reads along, and against a known geometry how
    far that is from its direction there. Where that geometry holds only
    some of the sensors the others are placed with its nodes held, and
    the views are those of sensors that were placed: each row of the
    table says whether the sensor is at its node, placed from the data
    or a guess, and the reading says which band the directions were read
    in and what the positions rest on. Where the data turns the structure
    enough to place every sensor, a known geometry's nodes are held the
    same way: the sensors it holds are at its nodes, measured in its
    coordinate systems, and the others are placed against them.
    Apply adds the geometry (`Project.geometry_from_motion`); without it
    nothing changes."""
    name = params['source']
    names = [name, *more_histories(params)]
    settings = _settings(params, project)
    title = ', '.join(names)
    # a place clicked in the 3-D view that was not acted on yet: the one-axis sensor whose
    # line passes nearest it slides along its axis to there, and takes the arrow. The arrow
    # dragged slides the sensor it is on by that much. The form keeps how far, as `slides`
    clicked = _clicked(params)
    new_place = bool(params['seen']) and clicked != params['seen']
    if new_place or params['slide_by']:
        with core_refusals():
            before = project.motion_sensors(*names, **settings)
            if new_place:
                node, along = nearest_slide(before, (params['x'], params['y'], params['z']))
            else:
                node, along = _handle(before, params['handle']), params['slide_by']
        if node is None:
            raise refused('no sensor of one axis has a position to slide along its axis')
        slides = dict(settings['slides'] or {})
        slides[node] = slides.get(node, 0.0) + along
        settings['slides'] = slides
        params = {**params, 'seen': clicked, 'handle': node, 'slide_by': 0.0,
                  'slides': ', '.join(f'{n}: {d:.9g}' for n, d in slides.items())}
    with core_refusals():
        try:
            recovered = project.motion_sensors(*names, **settings)
        except NotClear as error:
            # the preview draws what the refusal was judged on; Apply has nothing to make
            if params['keep']:
                raise
            return _not_clear(title, error)
    turned = recovered.turned_only
    model = (_behind(project, params['model'], recovered, settings['known'])
             if params['model'] else None)
    readings = (_turned_readings if turned else _readings)(recovered, names, settings)
    if model is not None:
        readings.append(v.row('Model', f'{params["model"]} is drawn behind the sensors, in the '
                              f'frame {settings["known"]} sets them in', None, 'info'))
    if params['keep']:
        with core_refusals():
            added = project.geometry_from_motion(*names, **settings)
        readings.append(v.row('Created', added, None, 'pass'))
    else:
        readings.append(v.row('Not created', 'Apply adds the geometry' if not turned
                              else 'Apply adds the geometry, of the sensors the known geometry '
                              'holds' if settings['known'] else 'Apply needs a geometry that '
                              'holds the nodes: the data does not place the sensors', None, 'info'))
    if recovered.held and not recovered.turned_only:
        scene = (f'Sensors of {title}: at their nodes in {settings["known"]}, and the others '
                 + ('from their motion' if recovered.relied else 'at a guess'))
    elif not turned:
        scene = f'Sensors of {title} from their motion'
    elif any(one.placed for one in recovered.sensors):
        scene = f'Sensors of {title} as they are turned, at their nodes in {settings["known"]}'
    else:
        scene = f'Sensors of {title} as they are turned, set out on a grid'
    drawn = _scene(scene, recovered, model)
    handle = _handle(recovered, params['handle']) if recovered.framed else None
    if handle is not None:
        # only in a known geometry's frame, where a place means something and a model can be
        # drawn to click on. The params are the form's own, none of them a length, with the
        # place last clicked as the one seen, so that only a new click is acted on
        held = {key: params[key] for key in ('source', 'more', 'records', 'more_records', 'low',
                                             'high', 'known', 'model', 'mirror', 'slides',
                                             'x', 'y', 'z')}
        held = {**held, 'keep': False, 'seen': _clicked(params), 'handle': handle}
        drawn['pick'] = v.picking(
            'project.geometry_from_motion', held, 'point',
            'Click where a one-axis sensor sits and it slides along its axis to there, or drag '
            'the arrow on one', ids=[int(node) for node in drawn['node_ids']])
        one = recovered.sensor(handle)
        along = one.reads_along(one.axes[0])
        across = np.eye(3)[int(np.argmin(np.abs(along)))]
        across = across - (across @ along) * along
        across /= np.linalg.norm(across)
        # one arrow, along the axis: the sensor slides nowhere else and does not turn
        drawn['gizmo'] = v.gizmo(one.position, [along, across, np.cross(along, across)],
                                 {'op': 'project.geometry_from_motion', 'params': held,
                                  'values': {'x': 'slide_by'}})
    return [drawn,
            _motions(f'Singular values of {title}', recovered.motion.bands, recovered.motion.values,
                     # placed on six all the same, whichever way the band was read
                     6 if recovered.unclear else recovered.motion.count, recovered.motion.band,
                     'Band, chosen' if settings['band'] is None else 'Band',
                     recovered.motion.spacing),
            (_turned_table(f'Sensors of {title}', recovered) if turned
             else _table(f'Sensors of {title}', recovered, settings['known'])),
            v.reading(f'Geometry from the motion of {title}', readings)]


def _kept(params: dict[str, Any]) -> bool:
    return params['keep']


OPERATIONS = (
    Operation(
        id='project.geometry_from_motion', title='Infer Geometry', workspace='signals',
summary='Where the sensors are and how they are turned, read from the rigid motion in '
                'the data. Pick several histories of the same sensors to read tests that shook '
                'the structure different ways together. Drag the band on the singular values. '
                'With a geometry that holds some of the nodes, click or drag the arrow in the '
                '3-D view to slide a sensor of one axis along it.',
        params=(_source('geometry_from_motion', 'Time history'), LOW, HIGH, KNOWN, SPAN, MIRROR,
                MODEL, RECORDS, MORE, MORE_RECORDS, SLIDES, X, Y, Z, SEEN, HANDLE, SLIDE_BY,
                KEEP),
        outputs=('shape3d', 'spectrum', 'table', 'reading'),
        run=geometry_from_motion, edits_when=_kept, commits='keep', opens_previewed=True),
)
