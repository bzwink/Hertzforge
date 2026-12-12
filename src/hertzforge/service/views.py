"""Builders for the viz kit's views (`schema/PROTOCOL.md`, "Views").

Arrays are placed in the view as numpy arrays; the codec (`frames.pack`)
turns each into an {"$array": id} reference on the way out.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

import numpy as np

Scale = Literal['log', 'linear']
Role = Literal['measured', 'reference', 'tolerance', 'abort', 'limit', 'drive', 'other']
Status = Literal['pass', 'warn', 'fail', 'info']
Shape = Literal['line', 'steps', 'law']


def axis(label: str, unit: str | None, scale: Scale) -> dict[str, Any]:
    """A view's axis: its label, unit (None when undefined) and scale."""
    return {'label': label, 'unit': unit, 'scale': scale}


def series(name: str, role: Role, x: Any, y: Any, shape: Shape = 'line',
           edges: Any = None, follows: int | None = None,
           color: str | None = None, autoscale: bool = True) -> dict[str, Any]:
    """One curve. f64 is kept for spectra, which are short.

    `shape` is how the points mean to be drawn (schema/PROTOCOL.md, Views);
    'steps' needs `edges`, one more than there are values. `follows` makes
    the curve a follower of the view's series at that index: a model's
    prediction of that measurement, drawn dashed in its colour. `color`
    (#rrggbb) draws the curve in that color instead of its role's.
    `autoscale` False leaves the curve out of the y range the plot sets
    itself: a model's prediction is drawn on the range its measurements
    set and clipped outside it, since a synthesis with no rigid-body
    modes falls toward zero at low frequency and would otherwise pull the
    range down by decades.
    """
    x = np.ascontiguousarray(x, dtype=np.float64)
    y = np.ascontiguousarray(y, dtype=np.float64)
    if x.shape != y.shape or x.ndim != 1:
        raise ValueError(f'series {name!r}: x {x.shape} and y {y.shape} must '
                         'be one-dimensional and the same length')
    out = {'name': name, 'role': role, 'x': x, 'y': y}
    if shape == 'steps':
        edges = np.ascontiguousarray(edges, dtype=np.float64)
        if edges.shape != (y.size + 1,):
            raise ValueError(f'series {name!r}: {y.size} binned values need '
                             f'{y.size + 1} edges, not {edges.shape}')
        out.update(shape='steps', edges=edges)
    elif shape != 'line':
        out['shape'] = shape
    if follows is not None:
        out['follows'] = follows
    if color is not None:
        out['color'] = color
    if not autoscale:
        out['autoscale'] = False
    return out


def can_draw(values: Any, above_zero: bool = False) -> np.ndarray:
    """Which values an axis can draw: a finite number, and above zero on a log
    axis (`above_zero`). Every curve's points are judged by this one rule; a view
    then leaves the others out (`drawable_points`) or draws them as a gap."""
    values = np.asarray(values, dtype=float)
    return np.isfinite(values) & (values > 0.0) if above_zero else np.isfinite(values)


def drawable_points(x: Any, y: Any, positive: bool = False,
                    x_above_zero: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """A curve's points with those that cannot be drawn left out (`can_draw`):
    `positive` for values on a log axis, `x_above_zero` for an abscissa on one."""
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    keep = can_draw(x, x_above_zero) & can_draw(y, positive)
    return x[keep], y[keep]


def drawable(name: str, role: Any, x: Any, y: Any, positive: bool = False,
             x_above_zero: bool = False) -> dict[str, Any]:
    """A `series` of the points `drawable_points` keeps."""
    return series(name, role, *drawable_points(x, y, positive, x_above_zero))


def shaped(name: str, role: Role, data: Any, x: Any, y: Any) -> dict[str, Any]:
    """A curve drawn as `data` calls for.

    The shape is `plot.drawing_shape`'s: a density per bin is
    stepped across its bin, with `plot.bin_edges` (the object's own
    band edges when it has them); a breakpoint law is resampled along its
    power law with `plot.as_power_law`; anything else is a line.
    `x` and `y` are the lines to draw, already cut to what is shown.
    """
    from hertzforge.drawing.plot import as_power_law, drawing_shape

    shape = drawing_shape(data)
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if shape == 'steps' and x.size > 1:
        return series(name, role, x, y, 'steps', drawn_edges(data, x))
    if shape == 'law':
        finite = np.isfinite(y)
        if finite.sum() > 1:
            x, y = as_power_law(x[finite], y[finite])
        return series(name, role, x, y, 'law')
    return series(name, role, x, y)


def drawn_edges(data: Any, x: Any) -> np.ndarray | None:
    """The edges of the bins that the lines `x` of `data` are drawn across,
    one more than there are lines, by the drawing rule (`plot.bin_edges`):
    the object's own bands when it has them, otherwise midway between
    neighboring lines with the outer edges mirrored. None for fewer than
    two lines, which the rule gives no bins."""
    from hertzforge.drawing.plot import bin_edges

    x = np.asarray(x, dtype=float)
    if x.size < 2:
        return None
    widths = getattr(data, 'bandwidth', None)
    if widths is not None and np.ndim(widths) == 0:
        widths = np.full(x.size, float(widths))
    elif widths is not None:
        widths = np.asarray(widths, dtype=float)
        full = np.asarray(data.abscissa, dtype=float)
        widths = widths[np.searchsorted(full, x)]
    return bin_edges(x, widths)


def spectrum(title: str, x: dict, y: dict, lines: Sequence[dict],
             link: str | None = None,
             regions: Sequence[dict] = (), handles: Sequence[dict] = ()) -> dict[str, Any]:
    """A `spectrum` view of `lines` on the axes `x` and `y`. Panes with
    the same `link` share a cursor position on x; `regions` are shaded
    behind the curves."""
    out = {'view': 'spectrum', 'title': title, 'x': x, 'y': y,
           'series': list(lines)}
    if link is not None:
        out['link'] = link
    if regions:
        out['regions'] = list(regions)
    if handles:
        out['handles'] = list(handles)
    return out


def region(x0: float, x1: float, kind: Literal['frame', 'cut', 'span', 'over', 'under'],
           label: str | None = None, drag: dict[str, Any] | None = None,
           window: Sequence[float] | None = None, level: int = 0, rows: int = 1,
           snap: dict[str, float] | None = None,
           within: tuple[float, float] | None = None,
           between: tuple[float, float] | None = None,
           figures: int | None = None,
           grid: tuple[float, float] | None = None) -> dict[str, Any]:
    """A span of x behind a spectrum's curves: a `frame` averaged from, a
    `cut` left out, a `span` (its edges drawn, nothing shaded), or lines `over` or
    `under` an abort limit, shaded in the limit's color. With
    `drag` (`dragging`) it is moved on the plot: its middle slides it and
    an edge moves that edge. A frame with `window` (its weights from 0 to 1,
    evenly spaced from x0 to x1) has that window drawn on a rail above the
    curves and its shading follow it; `level` is its row on the rail, of
    `rows`, since frames that overlap cannot share one. A dragged span of frames
    carries `snap`: a frame's length (`frame`) and the step from one frame to the
    next (`hop`), in x, and the record's ends (`low`, `high`), so the plot can
    draw the whole frames a drag would leave while it is still being dragged.
    A dragged span that is what is kept of a record carries `within`, the
    record's ends: the span stays between them while it is dragged, and the
    `cut` regions drawn with it follow its edges, one from the low end to its
    x0 and one from its x1 to the high end. A dragged span that only has to
    stay clear of what is beside it carries `between`, the ends of the gap it
    may be dragged in (a shock window, from where the window before it closes
    to where the next one opens): it stays between them while it is dragged,
    and nothing else on the plot moves with it. With `figures` an edge let go is
    sent rounded to that many significant figures: a pointer is let go at a
    pixel, and a frequency read off one to twelve figures is not a setting
    anyone chose. With `grid`, (origin, step), a dragged edge stops only at
    origin + k step, k = 0, 1, ...: the points midway between spectral lines,
    for a band read on whole lines. A point is reached from the side of it
    a line lies on: x goes to the grid point just below the first line at or
    above it, the lines being the points midway between grid points."""
    out: dict[str, Any] = {'x0': float(x0), 'x1': float(x1), 'kind': kind}
    if label:
        out['label'] = label
    if drag is not None:
        out['drag'] = drag
    if window is not None:
        out['window'] = [float(w) for w in window]
        out['level'] = int(level)
        out['rows'] = int(rows)
    if snap is not None:
        out['snap'] = {key: float(value) for key, value in snap.items()}
    if within is not None:
        out['within'] = {'low': float(within[0]), 'high': float(within[1])}
    if between is not None:
        out['between'] = {'low': float(between[0]), 'high': float(between[1])}
    if figures is not None:
        out['figures'] = int(figures)
    if grid is not None:
        out['grid'] = {'origin': float(grid[0]), 'step': float(grid[1])}
    return out


def dragging(op: str, params: dict[str, Any], low: str, high: str | None = None,
             only: Literal['low', 'high'] | None = None,
             live: dict[str, Any] | None = None) -> dict[str, Any]:
    """What makes a region draggable: the operation that sets the span,
    run with `params` and the new x0 as `low` and, when `high` is given,
    the new x1 as `high`. Without `high` only the whole span slides. With
    `only` that edge alone is dragged, and only its param is sent: the
    other edge is not a setting (a low-pass has no low edge). `live`
    ({'op', 'params'}) is a reading that changes nothing, run with the
    edges as they stand while the span is still being dragged: its
    `spectrum` view's curves take the place of the curves on the plot
    dragged on, so what the edge does is seen before it is let go."""
    out: dict[str, Any] = {'op': op, 'params': dict(params), 'low': low}
    if high is not None:
        out['high'] = high
    if only is not None:
        out['only'] = only
    if live is not None:
        out['live'] = {'op': live['op'], 'params': dict(live['params'])}
    return out


def picking(op: str, params: dict[str, Any],
            target: Literal['point', 'nodes', 'faces', 'arrows'],
            hint: str, **fields: Any) -> dict[str, Any]:
    """What a click in a `shape3d` view does: run `op` with `params` and
    what was clicked. A 'point' click sends the place it lands as `x`, `y`
    and `z`, on the model's surface or plane. `ids` is the node id of each
    of the first rows, the model's own nodes. A 'nodes' click picks the
    node under it of those, and `count` of them (0: as many as wanted,
    then Enter) go as `param`, a list such as '4, 7, 9'. A 'faces' click
    toggles the surface its
    triangle belongs to (`faces`, one owner a triangle, -1 for none): a
    surface in `kept` is named in the `out` param, any other in `back`.
    An 'arrows' click picks the view's DOF arrow under it and sends that
    arrow's entry of `values` (0: it picks nothing) as `param`.
    `hint` says what a click does."""
    out: dict[str, Any] = {'op': op, 'params': dict(params), 'target': target, 'hint': hint}
    for key, value in fields.items():
        out[key] = np.asarray(value, np.int32) if key == 'faces' else value
    return out


def row(label: str, value: float | str, unit: str | None,
        status: Status) -> dict[str, Any]:
    """One row of a `reading` view. A non-finite float is a ValueError:
    a value that could not be read is sent as words, never as NaN or
    inf."""
    if isinstance(value, float) and not np.isfinite(value):
        raise ValueError(f'reading {label!r} is {value}; a value that was not '
                         'read is said in words, not sent as a number')
    return {'label': label, 'value': value, 'unit': unit, 'status': status}


def notes(said: Any, status: Status = 'info') -> list[dict]:
    """A `row` per note, each as a sentence; an empty note is no row."""
    return [row('Note', note[0].upper() + note[1:], None, status) for note in said if note]


def reading(title: str, rows: Sequence[dict]) -> dict[str, Any]:
    """A `reading` view: a titled table of `row`s."""
    return {'view': 'reading', 'title': title, 'rows': list(rows)}


def gizmo(origin: Sequence[float], axes: Sequence[Sequence[float]], slide: dict[str, Any],
          turn: dict[str, Any] | None = None) -> dict[str, Any]:
    """Arrows and rings at `origin`, along the three `axes`, to drag in a `shape3d` view:
    letting go runs `slide` or `turn`, each {'op', 'params', 'values', 'adds'}: `values` names
    the param a drag along an axis goes in, in meters or degrees, and `adds` (optional) the
    other params that axis adds. An axis `values` does not name has no arrow or ring, and with
    no `turn` there are arrows alone."""
    out = {'origin': [float(v) for v in origin], 'axes': [[float(v) for v in row] for row in axes],
           'slide': slide}
    if turn is not None:
        out['turn'] = turn
    return out


def shape3d(title: str, unit: str, nodes: np.ndarray,
            modes: Sequence[dict], triangles: np.ndarray | None = None,
            lines: np.ndarray | None = None,
            **extra: Any) -> dict[str, Any]:
    """A mesh and its modes. Nodes and shapes are f32 [N, 3]; triangles and
    lines u32 [T, 3] and [L, 2]. `extra` fields ride along (the schema
    allows them), such as how the shapes are normalized, or `node_ids`,
    the drawn nodes' ids (u32 [N]) for the view's hover captions."""
    out: dict[str, Any] = {'view': 'shape3d', 'title': title, 'unit': unit,
                           'nodes': np.ascontiguousarray(nodes, np.float32)}
    if extra.get('node_ids') is not None:
        extra['node_ids'] = np.ascontiguousarray(extra['node_ids'], np.uint32)
    if extra.get('overlay_triangles') is not None:
        extra['overlay_triangles'] = np.ascontiguousarray(extra['overlay_triangles'],
                                                          np.uint32).reshape(-1, 3)
    if extra.get('overlay_lines') is not None:
        extra['overlay_lines'] = np.ascontiguousarray(extra['overlay_lines'],
                                                      np.uint32).reshape(-1, 2)
    if lines is not None and len(lines):
        out['lines'] = np.ascontiguousarray(lines, np.uint32).reshape(-1, 2)
    if triangles is not None and len(triangles):
        out['triangles'] = np.ascontiguousarray(triangles,
                                                np.uint32).reshape(-1, 3)
    out['modes'] = list(modes)
    out.update(extra)
    return out


def image(title: str, fmt: str, data: bytes) -> dict[str, Any]:
    """An `image` view: a photo as its encoded bytes (png or jpeg), never
    re-encoded, titled by its name. The shell draws it at its own aspect."""
    if fmt not in ('png', 'jpeg'):
        raise ValueError(f'an image view is png or jpeg, not {fmt!r}')
    return {'view': 'image', 'title': title, 'format': fmt,
            'bytes': np.frombuffer(bytes(data), dtype=np.uint8)}


def waterfall(title: str, x: dict, z: dict, records: Sequence[str],
              curves: Sequence[tuple[Any, Any]], x_range: tuple[float, float],
              z_range: tuple[float, float] | None = None,
              page: dict[str, int] | None = None) -> dict[str, Any]:
    """A `waterfall` view: each record a polyline at its own depth.

    `curves` is one (x, z) pair per record, front to back, in display
    units and not logged (the shell takes the log when an axis reads
    log); a NaN is a gap. They go out as two flat f32 arrays and the u32
    offsets where each record starts, which is what the shell uploads
    to the GPU as one geometry. `x_range` is the span where something
    is drawn, `z_range` a level range the object pins (a coherence's 0
    to 1.05), and `page` which page of how many this is, of how many
    records."""
    counts = [len(cx) for cx, _cz in curves]
    offsets = np.concatenate([[0], np.cumsum(counts)]).astype(np.uint32)
    xs = [np.asarray(cx, dtype=np.float32) for cx, _cz in curves]
    zs = [np.asarray(cz, dtype=np.float32) for _cx, cz in curves]
    out: dict[str, Any] = {
        'view': 'waterfall', 'title': title, 'x': x, 'z': z,
        'records': [str(label) for label in records],
        'offsets': offsets,
        'x_values': np.concatenate(xs) if xs else np.empty(0, np.float32),
        'z_values': np.concatenate(zs) if zs else np.empty(0, np.float32),
        'x_range': [float(x_range[0]), float(x_range[1])],
    }
    if z_range is not None:
        out['z_range'] = [float(z_range[0]), float(z_range[1])]
    if page is not None:
        out['page'] = dict(page)
    return out


def staged(view: dict[str, Any], stations: Sequence[str], depths: Sequence[int],
           roles: Sequence[str], zones: Sequence[dict] = (), exceed: Sequence[dict] = (),
           walls: Sequence[Any] = (), surface: bool = False,
           autoscale: Sequence[bool] = ()) -> dict[str, Any]:
    """A `waterfall` view turned into one of the stages: its
    records stand at named `stations` (`depths`, one station index a
    record, so two records can share one) and are drawn by `roles` (a
    'measured' record colored by level, any other in its role's color).

    `zones` are a station's limit bands, each {station, kind 'warning' or
    'abort', side 'upper' or 'lower', x, inner, outer}, with no `outer`
    when the band runs to the stage's top or floor. `exceed` are the lines
    a measurement went past an abort limit, each {station, side, x0, x1,
    z}: one rectangle a line from its limit to the top or the floor.
    `walls` are curves of one abscissa a station, drawn as translucent
    walls from floor to top (a scalogram's cone of influence). `surface`
    draws the records as one surface, every record on the same abscissa.
    `autoscale`, one a record, leaves a False record out of the level
    range the stage sets itself, as a spectrum's series of that name."""
    view['stations'] = [str(s) for s in stations]
    view['depths'] = [int(d) for d in depths]
    view['roles'] = list(roles)
    if zones:
        view['zones'] = [{**z, **{k: np.asarray(z[k], np.float32)
                                  for k in ('x', 'inner', 'outer') if k in z}} for z in zones]
    if exceed:
        view['exceed'] = [{**e, **{k: np.asarray(e[k], np.float32) for k in ('x0', 'x1', 'z')}}
                          for e in exceed]
    if len(walls):
        view['walls'] = [np.asarray(w, np.float32) for w in walls]
    if surface:
        view['surface'] = True
    if autoscale and not all(autoscale):
        view['autoscale'] = [bool(a) for a in autoscale]
    return view


def pathed(view: dict[str, Any], y: dict, y_values: Any, y_range: tuple[float, float],
           roles: Sequence[str], zones: Sequence[dict] = (),
           exceed: Sequence[dict] = ()) -> dict[str, Any]:
    """A `waterfall` view whose records are paths: each point at a depth of
    its own on the axis `y` (`y_values`, one a point, `y_range` the span),
    rather than at its record's station, as the sine stage places a tone
    through time. `zones` carry `y` beside `x` and `exceed` carries `y0`
    and `y1`, so the bands and the rectangles follow the path."""
    view['y'] = dict(y)
    view['y_values'] = np.ascontiguousarray(y_values, dtype=np.float32)
    if view['y_values'].shape != view['x_values'].shape:
        raise ValueError('a path needs one depth a point')
    view['y_range'] = [float(y_range[0]), float(y_range[1])]
    view['roles'] = list(roles)
    if zones:
        view['zones'] = [{**z, **{k: np.asarray(z[k], np.float32)
                                  for k in ('x', 'y', 'inner', 'outer') if k in z}} for z in zones]
    if exceed:
        view['exceed'] = [{**e, **{k: np.asarray(e[k], np.float32)
                                   for k in ('x0', 'x1', 'y0', 'y1', 'z')}} for e in exceed]
    return view


def mode(index: int, frequency_hz: float, damping: float | None,
         shape: np.ndarray, label: str | None = None) -> dict[str, Any]:
    """One mode of a `shape3d` view: its 1-based index, frequency,
    damping (None when not stated) and its [N, 3] shape. A complex shape
    travels as its real part in `shape` and its imaginary part in
    `shape_imag`, both f32; a real one, or a complex one whose imaginary
    part is all zero, carries `shape` alone. `label` names a shape that is
    not a mode, shown in place of "Mode <index>"."""
    out = {'index': int(index), 'frequency_hz': float(frequency_hz),
           'damping': None if damping is None else float(damping),
           'shape': np.ascontiguousarray(np.real(shape), np.float32)}
    if np.iscomplexobj(shape) and np.any(np.imag(shape)):
        out['shape_imag'] = np.ascontiguousarray(np.imag(shape), np.float32)
    if label is not None:
        out['label'] = label
    return out


def heatmap(title: str, row_label: str, ticks: Sequence[str], x: dict, x_values: Any,
            values: Any, value_label: str, value_unit: str | None,
            row_bands: Sequence[dict] = (), edges: Any = None) -> dict[str, Any]:
    """A `heatmap` view: rows of values against frequency, f32 [R, C], one
    tick per row and `x_values` the frequency of each column. `row_bands`
    are each row's alarm and abort bands where the values are errors; with
    none the values run 0 to 1, as a coherence does. `edges`, one more than
    the columns, are the bins each column is drawn across (`drawn_edges`);
    without them the shell has no bins to draw."""
    values = np.ascontiguousarray(values, np.float32)
    x_values = np.ascontiguousarray(x_values, np.float64)
    if values.ndim != 2 or values.shape != (len(ticks), x_values.size):
        raise ValueError(f'heatmap {title!r}: values {values.shape} must be one row per tick '
                         f'({len(ticks)}) and one column per x value ({x_values.size})')
    out = {'view': 'heatmap', 'title': title,
           'rows': {'label': row_label, 'ticks': [str(t) for t in ticks]},
           'x': x, 'x_values': x_values, 'values': values,
           'value': {'label': value_label, 'unit': value_unit},
           'row_bands': list(row_bands)}
    if edges is not None:
        edges = np.ascontiguousarray(edges, np.float64)
        if edges.shape != (x_values.size + 1,):
            raise ValueError(f'heatmap {title!r}: edges {edges.shape} must be one more than '
                             f'the x values ({x_values.size})')
        out['edges'] = edges
    return out


def matrix(title: str, rows: dict[str, Any], columns: dict[str, Any],
           values: np.ndarray, value_label: str,
           value_range: tuple[float, float]) -> dict[str, Any]:
    """A `matrix` view: one value per (row, column) cell, f32 [R, C], drawn
    as a colored grid. `rows` and `columns` are each `{"label", "ticks"}`,
    one tick per row or column, and `"indices"` when the axis shows some of
    an object's items: each row's or column's index in the object, which a
    pick on the grid names it by. `value_range` pins the color scale, so two
    matrices of the same quantity read alike."""
    values = np.ascontiguousarray(values, np.float32)

    def axis(given: dict[str, Any]) -> dict[str, Any]:
        out = {'label': given['label'], 'ticks': list(given['ticks'])}
        if given.get('indices') is not None:
            out['indices'] = [int(i) for i in given['indices']]
        return out

    return {'view': 'matrix', 'title': title, 'rows': axis(rows), 'columns': axis(columns),
            'values': values.reshape(len(rows['ticks']), len(columns['ticks'])),
            'value_label': value_label,
            'value_range': [float(value_range[0]), float(value_range[1])]}


def table(title: str, columns: Sequence[str], rows: Sequence[Sequence[str]],
          edit: dict[str, Any] | None = None) -> dict[str, Any]:
    """A `table` view: rows of text under column headings, one cell per
    column. With `edit` ({'op', 'params', 'columns'}, see `editing`) its
    cells are typed into in place."""
    columns = [str(c) for c in columns]
    rows = [[str(cell) for cell in row] for row in rows]
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(f'table {title!r}: a row of {len(row)} cells under '
                             f'{len(columns)} columns')
    out = {'view': 'table', 'title': title, 'columns': columns, 'rows': rows}
    if edit is not None:
        if len(edit['columns']) != len(columns):
            raise ValueError(f'table {title!r}: {len(edit["columns"])} edit keys for '
                             f'{len(columns)} columns')
        out['edit'] = edit
    return out


def editing(op: str, params: dict[str, Any], columns: Sequence[str | None],
            choices: dict[str, list[str]] | None = None,
            kinds: dict[str, str] | None = None) -> dict[str, Any]:
    """What makes a `table` view's cells editable: the operation that sets
    one (taking `row` from 1, `column` and `value` beside `params`), each
    column's key, or None for a column that is read only, what a column
    offers by key, a shortlist the cell can still be typed past, and how a
    column is edited (`kinds`, by key: 'choice' from its list, 'flag' by a
    check box, 'date' in a date field, 'unit' from a shortlist, 'number'
    or 'text' typed)."""
    out = {'op': op, 'params': dict(params), 'columns': list(columns)}
    if choices:
        out['choices'] = {key: list(values) for key, values in choices.items()}
    if kinds:
        out['kinds'] = dict(kinds)
    return out


def bars(title: str, label: str, unit: str | None, labels: Sequence[str],
         values: Sequence[float | None], *, under: float | None = None,
         over: float | None = None, at_limit: Literal['in', 'out'] = 'in',
         missing: Literal['none', 'under'] = 'none',
         notes: Sequence[str | None] | None = None, baseline: float = 0.0,
         floor: float | None = None) -> dict[str, Any]:
    """A `bars` view: a bar a row, judged here against its thresholds.

    A value under `under` is 'under' and one over `over` is 'over'; at a
    threshold exactly it is in, or out with `at_limit` 'out' (a waveform
    error at its ceiling has failed it). A row with no number (None or not
    finite) draws no bar and is not judged, or is 'under' with `missing`
    'under': a signal-to-noise with no signal above its noise is the worst
    reading there is. `notes` are said along their rows; `baseline` is
    where the bars grow from (a kurtosis from its Gaussian 3); `floor`
    keeps the axis above it (a share cannot be negative).
    """
    labels = [str(text) for text in labels]
    shown: list[float | None] = []
    for value in values:
        value = None if value is None else float(value)
        shown.append(value if value is not None and np.isfinite(value) else None)
    if len(shown) != len(labels):
        raise ValueError(f'bars {title!r}: {len(shown)} values for {len(labels)} labels')
    states: list[str | None] = []
    for value in shown:
        if value is None:
            states.append('under' if missing == 'under' else None)
        elif over is not None and (value > over or (at_limit == 'out' and value == over)):
            states.append('over')
        elif under is not None and (value < under or (at_limit == 'out' and value == under)):
            states.append('under')
        else:
            states.append(None)
    out: dict[str, Any] = {'view': 'bars', 'title': title,
                           'value': {'label': label, 'unit': unit},
                           'labels': labels, 'values': shown, 'states': states,
                           'under': None if under is None else float(under),
                           'over': None if over is None else float(over),
                           'baseline': float(baseline)}
    if floor is not None:
        out['floor'] = float(floor)
    if notes is not None:
        notes = [None if note is None else str(note) for note in notes]
        if len(notes) != len(labels):
            raise ValueError(f'bars {title!r}: {len(notes)} notes for {len(labels)} labels')
        if any(notes):
            out['notes'] = notes
    return out


def grouped(view: dict[str, Any], groups: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """A `spectrum` whose series are shown a set at a time, chosen from a
    list: each group a `{'label', 'series', 'readouts'?}`, `series` the
    indices into the view's series, `readouts` the
    `{'label', 'text', 'status'}` readings that go with it. The axes span
    every group, so choosing another does not move them."""
    count = len(view['series'])
    out = []
    for group in groups:
        indices = [int(i) for i in group['series']]
        if not indices or any(i < 0 or i >= count for i in indices):
            raise ValueError(f"group {group['label']!r}: series {indices} outside "
                             f'the view\'s {count}')
        entry = {'label': str(group['label']), 'series': indices}
        if group.get('readouts'):
            entry['readouts'] = [{'label': str(r['label']), 'text': str(r['text']),
                                  'status': r['status']} for r in group['readouts']]
        out.append(entry)
    return {**view, 'groups': out}
