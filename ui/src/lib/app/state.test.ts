import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AppState, paneKey } from '$lib/app/state.svelte';
import { readConfig } from '$lib/app/config';
import { RequestError } from '$lib/protocol/client.svelte';
import type { ActionColumn, ActionRow, OperationDescriptor, ProjectSummary, View } from '$lib/protocol/types';

// The real state class with the service stubbed. `followPreview()` is called by hand where the
// `$effect` in Analyze.svelte would run it again: what it does given the state is proved here,
// that the effect runs it when the state changes is not.

const geometry = { name: 'geometry', label: 'Geometry', type: 'enum', options_from: 'objects:geometry' };
const addBlock = {
	id: 'project.add_solid_block',
	title: 'Add Block',
	workspace: 'geometry',
	modules: ['geometry'],
	previews: true,
	outputs: ['reading'],
	params: [geometry, { name: 'x', label: 'x', type: 'number', default: 0 }]
} as unknown as OperationDescriptor;
const editSolid = {
	id: 'project.edit_solid',
	title: 'Edit Solid',
	workspace: 'geometry',
	modules: ['geometry'],
	previews: true,
	outputs: ['reading'],
	params: [geometry, { name: 'solid', label: 'Solid', type: 'integer', default: 1 }, { name: 'length', label: 'Length', type: 'string', default: '' }]
} as unknown as OperationDescriptor;

const summary = {
	title: 't',
	file: null,
	modified: false,
	active_geometry: 'G',
	links: [],
	unresolved: [],
	objects: [
		{ name: 'G', kind: 'geometry', records: 0, groups: [], verbs: [] },
		{ name: 'H', kind: 'geometry', records: 0, groups: [], verbs: [] }
	]
} as unknown as ProjectSummary;

type Sent = { op?: string; params?: Record<string, unknown>; preview?: boolean };

function make() {
	const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
	const runs: Sent[] = [];
	const answers = { refuse: '' };
	const request = vi.fn(async (method: string, params: Sent) => {
		if (method === 'op.run') {
			runs.push(params);
			if (answers.refuse) throw new RequestError('refused', answers.refuse, method);
			if (params.op === editSolid.id && !params.params?.length) throw new RequestError('refused', 'type what changes', method);
			return { views: [{ view: 'reading', title: params.preview ? 'PREVIEW' : 'REAL', rows: [] }], project: params.preview ? undefined : summary };
		}
		if (method === 'project.actions') return { table: { columns: [{ kinds: ['geometry'], current: true, rows: [] }] } };
		if (method === 'project.show') return { title: 'shown', views: [], note: '' };
		return {};
	});
	(app.analysis as unknown as { request: unknown }).request = request;
	app.catalog = { operations: [addBlock, editSolid] } as never;
	app.project.summary = summary;
	return { app, a: app.analyze, runs, answers };
}

const row = (op: OperationDescriptor) => ({ id: op.id, verb: op.title, kind: 'run', ready: true, fill: { geometry: 'G' } }) as unknown as ActionRow;
const column = { kinds: ['geometry'], current: true, rows: [] } as unknown as ActionColumn;
const said = (a: ReturnType<typeof make>['a']) => (a.reading?.views[0] as { title?: string } | undefined)?.title;
const rest = () => vi.advanceTimersByTimeAsync(400);

describe('a form that previews', () => {
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());

	it('draws what it would do once the typing rests', async () => {
		const { a } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		expect(a.reading?.title).toBe('Add Block, preview');
		expect(said(a)).toBe('PREVIEW');
	});

	it('runs nothing once the form is closed, whatever the selection does', async () => {
		const { app, a, runs } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		a.closeForm();
		const before = runs.length;
		app.project.clickObject('H', ['G', 'H']);
		await vi.advanceTimersByTimeAsync(0);
		a.followPreview();
		await rest();
		expect(a.formOpen).toBe(false);
		expect(runs.length).toBe(before);
		expect(a.reading).toBeNull();
	});

	it('keeps its preview on the stage while a new pick is taken, and drops it with the form', async () => {
		const { app, a } = make();
		const stub = app.analysis as unknown as { request: (method: string, params: Sent) => Promise<unknown> };
		const answer = stub.request;
		let offered = true;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		stub.request = async (method, params) =>
			method === 'project.actions' ? { table: { columns: [{ ...column, rows: offered ? [row(addBlock)] : [] }] } } : answer(method, params);
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		const drawn = a.reading;
		expect(said(a)).toBe('PREVIEW');
		await a.showSelection();
		await vi.advanceTimersByTimeAsync(0);
		expect(a.formOpen).toBe(true);
		expect(a.reading).toBe(drawn);
		offered = false;
		await a.showSelection();
		await vi.advanceTimersByTimeAsync(0);
		expect(a.formOpen).toBe(false);
		expect(a.reading).toBeNull();
	});

	it('Back takes a preview off the stage', async () => {
		const { a } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		a.closeForm();
		expect(a.reading).toBeNull();
		expect(a.readingId).toBeNull();
	});

	it('Back leaves a reading that ran', async () => {
		const { a } = make();
		await a.perform(row(addBlock), column);
		await a.run();
		expect(said(a)).toBe('REAL');
		a.closeForm();
		expect(said(a)).toBe('REAL');
	});

	it('Back before the typing rests: nothing goes out', async () => {
		const { a, runs } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await vi.advanceTimersByTimeAsync(50);
		a.closeForm();
		await rest();
		expect(runs.length).toBe(0);
		expect(a.reading).toBeNull();
	});

	it('opened again, it draws again', async () => {
		const { a } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		a.closeForm();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		expect(said(a)).toBe('PREVIEW');
	});

	it('a Run inside the debounce is not overwritten by its own preview', async () => {
		const { a, runs } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		a.values = { ...a.values, [addBlock.id]: { ...a.currentValues, x: 5 } };
		a.followPreview();
		await vi.advanceTimersByTimeAsync(50);
		await a.run();
		a.followPreview();
		await rest();
		expect(said(a)).toBe('REAL');
		expect(runs.map((r) => r.preview ?? false)).toEqual([true, false]);
	});

	it('opening a form that waits for typing says nothing', async () => {
		const { a, runs } = make();
		await a.perform(row(editSolid), column);
		a.followPreview();
		await rest();
		expect(runs.length).toBe(1);
		expect(a.runError).toBeNull();
		expect(a.reading).toBeNull();
	});

	it('nor does the row filling in the part picked in the tree count as typing', async () => {
		const { a } = make();
		const picked = { ...row(editSolid), fill: { geometry: 'G', solid: '2' } } as ActionRow;
		await a.perform(picked, column);
		expect(a.currentValues.solid).toBe(2);
		a.followPreview();
		await rest();
		expect(a.runError).toBeNull();
	});

	it('what was typed being refused says why, and takes the last preview down', async () => {
		const { a, answers } = make();
		await a.perform(row(addBlock), column);
		a.followPreview();
		await rest();
		expect(said(a)).toBe('PREVIEW');
		answers.refuse = 'the width is above zero';
		a.values = { ...a.values, [addBlock.id]: { ...a.currentValues, x: -1 } };
		a.followPreview();
		await rest();
		expect(a.runError).toBe('the width is above zero');
		expect(a.reading).toBeNull();
	});
});

describe('a drag in a reading', () => {
	it('refused, draws the same views anew, so the handle goes back to where it is', async () => {
		const { a, answers } = make();
		await a.perform(row(addBlock), column);
		await a.run();
		const before = a.reading!.views[0];
		answers.refuse = 'not there';
		await a.pickInReading({ op: 'project.slide_coordinate_system', params: {} }, { distance: 1 });
		expect(a.runError).toBe('not there');
		expect(a.reading!.views[0]).not.toBe(before);
		expect(a.reading!.views[0]).toEqual(before);
	});
});

describe('a row picked in a reading\'s table', () => {
	it('leaves the form holding what the answered 3-D view says is picked, so a field changed next keeps it', async () => {
		// Rigid Body Check: a channel picked in the scores, then Color by changed, still draws that channel
		const { app, a } = make();
		await a.perform(row(addBlock), column);
		await a.run();
		const stub = app.analysis as unknown as { request: (method: string, params: Sent) => Promise<unknown> };
		stub.request = async (_method, params) => ({
			views: [{ view: 'shape3d', title: 'stage', pick: { op: params.op, params: { ...params.params }, target: 'arrows', param: 'x', values: [1, 2] } }]
		});
		a.reading = { title: 'r', views: [{ view: 'shape3d', title: 'stage' } as unknown as View, { view: 'table', title: 'scores', columns: [], rows: [] } as unknown as View] };
		await a.pickReadingRow({ op: addBlock.id, params: { ...a.currentValues }, param: 'x', column: 0 } as never, '3');
		expect(a.currentValues.x).toBe(3);
		expect(a.reading!.views[1].view).toBe('table');
	});
});

describe('a span dragged on a preview', () => {
	// Brandon, 2026-11-29: a limit the plot shows is set by dragging it on the plot.
	const inferGeometry = {
		id: 'project.geometry_from_motion',
		title: 'Infer Geometry',
		workspace: 'signals',
		modules: ['signals'],
		commits: 'keep',
		opens_previewed: true,
		outputs: ['spectrum', 'reading'],
		params: [geometry, { name: 'low', label: 'Band from', type: 'number', default: 0 }, { name: 'high', label: 'Band to', type: 'number', default: 0 }, { name: 'keep', label: 'Create', type: 'boolean', default: false }]
	} as unknown as OperationDescriptor;
	const band = { op: inferGeometry.id, params: {}, low: 'low', high: 'high' };

	async function opened() {
		const made = make();
		made.app.catalog = { operations: [addBlock, editSolid, inferGeometry] } as never;
		await made.a.perform(row(inferGeometry), column);
		await made.a.run(true);
		return made;
	}

	it('sets the fields it names and previews again, without applying', async () => {
		const { a, runs } = await opened();
		const before = runs.length;
		await a.spanOnReading(band, 12.5, 48);
		expect(runs.length).toBe(before + 1);
		expect(runs.at(-1)?.params).toMatchObject({ low: 12.5, high: 48, keep: false });
		expect(a.currentValues).toMatchObject({ low: 12.5, high: 48 });
		expect(a.reading?.title).toBe('Infer Geometry, preview');
	});

	it('keeps four figures of an edge let go', async () => {
		const { a, runs } = await opened();
		await a.spanOnReading(band, 1.5, 60.84947765721793);
		expect(runs.at(-1)?.params).toMatchObject({ low: 1.5, high: 60.85 });
	});

	it('keeps an edge on a grid of lines between the same two lines', async () => {
		const { a, runs } = await opened();
		// lines 1/30 Hz apart: four figures would send 1235 Hz, more than fourteen lines higher
		await a.spanOnReading(band, 1.5, 1234.5166666666667, { origin: 1 / 60, step: 1 / 30 });
		const high = runs.at(-1)?.params?.high as number;
		expect(Math.abs(high - 1234.5166666666667)).toBeLessThan(1 / 120);
		expect(high).toBe(1234.52);
	});

	it('of another operation than the one open runs nothing', async () => {
		const { a, runs } = await opened();
		const before = runs.length;
		await a.spanOnReading({ ...band, op: 'project.set_truncation' }, 1, 2);
		expect(runs.length).toBe(before);
		expect(a.currentValues).toMatchObject({ low: 0, high: 0 });
	});
});

describe('a span of another operation dragged on a reading', () => {
	// Brandon, 2026-11-29: a limit the plot shows is set by dragging it on the plot. The Shocks
	// reading draws each window as a span that Shock Window moves.
	const shocks = {
		id: 'project.shocks',
		title: 'Shocks',
		workspace: 'shock',
		modules: ['shock'],
		outputs: ['spectrum', 'waterfall', 'reading'],
		params: [geometry]
	} as unknown as OperationDescriptor;
	const window2 = { op: 'project.set_shock', params: { history: 'G', shock: 2, record: 1 }, low: 'start', high: 'stop' };

	async function shown() {
		const made = make();
		made.app.catalog = { operations: [addBlock, editSolid, shocks] } as never;
		await made.a.perform({ ...row(shocks), live: true, shows: true } as ActionRow, column);
		return made;
	}

	it('runs the operation the span names, with its params and the edges let go', async () => {
		const { a, runs } = await shown();
		expect(a.reading?.title).toBe('Shocks');
		const before = runs.length;
		await a.spanOnReading(window2, 2.5, 2.9);
		expect(runs.length).toBe(before + 1);
		expect(runs.at(-1)).toEqual({ op: 'project.set_shock', params: { history: 'G', shock: 2, record: 1, start: 2.5, stop: 2.9 } });
		// the views answered take the reading's place, under the reading's own title
		expect(a.reading?.title).toBe('Shocks');
		expect(said(a)).toBe('REAL');
		expect(a.runError).toBeNull();
	});

	it('refused, says why and draws the span back where it was', async () => {
		const { a, answers } = await shown();
		const before = a.reading!.views[0];
		answers.refuse = 'the events are settled';
		await a.spanOnReading(window2, 2.5, 2.9);
		expect(a.runError).toBe('the events are settled');
		expect(a.reading!.views[0]).not.toBe(before);
		expect(a.reading!.views[0]).toEqual(before);
	});

	it('runs nothing where no reading is drawn', async () => {
		const { a, runs } = await shown();
		a.endReading();
		const before = runs.length;
		await a.spanOnReading(window2, 2.5, 2.9);
		expect(runs.length).toBe(before);
	});
});

describe('a form with a Preview button', () => {
	// Brandon, 2026-11-11: a Mesh tickbox meant "the preview until ticked"; Apply should mean do it.
	const meshSolids = {
		id: 'project.mesh_solids',
		title: 'Mesh Solids',
		workspace: 'geometry',
		modules: ['geometry'],
		commits: 'keep',
		outputs: ['reading'],
		params: [geometry, { name: 'size', label: 'Size', type: 'number', default: 0.01 }, { name: 'keep', label: 'Mesh', type: 'boolean', default: false }]
	} as unknown as OperationDescriptor;

	function withMesh() {
		const made = make();
		made.app.catalog = { operations: [addBlock, editSolid, meshSolids] } as never;
		return made;
	}

	it('does not ask the go-ahead param', async () => {
		const { a } = withMesh();
		await a.perform(row(meshSolids), column);
		expect(a.formParams.map((p) => p.name)).toEqual(['size']);
	});

	it('Preview sends it false and Apply sends it true', async () => {
		const { a, runs } = withMesh();
		await a.perform(row(meshSolids), column);
		await a.run(true);
		expect(runs.at(-1)?.params?.keep).toBe(false);
		expect(a.reading?.title).toBe('Mesh Solids, preview');
		await a.run();
		expect(runs.at(-1)?.params?.keep).toBe(true);
		expect(runs.at(-1)?.preview).toBeUndefined();
	});

	it('opens on its preview when it is opens_previewed, and not otherwise', async () => {
		const fitSensors = { ...meshSolids, id: 'project.create_sensors', title: 'Fit Sensors', opens_previewed: true, params: [geometry, { name: 'keep', label: 'Create', type: 'boolean', default: false }] } as unknown as OperationDescriptor;
		const { a, runs, app } = withMesh();
		app.catalog = { operations: [addBlock, meshSolids, fitSensors] } as never;
		await a.perform(row(fitSensors), column);
		expect(a.formOpen).toBe(true);
		expect(runs.map((r) => [r.op, r.params?.keep])).toEqual([['project.create_sensors', false]]);
		expect(a.reading?.title).toBe('Fit Sensors, preview');
		// it asks nothing, so there is nothing a Preview button would draw differently
		expect(a.previewButton).toBe(false);
		a.closeForm();
		await a.perform(row(meshSolids), column);
		expect(runs.length).toBe(1);
		expect(a.previewButton).toBe(true);
		a.closeForm();
		// one that opens on its preview and has a setting has the button, to draw it again
		const inferGeometry = { ...fitSensors, id: 'project.geometry_from_motion', title: 'Infer Geometry', params: [...fitSensors.params, { name: 'mirror', label: 'The other mirror image', type: 'boolean', default: false }] } as unknown as OperationDescriptor;
		app.catalog = { operations: [addBlock, meshSolids, fitSensors, inferGeometry] } as never;
		await a.perform(row(inferGeometry), column);
		expect(a.formParams.map((p) => p.name)).toEqual(['mirror']);
		expect(a.previewButton).toBe(true);
		a.closeForm();
	});

	it('Preview does nothing on a form without one', async () => {
		const { a, runs } = withMesh();
		await a.perform(row(addBlock), column);
		const before = runs.length;
		await a.run(true);
		expect(runs.length).toBe(before);
	});
});

describe('a long operation', () => {
	// Brandon, 2026-11-11: a solve that takes a while shows how far it has got and can be stopped
	const solve = {
		id: 'project.solve_modes',
		title: 'Solve Modes',
		workspace: 'geometry',
		modules: ['geometry'],
		outputs: ['reading'],
		params: [geometry, { name: 'num_modes', label: 'Modes', type: 'integer', default: 20 }]
	} as unknown as OperationDescriptor;

	function slowly() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const sent: string[] = [];
		let finish: (value: unknown) => void = () => {};
		const request = vi.fn((method: string) => {
			sent.push(method);
			if (method === 'op.run') return new Promise((resolve) => (finish = resolve));
			if (method === 'op.cancel') return Promise.resolve({ op: solve.id });
			if (method === 'project.actions') return Promise.resolve({ table: { columns: [{ kinds: ['geometry'], current: true, rows: [] }] } });
			return Promise.resolve({});
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		const handlers = (app.analysis as unknown as { handlers: Map<string, Set<(data: unknown) => void>> }).handlers;
		const emit = (data: unknown) => handlers.get('op.progress')?.forEach((h) => h(data));
		app.catalog = { operations: [solve] } as never;
		app.project.summary = summary;
		return { a: app.analyze, sent, emit, finish: () => finish({ views: [{ view: 'reading', title: 'done', rows: [] }] }) };
	}

	it('follows its progress while it runs and forgets it after', async () => {
		const { a, emit, finish } = slowly();
		await a.perform(row(solve), column);
		const running = a.run();
		await Promise.resolve();
		emit({ op: solve.id, done: 0, total: -1 });
		expect(a.opProgress).toEqual({ done: 0, total: -1 });
		emit({ op: 'project.other', done: 5, total: 10 });
		expect(a.opProgress, 'another operation\'s progress is not ours').toEqual({ done: 0, total: -1 });
		emit({ op: solve.id, done: 3, total: 10 });
		expect(a.opProgress).toEqual({ done: 3, total: 10 });
		finish();
		await running;
		expect(a.opProgress).toBeNull();
	});

	it('Cancel asks the service once, and only while it runs', async () => {
		const { a, sent, finish } = slowly();
		await a.perform(row(solve), column);
		await a.cancel();
		expect(sent).not.toContain('op.cancel');
		const running = a.run();
		await Promise.resolve();
		await a.cancel();
		await a.cancel();
		expect(sent.filter((m) => m === 'op.cancel')).toHaveLength(1);
		expect(a.cancelling).toBe(true);
		finish();
		await running;
		expect(a.cancelling).toBe(false);
	});
});

describe('a value typed into an open form', () => {
	// Brandon, 2026-11-11: a mesh size typed, then Preview, then Apply meshed at the detected size
	const mesh = {
		id: 'project.mesh_solids',
		title: 'Mesh',
		workspace: 'geometry',
		modules: ['geometry'],
		outputs: ['reading'],
		commits: 'keep',
		params: [geometry, { name: 'size', label: 'Element size', type: 'number', default: 0 }, { name: 'apart', label: 'Apart', type: 'boolean', default: false }, { name: 'keep', label: 'Mesh', type: 'boolean', default: false }]
	} as unknown as OperationDescriptor;

	function meshing() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const runs: Sent[] = [];
		const detected = { size: '0.01' };
		const request = vi.fn(async (method: string, params: Sent) => {
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: 'r', rows: [] }], project: summary };
			}
			if (method === 'project.actions') {
				const rows = [{ id: mesh.id, verb: 'Mesh', kind: 'run', ready: true, fill: { geometry: 'G', size: detected.size } }];
				return { table: { columns: [{ kinds: ['geometry'], current: true, rows }] } };
			}
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [mesh] } as never;
		app.project.summary = summary;
		return { a: app.analyze, runs, detected };
	}

	const opened = (detected: { size: string }) =>
		({ id: mesh.id, verb: 'Mesh', kind: 'run', ready: true, fill: { geometry: 'G', size: detected.size } }) as unknown as ActionRow;

	it('stays through a Preview and the reload after it, and is what Apply sends', async () => {
		const { a, runs, detected } = meshing();
		await a.perform(opened(detected), column);
		expect(a.formOpen).toBe(true);
		expect(a.currentValues.size).toBe(0.01);
		a.values = { ...a.values, [mesh.id]: { ...a.currentValues, size: 0.005 } };
		await a.run(true);
		await a.loadActions();
		expect(a.currentValues.size, 'the detected size must not come back over the typed one').toBe(0.005);
		await a.run();
		expect(runs.map((r) => [r.params?.size, r.params?.keep])).toEqual([[0.005, false], [0.005, true]]);
	});

	it('follows the selection when what it would be filled with changes', async () => {
		const { a, detected } = meshing();
		await a.perform(opened(detected), column);
		a.values = { ...a.values, [mesh.id]: { ...a.currentValues, size: 0.005 } };
		detected.size = '0.02';
		await a.loadActions();
		expect(a.currentValues.size).toBe(0.02);
	});
});

describe('the Averaging form, another history picked', () => {
	// Brandon, 2026-11-29: a frame typed for one history stayed on the form for the next
	const averaging = {
		id: 'project.set_averaging',
		title: 'Averaging',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['reading'],
		params: [
			{ name: 'source', label: 'Time history', type: 'enum', options_from: 'objects:time_history' },
			{ name: 'frame_length', label: 'Frame', type: 'integer', default: 4096 },
			{ name: 'frames', label: 'Frames', type: 'integer', default: 1 }
		]
	} as unknown as OperationDescriptor;
	const histories = { ...summary, objects: [{ name: 'X', kind: 'time_history' }, { name: 'Y', kind: 'time_history' }] } as never;

	it('shows the frames of the history now picked, every field it fills', async () => {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		// each history's frames as its spectra would be computed: both detected at 1024
		const fills: Record<string, Record<string, string>> = { X: { source: 'X', frame_length: '1024', frames: '34' }, Y: { source: 'Y', frame_length: '1024', frames: '25' } };
		let picked = 'X';
		const request = vi.fn(async (method: string) => {
			if (method === 'project.actions') {
				const rows = [{ id: averaging.id, verb: 'Averaging', kind: 'run', ready: true, live: true, fill: { ...fills[picked] } }];
				return { table: { columns: [{ kinds: ['time_history'], current: true, rows }] } };
			}
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [averaging] } as never;
		app.project.summary = histories;
		const a = app.analyze;
		await a.perform({ id: averaging.id, verb: 'Averaging', kind: 'run', ready: true, live: true, fill: { ...fills.X } } as unknown as ActionRow, column);
		expect(a.currentValues.frame_length).toBe(1024);
		// a frame typed for X, which the form stores on X alone
		a.values = { ...a.values, [averaging.id]: { ...a.currentValues, frame_length: 512 } };
		picked = 'Y';
		await a.loadActions();
		expect(a.currentValues.source).toBe('Y');
		expect(a.currentValues.frame_length, "X's typed frame must not stay on Y's form").toBe(1024);
		expect(a.currentValues.frames).toBe(25);
	});
});

describe('Defaults on an open form', () => {
	// three histories picked, Infer Geometry opened, Defaults, Preview: the preview read the
	// project's first history while the stage still named the three picked
	const history = { name: 'source', label: 'Time history', type: 'enum', options_from: 'objects:time_history' };
	const infer = {
		id: 'project.geometry_from_motion',
		title: 'Infer Geometry',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['reading'],
		commits: 'keep',
		params: [
			history,
			{ name: 'more', label: 'More', type: 'string', default: '' },
			{ name: 'low', label: 'From', type: 'number', default: 0 },
			{ name: 'keep', label: 'Keep', type: 'boolean', default: false }
		]
	} as unknown as OperationDescriptor;
	const filter = {
		id: 'project.set_filter',
		title: 'Filter',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['reading'],
		params: [history, { name: 'records', label: 'Records', type: 'string', default: '' }, { name: 'low', label: 'From', type: 'number', default: 1 }]
	} as unknown as OperationDescriptor;
	const wavelet = {
		id: 'project.wavelet',
		title: 'Wavelet',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['reading'],
		params: [{ ...history, name: 'history' }, { name: 'record', label: 'Record', type: 'integer', default: 1, min: 1 }, { name: 'per_octave', label: 'Per octave', type: 'integer', default: 12 }]
	} as unknown as OperationDescriptor;
	const write = {
		id: 'project.export_object',
		title: 'Export',
		workspace: 'signals',
		modules: ['signals'],
		outputs: [],
		params: [
			{ name: 'object', label: 'Object', type: 'enum', options_from: 'objects:time_history' },
			{ name: 'format', label: 'Format', type: 'enum', default: 'unv', options: ['unv', 'csv', 'mat'].map((value) => ({ value, label: value })) },
			{ name: 'path', label: 'File', type: 'string', default: 'out' }
		]
	} as unknown as OperationDescriptor;
	const histories = { ...summary, objects: ['Run', 'Table X', 'Table Y', 'Table Z'].map((name) => ({ name, kind: 'time_history', records: 3, groups: [], verbs: [] })) } as unknown as ProjectSummary;

	function picked() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const runs: Sent[] = [];
		const request = vi.fn(async (method: string, params: Sent) => {
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: 'r', rows: [] }] };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: ['time_history'], current: true, rows: [] }] } };
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		app.catalog = { operations: [infer, filter, wavelet, write] } as never;
		app.project.summary = histories;
		return { a: app.analyze, runs };
	}
	const opened = (op: OperationDescriptor, more: Partial<ActionRow>) => ({ id: op.id, verb: op.title, kind: 'run', ready: true, ...more }) as unknown as ActionRow;

	it('leaves the form on the several objects picked, and Preview reads them', async () => {
		const { a, runs } = picked();
		await a.perform(opened(infer, { fill: { source: 'Table X', more: 'Table Y\nTable Z' }, omit: ['source', 'more'] }), column);
		a.values = { ...a.values, [infer.id]: { ...a.currentValues, low: 40 } };
		a.resetParams();
		expect(a.currentValues).toEqual({ source: 'Table X', more: 'Table Y\nTable Z', low: 0, keep: false });
		await a.run(true);
		expect(runs.at(-1)?.params).toMatchObject({ source: 'Table X', more: 'Table Y\nTable Z', low: 0 });
	});

	it('leaves the form on one object that is not the first of its kind, and on the records picked under it', async () => {
		const { a } = picked();
		// the row fills the edge too, which the form asks: that field goes back to the operation's default
		await a.perform(opened(filter, { fill: { source: 'Table Y', records: '2-3', low: '10' }, omit: ['records'] }), column);
		expect(a.currentValues).toEqual({ source: 'Table Y', records: '2-3', low: 10 });
		a.resetParams();
		expect(a.currentValues).toEqual({ source: 'Table Y', records: '2-3', low: 1 });
	});

	it('holds a record its row offers by name, where the default is not one picked', async () => {
		const { a } = picked();
		const labels = { record: { '2': '2Z+', '3': '3Z+' } };
		await a.perform(opened(wavelet, { fill: { history: 'Table Z', record: '3' }, labels }), column);
		a.values = { ...a.values, [wavelet.id]: { ...a.currentValues, per_octave: 24 } };
		a.resetParams();
		expect(a.currentValues).toEqual({ history: 'Table Z', record: 3, per_octave: 12 });
		// with nothing filled for it, the first record offered
		await a.perform(opened(wavelet, { fill: { history: 'Table Z' }, labels }), column);
		a.resetParams();
		expect(a.currentValues.record).toBe(2);
	});

	it('holds a format the object can be written in', async () => {
		const { a } = picked();
		const formats = [{ value: 'csv', label: 'CSV', suffix: '.csv' }];
		await a.perform(opened(write, { fill: { object: 'Table Y' }, formats }), column);
		expect(a.formOpen).toBe(true);
		a.resetParams();
		expect(a.currentValues).toEqual({ object: 'Table Y', format: 'csv', path: 'out' });
	});

	it('resets every field of a form no row opened', () => {
		const { a } = picked();
		a.selectOp(filter.id);
		a.values = { ...a.values, [filter.id]: { source: 'Table Y', records: '2', low: 10 } };
		a.resetParams();
		expect(a.currentValues).toEqual({ source: 'Run', records: '', low: 1 });
	});
});

describe('a reading drawn as its form opens', () => {
	// Brandon, 2026-11-22: Wavelet drawn at once and again after each change, with no Apply, and a
	// choice of record when the history is picked whole or several of its records are
	const wavelet = {
		id: 'project.wavelet',
		title: 'Wavelet',
		workspace: 'geometry',
		modules: ['geometry'],
		outputs: ['waterfall', 'matrix', 'spectrum', 'reading'],
		params: [
			{ name: 'history', label: 'Time history', type: 'enum', options_from: 'objects:time_history' },
			{ name: 'record', label: 'Record', type: 'integer', default: 1, min: 1 },
			{ name: 'per_octave', label: 'Per octave', type: 'integer', default: 12, min: 1 }
		]
	} as unknown as OperationDescriptor;

	function reading() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const runs: Sent[] = [];
		const offer: { fill: Record<string, string>; labels: Record<string, string> } = { fill: { history: 'T' }, labels: { '1': '1Z+', '2': '2Z+', '3': '3Z+' } };
		const opened = () => ({ id: wavelet.id, verb: 'Wavelet', kind: 'run', ready: true, live: true, shows: true, fill: { ...offer.fill }, labels: { record: { ...offer.labels } } }) as unknown as ActionRow;
		const held = { ...summary, objects: [...summary.objects, { name: 'T', kind: 'time_history', records: 3, groups: [], verbs: [] }] } as unknown as ProjectSummary;
		const request = vi.fn(async (method: string, params: Sent) => {
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: `record ${params.params?.record}`, rows: [] }], project: held };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: ['time_history'], current: true, rows: [opened()] }] } };
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [wavelet] } as never;
		app.project.summary = held;
		return { a: app.analyze, runs, offer, opened };
	}
	const records = (runs: Sent[]) => runs.map((r) => r.params?.record);

	it('is drawn as the form opens, with no Apply to press', async () => {
		const { a, runs, opened } = reading();
		await a.perform(opened(), column);
		expect(a.formOpen).toBe(true);
		expect(records(runs)).toEqual([1]);
		expect(said(a)).toBe('record 1');
	});

	it('asks the record by the names its row gives, valued as the record is typed', async () => {
		const { a, opened } = reading();
		await a.perform(opened(), column);
		const record = a.formParams.find((p) => p.name === 'record');
		expect(record?.type).toBe('enum');
		expect(record?.options).toEqual([
			{ value: 1, label: '1Z+' },
			{ value: 2, label: '2Z+' },
			{ value: 3, label: '3Z+' }
		]);
	});

	it('is drawn again when a change of picks fills it differently, and not when nothing changed', async () => {
		const { a, runs, offer, opened } = reading();
		await a.perform(opened(), column);
		await a.loadActions();
		expect(records(runs), 'the same picks run nothing again').toEqual([1]);
		offer.fill = { history: 'T', record: '3' };
		offer.labels = { '3': '3Z+', '2': '2Z+' };
		await a.loadActions();
		await vi.waitFor(() => expect(records(runs)).toEqual([1, 3]));
		expect(said(a)).toBe('record 3');
	});

	it('gives way to a record still offered when the one it holds is no longer picked', async () => {
		const { a, opened, offer } = reading();
		await a.perform(opened(), column);
		a.values = { ...a.values, [wavelet.id]: { ...a.currentValues, record: 2 } };
		offer.labels = { '1': '1Z+', '3': '3Z+' };
		await a.loadActions();
		expect(a.currentValues.record).toBe(1);
	});

	it('keeps the reading when the 3D/2D toggle is set', async () => {
		const { a, opened } = reading();
		await a.perform(opened(), column);
		a.setPref('flat', !a.prefs.flat);
		expect(said(a)).toBe('record 1');
		a.setPref('flat', !a.prefs.flat);
		expect(said(a)).toBe('record 1');
	});
});

describe('a form that opens with its object', () => {
	// Brandon, 2026-12-06: the views open straight away with the results, and the settings behind
	// them sit in the action pane to be changed, with no click to reach them (a comparison's Scores)
	const scores = {
		id: 'project.set_time_comparison_window',
		title: 'Scores',
		workspace: 'transient',
		modules: ['transient'],
		outputs: ['shape3d', 'reading'],
		params: [
			{ name: 'source', label: 'Comparison', type: 'enum', options_from: 'objects:time_comparison' },
			{ name: 'start', label: 'Start', type: 'number', default: 0 },
			{ name: 'stop', label: 'Stop', type: 'number', default: 1 }
		]
	} as unknown as OperationDescriptor;

	function picked(opens: boolean) {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		app.workspace = 'transient';
		const runs: Sent[] = [];
		const row = { id: scores.id, verb: 'Scores', kind: 'run', ready: true, modules: ['transient'], live: true, shows: true, ...(opens ? { opens: true } : {}), fill: { source: 'C', start: '0', stop: '0.5' } } as unknown as ActionRow;
		const held = { ...summary, objects: [...summary.objects, { name: 'C', kind: 'time_comparison', records: 3, groups: [], verbs: [] }] } as unknown as ProjectSummary;
		const request = vi.fn(async (method: string, params: Sent) => {
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: 'scores', rows: [] }], project: held };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: ['time_comparison'], current: true, rows: [row] }] } };
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [scores] } as never;
		app.project.summary = held;
		app.project.selection = { objects: ['C'], records: {}, part: null, anchor: 'C' };
		return { app, a: app.analyze, runs };
	}

	it('opens its form as its object is picked, and draws with what it holds', async () => {
		const { a, runs } = picked(true);
		await a.loadActions();
		await vi.waitFor(() => expect(a.formOpen).toBe(true));
		expect(a.opId).toBe(scores.id);
		await vi.waitFor(() => expect(runs.map((r) => r.params?.stop)).toEqual([0.5]));
	});

	it('opens nothing for a row that does not say so', async () => {
		const { a, runs } = picked(false);
		await a.loadActions();
		expect(a.formOpen).toBe(false);
		expect(runs).toEqual([]);
	});

	it('stays closed after Back until another selection is picked', async () => {
		const { app, a } = picked(true);
		await a.loadActions();
		await vi.waitFor(() => expect(a.formOpen).toBe(true));
		a.closeForm();
		app.project.selection = { objects: ['C'], records: { C: [1] }, part: null, anchor: 'C' };
		await a.loadActions();
		expect(a.formOpen, 'a station picked under it does not undo Back').toBe(false);
		app.project.selection = { objects: [], records: {}, part: null, anchor: null } as never;
		await a.loadActions();
		app.project.selection = { objects: ['C'], records: {}, part: null, anchor: 'C' };
		await a.loadActions();
		await vi.waitFor(() => expect(a.formOpen).toBe(true));
	});

	it('opens nothing in a module that does not offer it', async () => {
		const { app, a } = picked(true);
		app.workspace = 'report';
		await a.loadActions();
		expect(a.formOpen).toBe(false);
	});
});

describe('the action pane, another object picked', () => {
	// Mode Indicators opened on FRFs and a shape set kept its settings in the action pane after
	// other objects were picked, so the pane no longer showed what they can take
	const indicator = {
		id: 'project.mode_indicator',
		title: 'Mode Indicator',
		workspace: 'modal',
		modules: ['modal'],
		outputs: ['spectrum', 'reading'],
		params: [
			{ name: 'frf', label: 'FRFs', type: 'enum', options_from: 'objects:frf' },
			{ name: 'shapes', label: 'Shapes', type: 'enum', options_from: 'objects:shape_set' },
			{ name: 'kind', label: 'Indicator', type: 'enum', default: 'cmif', options: [{ value: 'cmif', label: 'CMIF' }] }
		]
	} as unknown as OperationDescriptor;
	const scores = {
		id: 'project.set_time_comparison_window',
		title: 'Scores',
		workspace: 'modal',
		modules: ['modal'],
		outputs: ['reading'],
		params: [
			{ name: 'source', label: 'Comparison', type: 'enum', options_from: 'objects:time_comparison' },
			{ name: 'stop', label: 'Stop', type: 'number', default: 1 }
		]
	} as unknown as OperationDescriptor;
	const kinds: Record<string, string> = { F: 'frf', F2: 'frf', S: 'shape_set', C: 'time_comparison', C2: 'time_comparison' };
	const order = Object.keys(kinds);

	function modal() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		app.workspace = 'modal';
		const runs: Sent[] = [];
		// the indicator is offered on any FRFs picked with a shape set, as the service offers it, so
		// a form that followed the selection would stay open on the next FRFs picked
		const offered = (): ActionRow[] => {
			const picked = app.project.selection.objects;
			const frf = picked.find((n) => kinds[n] === 'frf');
			const shapes = picked.find((n) => kinds[n] === 'shape_set');
			const comparison = picked.find((n) => kinds[n] === 'time_comparison');
			const rows: ActionRow[] = [];
			if (frf && shapes) rows.push({ id: indicator.id, verb: 'Mode Indicator', kind: 'run', ready: true, live: true, shows: true, fill: { frf, shapes } } as unknown as ActionRow);
			if (comparison) rows.push({ id: scores.id, verb: 'Scores', kind: 'run', ready: true, modules: ['modal'], live: true, shows: true, opens: true, fill: { source: comparison, stop: '0.5' } } as unknown as ActionRow);
			return rows;
		};
		const request = vi.fn(async (method: string, params: Sent) => {
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: `${params.op} ${JSON.stringify(params.params)}`, rows: [] }] };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: [], current: true, rows: offered() }] } };
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [indicator, scores] } as never;
		app.project.summary = { ...summary, objects: order.map((name) => ({ name, kind: kinds[name], records: 4, groups: [], verbs: [] })) } as unknown as ProjectSummary;
		const pick = async (objects: string[], records: Record<string, number[]> = {}) => {
			app.project.selection = { objects, records, part: null, anchor: objects[0] ?? null };
			await a.showSelection();
		};
		const a = app.analyze;
		return { app, a, runs, offered, pick };
	}

	async function opened() {
		const m = modal();
		await m.pick(['F', 'S']);
		const row = m.offered()[0];
		await m.a.perform(row, { ...column, rows: [row] } as ActionColumn);
		expect(m.a.formOpen).toBe(true);
		expect(m.a.opId).toBe(indicator.id);
		expect(m.a.readingId).toBe(indicator.id);
		return m;
	}

	it('returns to the table when other objects are picked, though they could take the same action', async () => {
		const { a, pick } = await opened();
		await pick(['F2', 'S']);
		expect(a.formOpen, 'the indicator form must not follow onto other FRFs').toBe(false);
		expect(a.formRow).toBeNull();
		expect(a.reading).toBeNull();
		expect(a.actions?.table.columns[0].rows.map((r) => r.id)).toEqual([indicator.id]);
	});

	it('returns to the table when an object is added to the picks or one is left out', async () => {
		const added = await opened();
		await added.pick(['F', 'S', 'F2']);
		expect(added.a.formOpen).toBe(false);
		const dropped = await opened();
		await dropped.pick(['S']);
		expect(dropped.a.formOpen).toBe(false);
	});

	it('returns to the table as other objects are picked, before the service says what they can take', async () => {
		const { app, a } = await opened();
		// what the service answers, slow or refused, does not hold the pane on the form
		const stub = app.analysis as unknown as { request: (method: string, params: Sent) => Promise<unknown> };
		const answer = stub.request;
		stub.request = async (method, params) => (method === 'project.actions' ? Promise.reject(new RequestError('timeout', 'no answer', method)) : answer(method, params));
		app.project.clickObject('F2', order);
		expect(a.formOpen, 'the form must close as the pick is made').toBe(false);
		await vi.waitFor(() => expect(a.actions).toBeNull());
		expect(a.formOpen).toBe(false);
	});

	it('stays on the action while records under the same objects are picked, in any order', async () => {
		const { a, pick } = await opened();
		await pick(['F', 'S'], { S: [1, 2] });
		expect(a.formOpen).toBe(true);
		await pick(['S', 'F'], { F: [0] });
		expect(a.formOpen).toBe(true);
		expect(a.opId).toBe(indicator.id);
	});

	it('keeps open a form whose own act picked objects into the selection as it opened', async () => {
		const { app, a, offered } = modal();
		app.project.selection = { objects: ['S'], records: {}, part: null, anchor: 'S' };
		const reciprocal = { id: indicator.id, verb: 'Mode Indicator', kind: 'run', ready: true, live: true, shows: true, fill: { frf: 'F', shapes: 'S' }, picks: { F: [1, 3] } } as unknown as ActionRow;
		await a.perform(reciprocal, { ...column, rows: [reciprocal] } as ActionColumn);
		expect(app.project.selection.objects).toEqual(['S', 'F']);
		await a.showSelection();
		expect(offered().map((r) => r.id)).toEqual([indicator.id]);
		expect(a.formOpen, 'the objects its act picked are the ones it opened on').toBe(true);
	});

	it('opens the settings of the object now picked where its row opens with it', async () => {
		const { a, pick, runs } = modal();
		await pick(['C']);
		await vi.waitFor(() => expect(a.formOpen).toBe(true));
		expect(a.formRow?.fill?.source).toBe('C');
		await pick(['C2']);
		await vi.waitFor(() => expect(a.formRow?.fill?.source).toBe('C2'));
		expect(a.formOpen).toBe(true);
		expect(a.currentValues.source).toBe('C2');
		await vi.waitFor(() => expect(runs.map((r) => r.params?.source)).toEqual(['C', 'C2']));
	});

	it('closes a tool opened from the command palette when other objects are picked', async () => {
		const { a, pick } = modal();
		await pick(['F', 'S']);
		a.selectOp(indicator.id);
		a.openForm();
		await pick(['F', 'S'], { F: [2] });
		expect(a.formOpen).toBe(true);
		await pick(['F2', 'S']);
		expect(a.formOpen).toBe(false);
	});
});

describe('a finished run opened in Analysis', () => {
	const runObjects = ['Channel Table', 'inputs', 'drives', 'Specification', 'Run Record'].map((name) => ({ name, kind: 'time_history', records: 1, groups: ['run'], verbs: [] }));
	function runApp(start: ProjectSummary | null) {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const sent: [string, Record<string, unknown>][] = [];
		const answers = { refuse: '' };
		const request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			if (method === 'project.open' || method === 'project.import') {
				sent.push([method, params]);
				if (answers.refuse) throw new RequestError('refused', answers.refuse, method);
				const before = method === 'project.import' ? (app.project.summary?.objects ?? []) : [];
				return { added: runObjects.map((o) => o.name), project: { ...summary, title: 'run', file: null, objects: [...before, ...runObjects] } };
			}
			if (method === 'project.actions') return { table: { columns: [] } };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		app.project.summary = start;
		app.workspace = 'acquire';
		return { app, sent, answers };
	}

	it('opens the folder as the project when the project holds nothing, and shows the analysis', async () => {
		const { app, sent } = runApp({ ...summary, objects: [], active_geometry: null } as unknown as ProjectSummary);
		expect(await app.runOpen.open('/data/20261113-180000_random_r-0001')).toBe(true);
		expect(sent).toEqual([['project.open', { path: '/data/20261113-180000_random_r-0001' }]]);
		expect(app.workspace).toBe('signals');
		expect(app.project.selection.objects).toEqual(runObjects.map((o) => o.name));
		expect(app.project.busy).toBeNull();
	});

	it('imports it into a project that holds objects, keeping them', async () => {
		const { app, sent } = runApp(summary);
		expect(await app.runOpen.open('/data/run')).toBe(true);
		expect(sent.map(([m]) => m)).toEqual(['project.import']);
		expect(app.project.summary?.objects.map((o) => o.name)).toEqual(['G', 'H', ...runObjects.map((o) => o.name)]);
		expect(app.project.selection.objects).toEqual(runObjects.map((o) => o.name));
		expect(app.workspace).toBe('signals');
	});

	it('stays on the run screen and says why when the analysis service refuses', async () => {
		const { app, answers } = runApp(summary);
		answers.refuse = 'The folder has no run.json.';
		expect(await app.runOpen.open('/data/run')).toBe(false);
		expect(app.workspace).toBe('acquire');
		expect(app.runOpen.status).toBe('refused');
		expect(app.runOpen.refusal?.message).toBe('The folder has no run.json.');
		expect(app.project.busy).toBeNull();
	});
});

describe('deleting parts', () => {
	it('says "all of" an object whose every part is picked, which deletes the object', () => {
		const { app } = make();
		app.project.children = {
			Run: { kind: 'grid', rows: [], columns: [], cells: [[0, 1], [2, -1]], icons: [], undefined: [] },
			Modes: { kind: 'modes', modes: [{ index: 0, frequency: 10, damping: 0.01, description: '' }] }
		} as never;
		expect(app.project.partsSaid({ Run: [0, 2] })).toBe('2 of Run');
		expect(app.project.partsSaid({ Run: [0, 1, 2], Modes: [0] })).toBe('all of Run, all of Modes');
		expect(app.project.partsSaid({ Closed: [0] }), 'an object not open is counted as picked').toBe('1 of Closed');
	});
});

describe('the fit cursor dragged', () => {
	it('sends where it is quietly, with no busy line under the hand, and a button press still says so', async () => {
		// the pending mode follows the cursor as it is dragged (Brandon, 2026-11-14)
		const { app } = make();
		const seen: (string | null)[] = [];
		let release!: () => void;
		(app.analysis as unknown as { request: unknown }).request = vi.fn(
			(method: string) =>
				new Promise((resolve) => {
					release = () => resolve({ fit: { method } });
				})
		);
		const quiet = app.fit.move(440, true);
		seen.push(app.fit.busy);
		release();
		expect(await quiet).toBe(true);
		const pressed = app.fit.fit();
		seen.push(app.fit.busy);
		release();
		await pressed;
		expect(seen).toEqual([null, 'Fitting the mode']);
		expect(app.fit.busy).toBeNull();
	});
});

describe('the force of a modal FRF response moved', () => {
	// each force's stage comes back at its own strongest line unless a line is asked for
	const strongest: Record<string, number> = { '101Z+': 120, '505Z+': 310 };
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());
	function driven() {
		const made = make();
		const asked: { drive: string | null; line: number | null }[] = [];
		(made.app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: { prefs?: { drive: string | null; line: number | null } }) => {
			if (method !== 'project.show') return { table: { columns: [] } };
			const prefs = params.prefs!;
			asked.push({ drive: prefs.drive, line: prefs.line });
			const frequency_hz = prefs.line ?? strongest[prefs.drive ?? '101Z+'];
			return { title: 'shown', note: '', views: [{ view: 'shape3d', cursor: 'frequency', modes: [{ frequency_hz }] }] };
		});
		made.app.project.selection = { objects: ['Modal FRFs', 'Two', 'Plate'], records: {} } as never;
		return { ...made, asked };
	}

	it('keeps the line shown when the cursor was never moved', async () => {
		const { a, asked } = driven();
		a.setPref('drive', null);
		await a.showSelection();
		a.setPref('drive', '505Z+');
		await rest();
		expect(asked.at(-1)).toEqual({ drive: '505Z+', line: 120 });
		a.setPref('drive', '101Z+');
		await rest();
		expect(asked.at(-1)).toEqual({ drive: '101Z+', line: 120 });
	});

	it('keeps the line the cursor was put on', async () => {
		const { a, asked } = driven();
		await a.showSelection();
		a.moveLine(0);
		await rest();
		a.setPref('drive', '505Z+');
		await rest();
		expect(asked.at(-1)).toEqual({ drive: '505Z+', line: 0 });
	});

	it('draws the frequency line where it was put, at once, and asks for the stage there once it rests', async () => {
		const { a, asked } = driven();
		await a.showSelection();
		expect(a.stageLine).toBe(120);
		a.moveLine(30);
		expect(a.stageLine).toBe(30);
		expect(asked.at(-1)?.line).not.toBe(30);
		await rest();
		expect(asked.at(-1)?.line).toBe(30);
		expect(a.stageLine).toBe(30);
	});

	it('starts a fresh selection at its strongest line again', async () => {
		const { app, a, asked } = driven();
		a.setPref('drive', null);
		await a.showSelection();
		a.setPref('drive', '505Z+');
		await rest();
		app.project.selection = { objects: ['Plate'], records: {} } as never;
		await a.showSelection();
		app.project.selection = { objects: ['Modal FRFs', 'Two', 'Plate'], records: {} } as never;
		await a.showSelection();
		expect(asked.at(-1)).toEqual({ drive: '505Z+', line: null });
	});
});

describe('a shell with no control service (`?control=none`)', () => {
	// `hertzforge` with no command opens the shell from the Python package, where no control
	// service runs: the workspaces that need one are not offered and nothing connects to it.
	it('offers the analysis and the report alone, and opens the analysis for a control address', () => {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=none'));
		expect(app.config.control).toBe(false);
		expect(app.workspaces.map((w) => w.id)).toEqual(['signals', 'report']);
		app.go('acquire');
		expect(app.workspace).toBe('signals');
		app.go('simulate');
		expect(app.workspace).toBe('signals');
		app.go('report');
		expect(app.workspace).toBe('report');
	});

	it('offers every workspace when a control service is named or assumed', () => {
		for (const search of ['?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1', '']) {
			const app = new AppState(readConfig(search));
			expect(app.config.control).toBe(true);
			expect(app.workspaces.map((w) => w.id)).toEqual(['acquire', 'simulate', 'signals', 'report']);
			app.go('simulate');
			expect(app.workspace).toBe('simulate');
		}
	});
});

describe("a report's Print", () => {
	const g = globalThis as { __TAURI__?: unknown };
	afterEach(() => {
		delete g.__TAURI__;
	});

	// The desktop app's web view does not print; there the saved HTML file is opened in a browser
	// instead, so the app offers no Print and asks the service for no printable page.
	it('is not offered in the desktop app, and asks for nothing there', async () => {
		g.__TAURI__ = { core: { invoke: vi.fn() }, dialog: { open: vi.fn(), save: vi.fn() } };
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=none'));
		const request = vi.spyOn(app.analysis, 'request').mockResolvedValue({ html: '<p>page</p>', owed: [], index: [] } as never);
		app.report.name = 'Random';
		expect(app.report.canPrint).toBe(false);
		await app.report.print();
		expect(request.mock.calls.filter(([method]) => method === 'report.print')).toEqual([]);
	});

	it('is offered in a browser, and prints the page in place', async () => {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=none'));
		const request = vi.spyOn(app.analysis, 'request').mockResolvedValue({ html: '<p>page</p>', owed: [], index: [] } as never);
		app.report.name = 'Random';
		expect(app.report.canPrint).toBe(true);
		await app.report.print();
		const sent = request.mock.calls.filter(([method]) => method === 'report.print');
		expect(sent.map(([, params]) => params)).toEqual([{ name: 'Random' }]);
		expect(app.report.printing).toBe('<p>page</p>');
	});
});

describe('open, import and save in a browser', () => {
	function browser(answer: (method: string, params: Record<string, unknown>) => unknown) {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=none'));
		const sent: [string, Record<string, unknown>][] = [];
		(app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push([method, params]);
			return answer(method, params);
		});
		app.project.summary = { ...summary, title: 'Plate', file: null, modified: false } as never;
		return { app, sent };
	}

	it('opens, imports and saves the paths picked in the dialog the service shows', async () => {
		const { app, sent } = browser((method, params) => {
			if (method === 'files.choose') return { paths: params.purpose === 'import' ? ['/d/a.uff', '/d/b.csv'] : params.purpose === 'save' ? ['/d/Plate.hforge'] : ['/d/run.hforge'] };
			return { project: summary, added: [] };
		});
		// Save As first: the open that follows replaces the project, and its title with it
		await app.project.fileAct('save-as');
		await app.project.fileAct('import');
		await app.project.fileAct('open');
		expect(sent.filter(([m]) => m === 'files.choose').map(([, p]) => p)).toEqual([{ purpose: 'save', name: 'Plate.hforge' }, { purpose: 'import' }, { purpose: 'open' }]);
		expect(sent.filter(([m]) => m !== 'files.choose' && m.startsWith('project.') && m !== 'project.actions').map(([m, p]) => [m, p.path])).toEqual([
			['project.save', '/d/Plate.hforge'],
			['project.import', '/d/a.uff'],
			['project.import', '/d/b.csv'],
			['project.open', '/d/run.hforge']
		]);
		expect(app.project.asking).toBeNull();
	});

	it('does nothing when the dialog is cancelled', async () => {
		const { app, sent } = browser(() => ({ paths: [] }));
		await app.project.fileAct('open');
		expect(sent.map(([m]) => m)).toEqual(['files.choose']);
		expect(app.project.asking).toBeNull();
	});

	it('asks for a typed path where the service shows no dialog, and does not ask it again', async () => {
		const { app, sent } = browser((method) => {
			if (method === 'files.choose') throw new RequestError('refused', 'This service shows no file dialogs; type the path instead.', method);
			return {};
		});
		await app.project.fileAct('import');
		expect(app.project.asking).toBe('import');
		await app.project.fileAct('open');
		expect(app.project.asking).toBe('open');
		expect(sent.filter(([m]) => m === 'files.choose')).toHaveLength(1);
	});
});

describe('a projection, whose distance its row fills in', () => {
	const project = {
		id: 'project.project_onto_basis',
		title: 'Project onto Basis DOFs',
		workspace: 'modal',
		modules: ['modal'],
		outputs: ['shape3d'],
		params: [
			{ name: 'source', label: 'Shape set', type: 'enum', options_from: 'verb:project_onto_basis' },
			{ name: 'onto', label: 'Onto', type: 'enum', options_from: 'objects:shape_set|channel_table|geometry' },
			{ name: 'distance', label: 'Node match tolerance', type: 'number', default: 0, unit: 'm', length: true }
		]
	} as unknown as OperationDescriptor;
	const groups = (defined: boolean) =>
		({
			...summary,
			active_geometry: null,
			objects: [
				{ name: 'Model', kind: 'geometry', records: 0, groups: ['A'], verbs: [], units_defined: defined },
				{ name: 'Modes', kind: 'shape_set', records: 0, groups: ['A'], verbs: ['project_onto_basis'] },
				{ name: 'Test', kind: 'geometry', records: 0, groups: ['B'], verbs: [], units_defined: defined }
			]
		}) as unknown as ProjectSummary;
	const filled = { id: project.id, verb: 'Project', kind: 'run', ready: true, fill: { source: 'Modes', onto: 'Test', distance: '2.5' } } as unknown as ActionRow;

	function projecting(defined = true) {
		const made = make();
		made.app.catalog = { operations: [project] } as never;
		made.app.project.summary = groups(defined);
		made.app.units.length = { unit: 'mm', to_si: 0.001 } as never;
		return made;
	}

	it('opens its form on the distance rather than running at once', async () => {
		const { a, runs } = projecting();
		await a.perform(filled, column);
		expect(a.formOpen).toBe(true);
		expect(runs).toHaveLength(0);
		expect(a.currentValues.distance).toBe(2.5);
		expect(a.formParams.map((p) => p.name)).toEqual(['distance']);
	});

	it('shows the display unit when its geometries have units, and none when they have not', async () => {
		const shown = projecting();
		await shown.a.perform(filled, column);
		expect(shown.a.formParams[0].unit).toBe('mm');
		const own = projecting(false);
		await own.a.perform(filled, column);
		expect(own.a.formParams[0].unit).toBeUndefined();
	});
});

describe('the display system changed', () => {
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());
	// the service draws in the system it was last set to, as the real one does
	function unitsMade() {
		const made = make();
		let system = 'mm-kg-N-s';
		const shows: { line: number | null; projection: boolean }[] = [];
		const runs: Sent[] = [];
		(made.app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: Sent & { name?: string; prefs?: { line: number | null; projection: boolean } }) => {
			if (method === 'units.system') {
				if (params.name) system = params.name;
				return { name: system, systems: ['mm-kg-N-s', 'in-slinch-lbf-s'] };
			}
			if (method === 'project.show') {
				shows.push({ line: params.prefs!.line, projection: params.prefs!.projection });
				return { title: `shown in ${system}`, note: '', views: [] };
			}
			if (method === 'op.run') {
				runs.push(params);
				return { views: [{ view: 'reading', title: `${params.preview ? 'PREVIEW' : 'REAL'} in ${system}`, rows: [] }] };
			}
			return { table: { columns: [] } };
		});
		made.app.project.selection = { objects: ['Test Modes', 'FEM Modes'], records: {} } as never;
		return { ...made, shows, runs };
	}

	it('draws the selection again in the new units, keeping its line, picks and Projection', async () => {
		const { app, a, shows } = unitsMade();
		await app.units.sync();
		await a.showSelection();
		a.setPref('projection', true);
		a.moveLine(12);
		a.pickCell({ row: 1, column: 2 });
		await rest();
		expect(a.shown?.title).toBe('shown in mm-kg-N-s');
		await app.units.choose('in-slinch-lbf-s');
		await rest();
		expect(a.shown?.title).toBe('shown in in-slinch-lbf-s');
		expect(shows.at(-1)).toEqual({ line: 12, projection: true });
		expect(a.picks).toEqual([{ row: 1, column: 2 }]);
	});

	it('keeps a reading that was applied, and draws a preview again', async () => {
		const { app, a, runs } = unitsMade();
		await app.units.sync();
		await a.perform(row(addBlock), column);
		await a.run();
		await app.units.choose('in-slinch-lbf-s');
		await rest();
		expect(said(a)).toBe('REAL in mm-kg-N-s');
		expect(runs.filter((r) => !r.preview).length).toBe(1);
		a.followPreview();
		await rest();
		expect(said(a)).toBe('PREVIEW in in-slinch-lbf-s');
		await app.units.choose('mm-kg-N-s');
		await rest();
		expect(said(a)).toBe('PREVIEW in mm-kg-N-s');
		expect(a.reading?.title).toBe('Add Block, preview');
	});
});

describe("Project's direction, worded by its row", () => {
	const project = {
		id: 'project.project_onto_basis',
		title: 'Project onto Basis DOFs',
		workspace: 'modal',
		modules: ['modal'],
		outputs: ['shape3d'],
		previews: true,
		params: [
			{ name: 'source', label: 'Shape set', type: 'enum', options_from: 'objects:shape_set' },
			{ name: 'onto', label: 'Onto', type: 'enum', options_from: 'objects:shape_set|channel_table|geometry' },
			{ name: 'direction', label: 'Direction', type: 'enum', default: 'named', options: [{ value: 'named', label: 'Shape set onto Onto' }, { value: 'reversed', label: 'Onto onto Shape set' }] }
		]
	} as unknown as OperationDescriptor;
	const sets = {
		...summary,
		objects: [
			{ name: 'Test', kind: 'shape_set', records: 0, groups: [], verbs: [] },
			{ name: 'Model', kind: 'shape_set', records: 0, groups: [], verbs: [] }
		]
	} as unknown as ProjectSummary;
	const labels = { direction: { named: 'Test onto Model (not possible: Test has 2 nodes measured in fewer than three directions)', reversed: 'Model onto Test' } };
	const row = (direction: string) => ({ id: project.id, verb: 'Project', kind: 'run', ready: true, fill: { source: 'Test', onto: 'Model', direction }, labels }) as unknown as ActionRow;

	function directed() {
		const made = make();
		made.app.catalog = { operations: [project] } as never;
		made.app.project.summary = sets;
		return made;
	}

	it('names each way after the two sets, the one that cannot be made with why', async () => {
		const { a } = directed();
		await a.perform(row('reversed'), column);
		const direction = a.formParams.find((p) => p.name === 'direction');
		expect(direction?.options?.map((o) => o.label)).toEqual([labels.direction.named, 'Model onto Test']);
		expect(a.currentValues.direction).toBe('reversed');
		expect(a.errors.direction).toBeUndefined();
	});

	it('offers only the ways its row names', async () => {
		const { a } = directed();
		const one = { ...row('named'), labels: { direction: { named: 'Test at the nodes of Model' } } } as unknown as ActionRow;
		await a.perform(one, column);
		const direction = a.formParams.find((p) => p.name === 'direction');
		expect(direction?.options?.map((o) => [o.value, o.label])).toEqual([['named', 'Test at the nodes of Model']]);
	});

	it('says why when the way chosen is the one that cannot be made', async () => {
		vi.useFakeTimers();
		try {
			const { a, answers } = directed();
			await a.perform(row('reversed'), column);
			answers.refuse = 'Test cannot be projected onto Model: Test has 2 nodes measured in fewer than three directions';
			a.values = { ...a.values, [project.id]: { ...a.currentValues, direction: 'named' } };
			a.followPreview();
			await vi.advanceTimersByTimeAsync(400);
			expect(a.runError).toBe(answers.refuse);
		} finally {
			vi.useRealTimers();
		}
	});

	it('asks which way when its row chose neither, and runs nothing until one is chosen', async () => {
		const { a, runs } = directed();
		await a.perform(row(''), column);
		expect(a.formOpen).toBe(true);
		expect(a.errors.direction).toBe('Choose one of the options.');
		await a.run();
		expect(runs).toHaveLength(0);
	});
});

describe('the quantity a picked object draws', () => {
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());
	it('is asked of the service, and a new launch starts at the largest again', async () => {
		const made = make();
		const asked: (string | null)[] = [];
		(made.app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: { prefs?: { quantity: string | null } }) => {
			if (method !== 'project.show') return { table: { columns: [] } };
			asked.push(params.prefs!.quantity);
			return { title: 'shown', note: '', views: [] };
		});
		made.app.project.selection = { objects: ['Run'], records: {} } as never;
		await made.a.showSelection();
		made.a.setPref('quantity', 'voltage|');
		await rest();
		expect(asked).toEqual([null, 'voltage|']);
		expect(make().a.prefs.quantity).toBeNull();
	});
});

describe('a row picked in a table the selection shows', () => {
	it('runs its select and puts the views answered beside the table, the table kept', async () => {
		const made = make();
		const plot = (title: string) => ({ view: 'spectrum', title, x: {}, y: {}, series: [] });
		const table = { view: 'table', title: 'scores', columns: ['Station'], rows: [['1'], ['2']], select: { op: 'project.time_comparison', params: { comparison: 'C' }, param: 'station', column: 0 } };
		const sent: unknown[] = [];
		(made.app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: unknown) => {
			sent.push([method, params]);
			return { views: [plot('station 2'), { ...table, rows: [['other']] }, { view: 'reading', title: 'summary 2', rows: [] }] };
		});
		made.a.shown = { title: 'C', note: '', views: [plot('station 1'), table, { view: 'reading', title: 'summary 1', rows: [] }] } as never;
		await made.a.pickShownRow(table.select, '2');
		expect(sent).toEqual([['op.run', { op: 'project.time_comparison', params: { comparison: 'C', station: 2 } }]]);
		const views = (made.a.shown as unknown as { views: { title: string; rows?: unknown }[] }).views;
		expect(views.map((v) => v.title)).toEqual(['station 2', 'scores', 'summary 2']);
		expect(views[1].rows).toEqual([['1'], ['2']]);
	});
});

// A station clicked on a time comparison's geometry in what the selection shows drew nothing: the
// shell ran a 3-D view's click only on a form's reading.
describe('a click in the 3-D view the selection shows', () => {
	it("runs the view's pick with what was clicked and draws every view answered", async () => {
		const made = make();
		const sent: unknown[] = [];
		(made.app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: unknown) => {
			sent.push([method, params]);
			return { views: [{ view: 'shape3d', title: 'map 2' }, { view: 'table', title: 'scores 2', columns: [], rows: [] }] };
		});
		made.a.shown = { title: 'C', note: '', views: [{ view: 'shape3d', title: 'map 1' }, { view: 'table', title: 'scores 1', columns: [], rows: [] }] } as never;
		await made.a.pickInShown({ op: 'project.time_comparison', params: { comparison: 'C', node: '' } }, { node: '7' });
		expect(sent).toEqual([['op.run', { op: 'project.time_comparison', params: { comparison: 'C', node: '7' } }]]);
		const views = (made.a.shown as unknown as { views: { title: string }[] }).views;
		expect(views.map((v) => v.title)).toEqual(['map 2', 'scores 2']);
	});
});

describe('the key a pane is folded by', () => {
	it("is the service's name for the pane, or else what its title lists", () => {
		expect(paneKey({ view: 'spectrum', title: '2641Z-: TRAC 0.878', pane: 'comparison.traces' } as unknown as View)).toBe('comparison.traces');
		expect(paneKey({ view: 'table', title: 'Nodes of Plate' } as unknown as View)).toBe('Nodes');
	});
});

// A view a click asks for while a long operation runs is queued behind it in the service. RED-MUTATION:
// leave `busyOn` off the analysis client and the view times out after 10 s while the solve goes on.
describe('the analysis client', () => {
	it('waits on every request while an operation says it is running, and the control client does not', () => {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		expect((app.analysis as unknown as { busyOn?: string }).busyOn).toBe('op.progress');
		expect((app.control as unknown as { busyOn?: string }).busyOn).toBeUndefined();
	});
});

// Delete on a history's picked records asked first, in a bar at the top of the action pane, where
// Delete on an object's row deleted at once. RED-MUTATION: hold the deletion for a confirmation
// again and nothing is sent.
describe('Delete in the tree', () => {
	it('deletes the picked records at once, with nothing asked first', async () => {
		const { app } = make();
		const sent: { method: string; params: Record<string, unknown> }[] = [];
		(app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push({ method, params });
			return method === 'project.delete_parts' ? { project: summary } : {};
		});
		app.project.clickObject('H', ['G', 'H']);
		app.project.clickRecord('H', 1);
		app.project.clickRecord('H', 3, { toggle: true });
		expect(await app.project.removeSelected()).toBe(true);
		const deleted = sent.filter((s) => s.method === 'project.delete_parts');
		expect(deleted).toEqual([{ method: 'project.delete_parts', params: { parts: { H: [1, 3] } } }]);
		expect('confirming' in app.project).toBe(false);
	});
});

describe("the Truncation form, on the history's own plot", () => {
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());

	const truncation = {
		id: 'project.set_truncation',
		title: 'Truncation',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['spectrum', 'reading', 'waterfall'],
		commits: 'keep',
		params: [
			{ name: 'source', label: 'Time history', type: 'enum', options_from: 'objects:time_history' },
			{ name: 'start', label: 'Start', type: 'number', default: 0, setting: 'truncation.start' },
			{ name: 'stop', label: 'Stop', type: 'number', default: 1, setting: 'truncation.stop' },
			{ name: 'dragged', label: 'Edges from a drag on the plot', type: 'boolean', default: false, in_view: true },
			{ name: 'keep', label: 'Add the truncated record', type: 'boolean', default: false }
		]
	} as unknown as OperationDescriptor;
	const theRow = { id: truncation.id, verb: 'Truncation', kind: 'run', ready: true, live: true, fill: { source: 'Run', start: '0', stop: '12' } } as unknown as ActionRow;
	const drag = { op: truncation.id, params: { source: 'Run', record: 1, dragged: true }, low: 'start', high: 'stop' };

	/** A service that holds the history's span as the real one does: a run without `keep` stores it, one with `keep` adds the truncated history. */
	function made() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		let held: { start: number; stop: number } | null = null;
		let added = false;
		const sent: { method: string; params: Record<string, unknown> }[] = [];
		const project = () =>
			({
				...summary,
				objects: [{ name: 'Run', kind: 'time_history', settings: held ? { truncation: held } : {} }, ...(added ? [{ name: 'Run Truncated', kind: 'time_history' }] : [])]
			}) as unknown as ProjectSummary;
		const regions = (draft: { start?: number; stop?: number }) => [{ x0: draft.start ?? held?.start ?? 0, x1: draft.stop ?? held?.stop ?? 12, kind: 'span', drag, within: { low: 0, high: 12 } }];
		const request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push({ method, params });
			if (method === 'op.run') {
				const given = params.params as { start: number; stop: number; keep?: boolean; dragged?: boolean };
				if (given.stop > 12) throw new RequestError('refused', 'not inside it', method);
				// a dragged edge lands on a sample: here, a whole second
				held = given.dragged ? { start: Math.round(given.start), stop: Math.round(given.stop) } : { start: given.start, stop: given.stop };
				if (given.keep) added = true;
				return { views: [{ view: 'waterfall', title: 'ANSWER' }], project: project() };
			}
			if (method === 'project.truncation') return { regions: regions(params.truncation as { start?: number; stop?: number }), note: 'kept' };
			if (method === 'project.show') {
				const draft = (params.prefs as { truncation: { start?: number; stop?: number } | null }).truncation;
				return { title: 'shown', note: draft ? 'kept' : '', views: [{ view: 'waterfall', title: 'STAGE', ...(draft ? { regions: regions(draft) } : {}) }] };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: ['time_history'], current: true, rows: [theRow] }] } };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [truncation] } as never;
		app.project.summary = project();
		app.project.selection = { objects: ['Run'], records: {} } as never;
		const of = (method: string) => sent.filter((s) => s.method === method);
		return { app, a: app.analyze, sent, of };
	}

	/** The form opened on the selected history, its span drawn, as the effects in Analyze.svelte do it. */
	async function opened() {
		const m = made();
		await m.a.showSelection();
		await m.a.perform(theRow, column);
		m.a.followSource();
		m.a.followSetting();
		await rest();
		return m;
	}

	it('opens with Apply still to press, drawing its span on the plot that is there and storing nothing', async () => {
		const { a, of } = await opened();
		expect(a.formOpen).toBe(true);
		expect(of('op.run')).toHaveLength(0);
		// the span alone was asked for, with what the form holds; the stage was not read again
		expect(of('project.show')).toHaveLength(1);
		expect(of('project.truncation').map((s) => s.params)).toEqual([{ name: 'Run', truncation: { start: 0, stop: 12 } }]);
		expect(a.settingRegions?.[0]).toMatchObject({ x0: 0, x1: 12, kind: 'span' });
		expect(a.shown?.note).toBe('kept');
		// neither the go-ahead nor the word that a span was dragged is asked for
		expect(a.formParams.map((p) => p.name)).toEqual(['start', 'stop']);
	});

	it('sends what the form holds to project.show, and nothing of it once the form is closed', async () => {
		const { a, of } = await opened();
		await a.showSelection(true);
		expect((of('project.show').at(-1)!.params.prefs as { truncation: unknown; averaging: unknown }).truncation).toEqual({ start: 0, stop: 12 });
		expect((of('project.show').at(-1)!.params.prefs as { averaging: unknown }).averaging).toBeNull();
		a.closeForm();
		a.followSetting();
		expect(a.settingRegions).toEqual([]);
		await a.showSelection(true);
		expect((of('project.show').at(-1)!.params.prefs as { truncation: unknown }).truncation).toBeNull();
	});

	it('a span let go on the plot is stored by its own drag, and the fields follow it', async () => {
		const { a, of } = await opened();
		await a.spanOnSelection(drag, 2.2, 8.9);
		const run = of('op.run').at(-1)!.params as { op: string; params: Record<string, unknown> };
		expect(run.op).toBe(truncation.id);
		expect(run.params).toEqual({ source: 'Run', record: 1, dragged: true, start: 2.2, stop: 8.9 });
		// the form holds what the service stored, not where the pointer was
		expect([a.currentValues.start, a.currentValues.stop]).toEqual([2, 9]);
		expect(of('project.truncation').at(-1)!.params).toEqual({ name: 'Run', truncation: { start: 2, stop: 9 } });
		expect(a.settingRegions?.[0]).toMatchObject({ x0: 2, x1: 9 });
		// the stage it was dragged on stays: nothing read the selection again
		expect(of('project.show')).toHaveLength(1);
		expect(a.formOpen).toBe(true);
	});

	it('a field typed and left stores the span without applying it, and the span is drawn again', async () => {
		const { a, of } = await opened();
		a.values = { ...a.values, [truncation.id]: { ...a.currentValues, start: 3 } };
		a.followSetting();
		await rest();
		// drawn as it is typed, before it is stored
		expect(of('op.run')).toHaveLength(0);
		expect(of('project.truncation').at(-1)!.params).toEqual({ name: 'Run', truncation: { start: 3, stop: 12 } });
		await a.applyLive();
		const run = of('op.run').at(-1)!.params as { params: Record<string, unknown> };
		expect(run.params).toMatchObject({ source: 'Run', start: 3, stop: 12, keep: false });
		expect(a.formOpen).toBe(true);
		expect(a.reading, 'the answer is not drawn in place of the stage').toBeNull();
		expect(of('project.show')).toHaveLength(1);
		// left again unchanged, nothing more is stored
		await a.applyLive();
		expect(of('op.run')).toHaveLength(1);
	});

	it('Apply sends the go-ahead, selects the history it added and closes the form', async () => {
		const { app, a, of } = await opened();
		await a.spanOnSelection(drag, 2, 9);
		await a.run();
		const run = of('op.run').at(-1)!.params as { params: Record<string, unknown> };
		expect(run.params).toMatchObject({ source: 'Run', start: 2, stop: 9, keep: true });
		expect(a.formOpen).toBe(false);
		expect(app.project.selection.objects).toEqual(['Run Truncated']);
		// what the new history shows is asked for with no span on it
		await rest();
		expect((of('project.show').at(-1)!.params as { objects: string[] }).objects).toEqual(['Run Truncated']);
		expect((of('project.show').at(-1)!.params.prefs as { truncation: unknown }).truncation).toBeNull();
	});

	it('a drag the service refuses says why and draws the span back where it was', async () => {
		const { a, of } = await opened();
		await a.spanOnSelection(drag, 2, 40);
		expect(a.runError).toBe('not inside it');
		expect([a.currentValues.start, a.currentValues.stop]).toEqual([0, 12]);
		expect(of('project.truncation').at(-1)!.params).toEqual({ name: 'Run', truncation: { start: 0, stop: 12 } });
	});
});

describe('the Filter form, its pass band dragged on the plot', () => {
	beforeEach(() => void vi.useFakeTimers());
	afterEach(() => void vi.useRealTimers());

	const filter = {
		id: 'project.set_filter',
		title: 'Filter',
		workspace: 'signals',
		modules: ['signals'],
		outputs: ['spectrum', 'reading', 'waterfall'],
		commits: 'keep',
		previews: true,
		params: [
			{ name: 'source', label: 'Time history', type: 'enum', options_from: 'objects:time_history' },
			{ name: 'kind', label: 'Filter', type: 'enum', default: 'low-pass', options: [{ value: 'low-pass', label: 'Low-pass' }, { value: 'band-pass', label: 'Band-pass' }] },
			{ name: 'low', label: 'Low edge', type: 'number', default: 10 },
			{ name: 'high', label: 'High edge', type: 'number', default: 1000 },
			{ name: 'keep', label: 'Add the filtered record', type: 'boolean', default: false }
		]
	} as unknown as OperationDescriptor;
	const theRow = { id: filter.id, verb: 'Filter', kind: 'run', ready: true, fill: { source: 'Run', kind: 'low-pass', low: '40', high: '400' } } as unknown as ActionRow;
	const held = { source: 'Run', kind: 'low-pass' };
	const lowPass = { op: filter.id, params: held, low: 'low', high: 'high', only: 'high' as const, live: { op: 'project.filter_response', params: held } };
	const curves = (edge: number) => [{ name: 'response', role: 'reference', x: [1, 2], y: [edge, edge] }];
	const views = (edge: number) => [
		{ view: 'spectrum', title: 'FREQUENCY', x: {}, y: {}, series: curves(edge), regions: [{ x0: 1, x1: edge, kind: 'span', drag: lowPass }] },
		{ view: 'spectrum', title: 'TIME', x: {}, y: {}, series: [] }
	];

	function made() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const sent: { method: string; params: Record<string, unknown> }[] = [];
		/** The live readings asked for and not yet answered, each answered by hand. */
		const waiting: { edge: number; answer: () => void }[] = [];
		const request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push({ method, params });
			if (method === 'op.run' && params.op === 'project.filter_response') {
				const edge = (params.params as { high: number }).high;
				await new Promise<void>((answer) => waiting.push({ edge, answer }));
				return { views: [{ view: 'spectrum', title: 'LIVE', x: {}, y: {}, series: curves(edge) }] };
			}
			if (method === 'op.run') {
				const given = params.params as { high: number; keep?: boolean };
				return { views: views(given.high), project: params.preview ? undefined : { ...summary, objects: [{ name: 'Run', kind: 'time_history' }] } };
			}
			if (method === 'project.actions') return { table: { columns: [{ kinds: ['time_history'], current: true, rows: [theRow] }] } };
			if (method === 'project.show') return { title: 'shown', views: [], note: '' };
			return {};
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		Object.defineProperty(app.analysis, 'isOpen', { get: () => true });
		app.catalog = { operations: [filter] } as never;
		app.project.summary = { ...summary, objects: [{ name: 'Run', kind: 'time_history' }] } as never;
		app.project.selection = { objects: ['Run'], records: {} } as never;
		const runs = () => sent.filter((s) => s.method === 'op.run').map((s) => s.params as { op: string; params: Record<string, unknown>; preview?: boolean });
		return { app, a: app.analyze, runs, waiting };
	}

	/** The form opened, its preview drawn once the debounce has run. */
	async function opened() {
		const m = made();
		await m.a.perform(theRow, column);
		m.a.followPreview();
		await rest();
		return m;
	}
	const edgeDrawn = (a: ReturnType<typeof made>['a']) => (a.reading?.views[0] as unknown as { series: { y: number[] }[] }).series[0].y[0];

	it('opens on its preview, drawn as the form opens with nothing pressed', async () => {
		const { a, runs } = await opened();
		expect(runs()).toEqual([{ op: filter.id, params: { source: 'Run', kind: 'low-pass', low: 40, high: 400, keep: false }, preview: true }]);
		expect(edgeDrawn(a)).toBe(400);
	});

	it('an edge let go goes into its field alone, is previewed and never applied', async () => {
		const { a, runs } = await opened();
		await a.spanOnReading(lowPass, 1, 250);
		// a low-pass has no low edge: where the pass band starts on the plot is not typed into Low edge
		expect([a.currentValues.low, a.currentValues.high]).toEqual([40, 250]);
		const run = runs().at(-1)!;
		expect(run.params).toMatchObject({ source: 'Run', kind: 'low-pass', low: 40, high: 250, keep: false });
		expect(edgeDrawn(a)).toBe(250);
		expect(a.formOpen).toBe(true);
		// what it drew is the form's preview: not asked for again, and Back takes it away
		const before = runs().length;
		a.followPreview();
		await rest();
		expect(runs()).toHaveLength(before);
		a.closeForm();
		expect(a.reading).toBeNull();
	});

	it('a band dragged whole sends both edges', async () => {
		const { a, runs } = await opened();
		await a.spanOnReading({ ...lowPass, only: undefined, params: { source: 'Run', kind: 'band-pass' } }, 20, 300);
		expect(runs().at(-1)!.params).toMatchObject({ kind: 'band-pass', low: 20, high: 300 });
		expect([a.currentValues.kind, a.currentValues.low, a.currentValues.high]).toEqual(['band-pass', 20, 300]);
	});

	it('draws the curves of the edge as it moves, one reading out at a time and the newest next', async () => {
		const { a, runs, waiting } = await opened();
		const before = runs().length;
		a.spanMovingOnReading(0, lowPass, 1, 390);
		a.spanMovingOnReading(0, lowPass, 1, 380);
		a.spanMovingOnReading(0, lowPass, 1, 370);
		await rest();
		// the first is out; the two that came while it was are one request to come, the last
		expect(waiting.map((w) => w.edge)).toEqual([390]);
		expect(runs().at(-1)).toEqual({ op: 'project.filter_response', params: { source: 'Run', kind: 'low-pass', high: 390 } });
		waiting[0].answer();
		await rest();
		expect(edgeDrawn(a)).toBe(390);
		expect(waiting.map((w) => w.edge)).toEqual([390, 370]);
		waiting[1].answer();
		await rest();
		expect(edgeDrawn(a)).toBe(370);
		expect(runs()).toHaveLength(before + 2);
		// the curves alone were drawn again: the plot's title, its regions and the other views stand
		const drawn = a.reading!.views as { title: string; regions?: unknown[] }[];
		expect([drawn[0].title, drawn[1].title]).toEqual(['FREQUENCY', 'TIME']);
		expect(drawn[0].regions).toHaveLength(1);
	});

	it('does not draw a moving edge over the answer once the span is let go', async () => {
		const { a, waiting } = await opened();
		a.spanMovingOnReading(0, lowPass, 1, 390);
		await rest();
		await a.spanOnReading(lowPass, 1, 250);
		expect(edgeDrawn(a)).toBe(250);
		// the reading asked for while it moved comes back late
		waiting[0].answer();
		await rest();
		expect(edgeDrawn(a)).toBe(250);
	});

	it('asks nothing while a span that names no reading moves', async () => {
		const { a, runs } = await opened();
		const before = runs().length;
		a.spanMovingOnReading(0, { ...lowPass, live: undefined }, 1, 300);
		await rest();
		expect(runs()).toHaveLength(before);
	});
});

describe('the analysis service connecting again', () => {
	// The project lives on the connection. A connection that broke off leaves it kept by the
	// service under the page's session, and the page takes it back when it connects again.
	function reconnecting(answer: (method: string) => unknown) {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=none'));
		const sent: [string, Record<string, unknown>][] = [];
		(app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push([method, params]);
			return answer(method);
		});
		return { app, sent };
	}
	const kept = { ...summary, title: 'Plate', modified: true } as never as ProjectSummary;
	const empty = { ...summary, title: 'Project', objects: [] } as never as ProjectSummary;

	it('takes back the project the service kept, under the same session each time', async () => {
		const { app, sent } = reconnecting((method) => (method === 'project.claim' ? { project: kept } : {}));
		app.project.summary = kept;
		app.project.selection = { objects: ['G'], records: {}, part: null, anchor: 'G' };
		await app.project.connected();
		app.analysis.opens += 1;
		await app.project.connected();
		const claims = sent.filter(([method]) => method === 'project.claim');
		expect(claims.length).toBe(2);
		expect(typeof claims[0][1].session).toBe('string');
		expect(claims[1][1].session).toBe(claims[0][1].session);
		expect(sent.some(([method]) => method === 'project.new')).toBe(false);
		expect(app.project.summary?.title).toBe('Plate');
		expect(app.project.selection.objects).toEqual(['G']);
		expect(app.project.error).toBe(null);
	});

	it('says a project the service no longer holds is gone, and starts empty', async () => {
		const { app, sent } = reconnecting((method) => (method === 'project.claim' ? { project: null } : { project: empty }));
		app.project.summary = kept;
		app.project.selection = { objects: ['G'], records: {}, part: null, anchor: 'G' };
		await app.project.connected();
		expect(sent.map(([method]) => method).filter((m) => m.startsWith('project.claim') || m === 'project.new')).toEqual(['project.claim', 'project.new']);
		expect(app.project.summary?.title).toBe('Project');
		expect(app.project.selection.objects).toEqual([]);
		expect(app.project.error).toBe('The analysis service no longer holds Plate: it was restarted, or the connection was away too long. Open it again from its file.');
	});

	it('names itself once a connection, however often the project changes on it', async () => {
		// the effect that calls it reads the project, so it runs again when the first empty
		// project arrives: on the same connection that is no project lost
		const { app, sent } = reconnecting((method) => (method === 'project.claim' ? { project: null } : { project: empty }));
		await app.project.connected();
		await app.project.connected();
		expect(sent.map(([method]) => method).filter((m) => m === 'project.claim' || m === 'project.new')).toEqual(['project.claim', 'project.new']);
		expect(app.project.summary?.title).toBe('Project');
		expect(app.project.error).toBe(null);
	});

	it('starts with the empty project when nothing was open', async () => {
		const { app, sent } = reconnecting((method) => (method === 'project.claim' ? { project: null } : { project: empty }));
		await app.project.connected();
		expect(sent.map(([method]) => method).filter((m) => m === 'project.claim' || m === 'project.new')).toEqual(['project.claim', 'project.new']);
		expect(app.project.summary?.title).toBe('Project');
		expect(app.project.error).toBe(null);
	});
});

describe('an act that only picks', () => {
	it('picks its records in the tree, opens the object on them and runs nothing', async () => {
		const { app, a, runs } = make();
		app.project.clickObject('G', ['G', 'H']);
		const drive = { id: 'project.drive_points', verb: 'Drive Points', kind: 'run', ready: true, fill: { data: 'H' }, picks: { H: [0, 3] } } as unknown as ActionRow;
		await a.perform(drive, column);
		expect(app.project.selection.objects).toEqual(['G', 'H']);
		expect(app.project.selection.records).toEqual({ H: [0, 3] });
		expect(app.project.expanded.has('H')).toBe(true);
		expect(runs).toEqual([]);
		expect(a.op).toBeNull();
	});

	it('that also shows a reading of them picks them and draws it at once', async () => {
		const { app, a, runs } = make();
		const pairs = {
			id: 'project.reciprocal_pairs',
			title: 'Reciprocal Pairs',
			workspace: 'modal',
			modules: ['modal'],
			outputs: ['spectrum'],
			params: [
				{ name: 'frf', label: 'FRF', type: 'enum', options_from: 'objects:frf' },
				{ name: 'component', label: 'Component', type: 'enum', default: 'magnitude', options: [{ value: 'magnitude', label: 'Magnitude' }] },
				{ name: 'records', label: 'Records', type: 'string', default: '' }
			]
		} as unknown as OperationDescriptor;
		app.catalog = { operations: [addBlock, editSolid, pairs] } as never;
		app.project.summary = { ...summary, objects: [...summary.objects, { name: 'F', kind: 'frf', records: 6, groups: [], verbs: [] }] } as unknown as ProjectSummary;
		app.project.clickObject('F', ['G', 'H', 'F']);
		// a reading changes nothing in the project, so its answer carries views alone
		const request = (app.analysis as unknown as { request: (method: string, params: Sent) => Promise<unknown> }).request;
		(app.analysis as unknown as { request: unknown }).request = vi.fn(async (method: string, params: Sent) => {
			const answer = (await request(method, params)) as { project?: unknown };
			if (method === 'op.run') delete answer.project;
			return answer;
		});
		const reciprocal = { id: pairs.id, verb: 'Reciprocal Pairs', kind: 'run', ready: true, live: true, shows: true, fill: { frf: 'F', records: '' }, picks: { F: [1, 4] } } as unknown as ActionRow;
		await a.perform(reciprocal, column);
		expect(app.project.selection.records).toEqual({ F: [1, 4] });
		expect(runs.map((sent) => sent.op)).toEqual([pairs.id]);
		expect(said(a)).toBe('REAL');
	});
});

describe('the report editor', () => {
	const pane = { selected: null, title: 'R', marking: '', marking_color: 'ink', blocks: 2, insert: [], block: null };
	const views = { name: 'R', title: 'R', marking: '', blocks: [], references: [['Figure 1', 'The CMIF']] };

	function editing() {
		const app = new AppState(readConfig('?analysis=ws://127.0.0.1:1&control=ws://127.0.0.1:1'));
		const sent: { method: string; params: Record<string, unknown> }[] = [];
		const request = vi.fn(async (method: string, params: Record<string, unknown>) => {
			sent.push({ method, params });
			if (method === 'report.views') return views;
			if (method === 'report.operate') return { ...pane, selected: 0 };
			return { ...pane, selected: params.selected ?? null };
		});
		(app.analysis as unknown as { request: unknown }).request = request;
		return { r: app.report, sent };
	}

	it('asks the service for the pane alone, and draws the page and its references from report.views', async () => {
		const { r, sent } = editing();
		await r.show('R');
		expect(sent.map((s) => s.method)).toEqual(['report.editor', 'report.views']);
		expect(sent[0].params).toEqual({ name: 'R', selected: null });
		expect(r.page?.references).toEqual([['Figure 1', 'The CMIF']]);
	});

	it('selecting a block asks for its pane and nothing more; an edit draws the page again', async () => {
		const { r, sent } = editing();
		await r.show('R');
		sent.length = 0;
		await r.select(1);
		expect(sent).toEqual([{ method: 'report.editor', params: { name: 'R', selected: 1 } }]);
		expect(r.editor?.selected).toBe(1);
		sent.length = 0;
		await r.operate('title', { value: 'S' });
		expect(sent.map((s) => s.method)).toEqual(['report.operate', 'report.views']);
	});
});

describe('a row filling a boolean', () => {
	it("reads the text 'true' or 'false' as on or off, as the numbers are read from their digits", () => {
		const { app, a } = make();
		const synthesize = {
			id: 'project.synthesize_modal_frfs',
			title: 'Synthesize Modal FRFs',
			workspace: 'modal',
			modules: ['modal'],
			outputs: ['reading'],
			params: [{ name: 'residual', label: 'Residual', type: 'boolean', default: false }, { name: 'frame_length', label: 'Frame', type: 'integer', default: 8 }]
		} as unknown as OperationDescriptor;
		app.catalog = { operations: [addBlock, editSolid, synthesize] } as never;
		a.pickAction({ id: synthesize.id, fill: { residual: 'true', frame_length: '16' } });
		expect(a.currentValues).toMatchObject({ residual: true, frame_length: 16 });
		a.pickAction({ id: synthesize.id, fill: { residual: 'false' } });
		expect(a.currentValues.residual).toBe(false);
	});
});
