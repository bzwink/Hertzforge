<script lang="ts" module>
	let lastGizmoMode: 'translate' | 'rotate' = 'translate';
	/**
	 * Where the camera stood, one for every 3-D view: the view belongs to the person, so picking
	 * another object or a part, clicking away or an edit drawing the model again opens where
	 * they left it. `radius` is the model's size then; a model grown or shrunk past a quarter (a
	 * block's widths typed, a larger geometry picked) is fitted again (Brandon, 2026-11-10).
	 */
	let kept: { position: number[]; target: number[]; up: number[]; radius: number } | null = null;
	/**
	 * Whether the person paused the animation. A view is drawn again whenever what it shows
	 * changes (the frequency line dragged beside it, another object picked), and a shape paused
	 * to be read stays paused, at its fullest deflection, until Play is pressed.
	 */
	let paused = false;

</script>

<svelte:window onkeydown={snapTurns} onkeyup={snapTurns} />

<script lang="ts">
	import { copyCanvas, plotBackground } from './copyImage';
	import { download, fileName } from './saveFile';
	/**
	 * Mode shape view, drawn with three.js.
	 *
	 * Deformation x0 + a * Re((shape + i shape_imag) exp(i theta)) runs in the vertex shader, so a
	 * frame costs two uniform updates however large the mesh is. A real shape is a standing wave; a
	 * complex one (a complex mode, an operating shape) shows its traveling part. Measured motion
	 * (`view.motion`, with no modes) is played back sample by sample instead: a frame writes the
	 * moved nodes' offsets and colors, and nothing else. A view with `overlays` draws one of them
	 * over the mode in flat orange, aligned by `overlay_phase` and scaled to the mode's amplitude,
	 * through the same shader and uniforms, so the two move together; this is a MAC pair. Normals come from screen-space derivatives (flat
	 * shading), which keeps lighting correct on the deformed surface. Color is the mode shape
	 * node's largest travel over a cycle on a colorblind-safe sequential map with a numeric legend. GPU resources are
	 * released on unmount and the WebGL context is dropped explicitly (WebKit caps live contexts).
	 *
	 * A view with `pick` takes clicks: a press and
	 * release in one place places a point, picks a node, or leaves a surface out or puts it back, and
	 * a drag still turns the view.
	 */
	import { onDestroy, onMount, untrack, type Snippet } from 'svelte';
	import {
		AmbientLight,
		BufferAttribute,
		BufferGeometry,
		Color,
		ConeGeometry,
		DataTexture,
		Group,
		InstancedMesh,
		DirectionalLight,
		LinearFilter,
		RGBAFormat,
		SRGBColorSpace,
		UnsignedByteType,
		DoubleSide,
		LineBasicMaterial,
		Box3,
		Box3Helper,
		LineSegments,
		Mesh,
		MeshBasicMaterial,
		MeshLambertMaterial,
		Matrix4,
		Object3D,
		Points,
		PointsMaterial,
		Raycaster,
		Scene,
		Vector2,
		Vector3,
		WebGLRenderer,
		type Material
	} from 'three';
	import { TrackballControls } from './trackball';
	import { TransformControls } from 'three/addons/controls/TransformControls.js';
	import type { Shape3DView } from '$lib/protocol/types';
	import { AXIS_COLORS, AXIS_HEX } from './pick';
	import { arrowMatrices, arrowMesh, arrowPicked, cubeFaceUnder, drawViewCube, labelPlaces, labelPoints, moveArrows, nodeNow, placeCubeLetters, riddenOffsets, triadScene, turnArrowPaths, turnArrowUnder } from './arrows';
	import type { LineSegments2 } from 'three/addons/lines/LineSegments2.js';
	import type { LineMaterial } from 'three/addons/lines/LineMaterial.js';
	import { fixedWideLines, wideLines } from './wideLines';
	import { cssVar, theme } from '$lib/theme/theme.svelte';
	import { along, labeledEdges, niceTicks, type Point } from './axes';
	import { colormap, colormapBytes, colormapGradient } from './colormap';
	import { coincidentGroups, nodeCaption } from './coincident';
	import { playheadGroup, playheads } from './cursor';
	import { advance, movedNodes, NORMAL_SPEED, sampleAt, sampleCount, SPEEDS, writeFrame } from './motion';
	import { alignedShape, followed, furthest, magnification, nodeTravel, PEAK_PHASE, sweep } from './shape';
	import { COMPONENTS, legendValues, modeTensors, motionTensors, scalars, scaleAt, signed } from './stress';
	import { gizmoAxes, gizmoReading, gridStep, stillFramed, idList, markedBy, markedShapes, modelPlane, nearestEdge, nearestNode, numbered, pickClicks, placedPoint, setTriangles, toggledSurface } from './pick';
	import { isAdding, setAdding } from './editMode.svelte';
	import { mark, marked } from './marks.svelte';
	import { formatCount, formatFixed, formatNumber } from './format';
	import { amplitudeUnit, linearColors, span as pointSpan } from './points';
	import { sphereSprite } from './sphere';
	import { looseRows, splitOnFaces } from './edges';
	import { homeFit, homePose as poseOf } from './fit';
	import { StageCamera, isSquare, lookAtFace, turnView } from './projection';

	interface Props {
		view: Shape3DView;
		/** Index into `view.modes`. */
		mode?: number;
		/**
		 * Index into `view.overlays`, drawn over the mode; none when null. A `paired` view draws the
		 * overlay paired with the mode unless this is null (the Overlay toggle off).
		 */
		overlay?: number | null;
		/**
		 * Each node's own color, sRGB 0 to 1, f32 [N, 3], in place of the travel colormap: a view
		 * that colors its nodes by another quantity (a run's control error). Updated in place.
		 */
		colors?: Float32Array | null;
		/** The legend drawn in place of the travel colormap's, with `colors`. */
		legend?: Snippet;
		/** The result the view belongs to, which its playback `link` is scoped to. */
		scope?: string;
		/** Run the view's `pick` operation with these params added: what a click chose. */
		onpick?: (patch: Record<string, unknown>) => void;
		/** A gizmo let go: the operation to run, with what the drag adds. */
		ongizmo?: (act: { op: string; params: Record<string, unknown> }, patch: Record<string, unknown>) => void;
		/** The amplitude the view opens at, a multiple of the app's own (an exported animation's `--scale`). */
		startAmplitude?: number;
	}

	let { view, mode = $bindable(0), overlay = undefined, colors = null, legend, scope, onpick, ongizmo, startAmplitude = 1 }: Props = $props();

	// kept across the view each drag answers with
	let gizmoMode = $state<'translate' | 'rotate'>(lastGizmoMode);
	let handles: TransformControls | null = null;
	let gizmoAnchor: Object3D | null = null;
	/** How far the drag in hand has gone, said in the bar; null between drags. */
	let gizmoSaid = $state<string | null>(null);
	/** A turn snaps to whole degrees, and with Shift held to 15° steps, so an angle can be hit exactly. */
	const DEGREE = Math.PI / 180;
	function snapTurns(e: KeyboardEvent) {
		handles?.setRotationSnap(e.shiftKey ? 15 * DEGREE : DEGREE);
	}

	/** Arrows and rings on `view.gizmo`, along its axes. A drag on one axis runs its act on release; the view it answers with redraws them. */
	function buildGizmo() {
		const g = view.gizmo;
		if (!g || !ongizmo || !renderer) return;
		const anchor = new Object3D();
		anchor.position.fromArray(g.origin);
		const [ax, ay, az] = g.axes.map((a) => new Vector3().fromArray(a));
		anchor.quaternion.setFromRotationMatrix(new Matrix4().makeBasis(ax, ay, az));
		scene.add(anchor);
		gizmoAnchor = anchor;
		const tc = new TransformControls(camera, renderer.domElement);
		tc.setSpace('local');
		// a gizmo with nothing to turn is arrows alone, whatever mode the last one was left in
		tc.setMode(g.turn ? gizmoMode : 'translate');
		offerAxes(tc);
		tc.setTranslationSnap(gridStep(view.unit));
		tc.setRotationSnap(DEGREE);
		tc.attach(anchor);
		tc.addEventListener('change', () => (dirty = true));
		tc.addEventListener('objectChange', () => {
			const axis = (tc.axis ?? '').toLowerCase();
			if (axis !== 'x' && axis !== 'y' && axis !== 'z') return;
			if (tc.mode === 'translate') {
				const along = new Vector3().fromArray(g.axes['xyz'.indexOf(axis)]);
				gizmoSaid = gizmoReading('translate', axis, anchor.position.clone().sub(new Vector3().fromArray(g.origin)).dot(along), view.unit);
			} else {
				gizmoSaid = gizmoReading('rotate', axis, ((tc as unknown as { rotationAngle: number }).rotationAngle * 180) / Math.PI, view.unit);
			}
		});
		tc.addEventListener('dragging-changed', (e) => {
			const dragging = Boolean(e.value);
			controls.enabled = !dragging;
			if (dragging) return;
			gizmoSaid = null;
			const axis = (tc.axis ?? '').toLowerCase() as 'x' | 'y' | 'z';
			if (axis !== 'x' && axis !== 'y' && axis !== 'z') return void resetGizmo();
			const along = g.axes['xyz'.indexOf(axis)];
			if (tc.mode === 'translate') {
				const d = anchor.position.clone().sub(new Vector3().fromArray(g.origin)).dot(new Vector3().fromArray(along));
				if (Math.abs(d) < 1e-12) return;
				const into = g.slide.values[axis];
				if (!into) return void resetGizmo();
				ongizmo!({ op: g.slide.op, params: g.slide.params }, { ...g.slide.adds?.[axis], [into]: d * (g.to_si ?? 1) });
			} else if (g.turn) {
				const degrees = ((tc as unknown as { rotationAngle: number }).rotationAngle * 180) / Math.PI;
				if (Math.abs(degrees) < 1e-9) return;
				const into = g.turn.values[axis];
				if (!into) return void resetGizmo();
				ongizmo!({ op: g.turn.op, params: g.turn.params }, { ...g.turn.adds?.[axis], [into]: degrees });
			}
		});
		scene.add(tc.getHelper());
		handles = tc;
	}

	/** Only the arrows or rings the gizmo's act takes are drawn; the planes and the free handle go with an axis that is not. */
	function offerAxes(tc: TransformControls) {
		const g = view.gizmo;
		if (!g) return;
		const offered = gizmoAxes(g, tc.mode === 'rotate' ? 'rotate' : 'translate');
		tc.showX = offered.x;
		tc.showY = offered.y;
		tc.showZ = offered.z;
	}

	/** A drag that said nothing to run (a plane or the free handle) goes back. */
	function resetGizmo() {
		const g = view.gizmo;
		if (!g || !gizmoAnchor) return;
		gizmoAnchor.position.fromArray(g.origin);
		const [ax, ay, az] = g.axes.map((a) => new Vector3().fromArray(a));
		gizmoAnchor.quaternion.setFromRotationMatrix(new Matrix4().makeBasis(ax, ay, az));
		dirty = true;
	}

	function setGizmoMode(mode3: 'translate' | 'rotate') {
		gizmoMode = mode3;
		lastGizmoMode = mode3;
		handles?.setMode(mode3);
		if (handles) offerAxes(handles);
		dirty = true;
	}

	/** The elements a click in the view selects in Select mode (`mark_sets` with `clicks`). */
	const elementSet = $derived(view.mark_sets?.find((set) => set.clicks) ?? null);
	/** A view that both selects elements and adds them has Select and Add modes, Select first. */
	const twoModes = $derived(!!(onpick && view.pick && elementSet));
	/** The click the view takes, when it takes one and there is somewhere to send it. */
	const pick = $derived(onpick && (!twoModes || isAdding()) ? view.pick : undefined);
	/** What Add mode's settings (`pick.settings`) are set to here, sent with the next element made. */
	let chosen = $state<Record<string, unknown>>({});
	/** How many clicks make one, and what the bar says: the type chosen decides both. */
	const clicks = $derived(pick ? pickClicks(pick, chosen) : { count: 0, hint: '' });
	/** Nodes picked so far toward one element, as rows of `view.nodes`. */
	let picked = $state<number[]>([]);
	/** The pickable node under the cursor. */
	let hoverNode = $state<number | null>(null);
	/** Whether the pointer is over a DOF arrow an `arrows` pick takes. */
	let overArrow = $state(false);
	/** How far a press may move and still be a click, in CSS pixels. */
	const CLICK_SLOP = 4;

	const paneId = `s3-${Math.random().toString(36).slice(2, 9)}`;
	/** The playhead group playback is shared through, when the view links one. */
	const playhead = $derived(view.motion && view.link ? playheadGroup(view.link, scope) : null);

	/**
	 * A press on a face of the cube at the orientation axes turns the view to look straight at
	 * that face, and one on a quarter-turn arrow over it (shown while the view is square) turns
	 * the view about the line of sight. Either goes no further: the camera does not start a drag
	 * on it and nothing is picked.
	 */
	function pressCube(e: PointerEvent) {
		if (e.button !== 0 || !triad || !orientation || !renderer) return;
		const box = triad.getBoundingClientRect();
		const turn = isSquare(camera.position, controls.target) ? turnArrowUnder(box, e.clientX, e.clientY) : null;
		const face = turn ? null : cubeFaceUnder(orientation, box, camera.quaternion, e.clientX, e.clientY);
		if (!turn && !face) return;
		e.stopPropagation();
		e.preventDefault();
		if (turn) turnView(camera, controls.target, turn);
		else if (face) lookAtFace(camera, controls.target, face.axis, face.sign);
		controls.update();
		dirty = true;
	}

	/** Whether the view looks squarely along an axis, when the quarter-turn arrows show. */
	let square = $state(false);
	const TURNS = [1, -1] as const;

	let copiedImage = $state<'copied' | 'saved' | null>(null);
	/** The view as it stands, as an image on the clipboard: drawn and copied in one task. */
	async function copyImage() {
		const drawer = renderer;
		if (!drawer) return;
		const pane = drawer.domElement.closest('[data-testid="view-shape3d"]');
		// the axes' tick labels, node numbers, DOF labels, the mode's caption and the color legend are
		// page elements over the canvas: drawn into the copy too
		const over = pane ? { roots: [...pane.querySelectorAll('.canvas svg.axes, .modetag, .note, .legend')], within: pane } : undefined;
		copiedImage = await copyCanvas(drawer.domElement, plotBackground(drawer.domElement), () => drawer.render(scene, camera), view.title, over);
		if (copiedImage) setTimeout(() => (copiedImage = null), 1500);
	}

	/** The gray a geometry is drawn in when nothing moves. */
	const REST_GRAY = 0.62;

	/** Okabe-Ito orange: apart from every viridis color, and for every color vision. */
	const OVERLAY_COLOR = 0xe69f00;
	/** The elements' edges over the surface: dark, so they read on a gray or colored face in either theme. */
	const EDGE_COLOR = 0x000000;

	/** Seconds per animation cycle. Visual only; not the mode's period. */
	const CYCLE_S = 1.6;
	/** The most nodes the hover caption projects on every pointer move. */
	const HOVER_LIMIT = 60_000;

	/** How long Record records: at least six seconds of whole cycles of a mode, or that long of a
	 * motion. */
	const RECORD_S = Math.ceil(6 / CYCLE_S) * CYCLE_S;
	let recording = $state(false);

	/**
	 * The animation recorded from the view as it plays and saved as a video: MP4 where the web view
	 * can write it (Safari's can), WebM otherwise. The
	 * background is painted in for the recording, since the view is drawn on a clear one.
	 */
	async function record() {
		const drawer = renderer;
		if (!drawer || recording || typeof MediaRecorder === 'undefined') return;
		const type = ['video/mp4;codecs=avc1', 'video/mp4', 'video/webm;codecs=vp9', 'video/webm'].find((t) => MediaRecorder.isTypeSupported(t));
		if (!type) return;
		recording = true;
		playing = true;
		const before = drawer.getClearAlpha();
		drawer.setClearColor(plotBackground(drawer.domElement), 1);
		const stream = drawer.domElement.captureStream(30);
		const recorder = new MediaRecorder(stream, { mimeType: type, videoBitsPerSecond: 8_000_000 });
		const pieces: Blob[] = [];
		recorder.ondataavailable = (e) => e.data.size && pieces.push(e.data);
		const done = new Promise<void>((resolve) => (recorder.onstop = () => resolve()));
		recorder.start();
		await new Promise((r) => setTimeout(r, RECORD_S * 1000));
		recorder.stop();
		await done;
		stream.getTracks().forEach((t) => t.stop());
		drawer.setClearAlpha(before);
		recording = false;
		download(fileName(view.title, type.startsWith('video/mp4') ? 'mp4' : 'webm', 'animation'), new Blob(pieces, { type }));
	}

	let canvasHost: HTMLDivElement;
	let triad: SVGSVGElement;
	/** The labeled axes over the canvas: ticks, values and a titled edge per axis, redrawn each frame the view moves. */
	let axesSvg: SVGSVGElement;

	let playing = $state(!paused);
	/** The deflection amplitude, a multiple of `AMP_UNIT`: the slider runs from 0 to `amplitudeMax`, which the field beside it sets. */
	let amplitude = $state(untrack(() => startAmplitude));
	let amplitudeMax = $state(untrack(() => Math.max(4, 2 * startAmplitude)));
	let wireframe = $state(false);
	/** The surface's opacity, 1 for solid: below it the surface is drawn translucent without writing depth, as the ghost is, so a brick model's inner faces show through without draw-order speckle. */
	let opacity = $state(1);
	/** The click a view's own opacity was taken for: a view that asks to be seen through (`opacity`) opens so, and the slider is the user's after. */
	let seeThroughFor: string | null = null;
	$effect.pre(() => {
		const key = view.opacity === undefined ? null : (view.pick?.op ?? view.title);
		if (key !== null && key !== seeThroughFor) opacity = view.opacity!;
		seeThroughFor = key;
	});
	let ghost = $state(false);
	/** Color by deflection, or one color for the surface (the colormap toggle). */
	let colored = $state(true);
	/** Elements colored by strain or stress (`view.element_values`): with the colormap on, they color the elements named and the rest of the surface is gray. */
	const stress = $derived(view.element_values);
	const stressShown = $derived(colored && !!stress?.triangles.length && !colors);
	/** The labeled axes about the model (the Plot axes): a box at the model's bounds, one edge per
	 * axis ticked with values and titled with the unit. */
	let bounds = $state(false);
	/** Each DOF arrow's label written at its free end; kept across views and launches. */
	const LABELS_KEY = 'hertzforge.shape3d.dofLabels';
	let dofLabels = $state(readDofLabels());
	/** A recording's frames carry the DOF labels drawn into them (`recordSetup`). */
	let recordLabels = false;
	function readDofLabels(): boolean {
		try {
			return localStorage.getItem(LABELS_KEY) === '1';
		} catch {
			return false;
		}
	}
	function toggleDofLabels() {
		dofLabels = !dofLabels;
		dirty = true;
		try {
			localStorage.setItem(LABELS_KEY, dofLabels ? '1' : '0');
		} catch {
			// no storage: the choice lasts as long as the pane
		}
	}
	/** Each node's number written beside it; kept across views and launches. */
	const NUMBERS_KEY = 'hertzforge.shape3d.nodeNumbers';
	let nodeNumbers = $state(readNodeNumbers());
	function readNodeNumbers(): boolean {
		try {
			return localStorage.getItem(NUMBERS_KEY) === '1';
		} catch {
			return false;
		}
	}
	/** The numbers turned off on a view of the nodes themselves, where they are written unasked. */
	let numbersHidden = $state(false);
	/** Written on the nodes' own views (the Nodes row picked, their table open) without being asked for; elsewhere when turned on. */
	const numbersShown = $derived(view.marks ? !numbersHidden : nodeNumbers);
	function toggleNodeNumbers() {
		dirty = true;
		if (view.marks) {
			numbersHidden = !numbersHidden;
			return;
		}
		nodeNumbers = !nodeNumbers;
		try {
			localStorage.setItem(NUMBERS_KEY, nodeNumbers ? '1' : '0');
		} catch {
			// no storage: the choice lasts as long as the pane
		}
	}
	/** The node numbers over the canvas, redrawn each frame the view moves. */
	let numbersSvg: SVGSVGElement;
	/** More nodes are in the picture than numbers can be read on: said in place of them. */
	let tooManyNumbers = $state(false);
	/** The nodes a click marks, with the table and the tree of the same link: the link, or null. */
	const marking = $derived(view.marks && view.node_ids ? view.marks.link : null);
	/** Each marked node's row in `view.nodes`. */
	const markedRows = $derived.by(() => {
		const ids = marking ? marked(marking) : [];
		if (!ids.length || !view.node_ids) return [];
		const wanted = new Set(ids);
		const rows: number[] = [];
		for (let r = 0; r < view.node_ids.length; r++) if (wanted.has(view.node_ids[r])) rows.push(r);
		return rows;
	});
	/** Where the things marked from the tree are ringed (`view.mark_sets`): an element's nodes, a coordinate system's origin. */
	const setPlaces = $derived.by(() => {
		const places: number[] = [];
		for (const set of view.mark_sets ?? []) {
			const wanted = new Set(marked(set.link));
			if (!wanted.size) continue;
			set.ids.forEach((id, k) => {
				if (!wanted.has(id)) return;
				if (set.frames) places.push(...(view.frames?.[k]?.origin ?? []));
				for (const row of set.rows?.[k] ?? []) places.push(view.nodes[3 * row], view.nodes[3 * row + 1], view.nodes[3 * row + 2]);
			});
		}
		return places;
	});
	/** The triangles and edges, as rows of `view.nodes`, of the elements marked with a table's rows or the tree. */
	const setShapes = $derived(markedShapes(view.mark_sets ?? [], marked));
	/** The DOF labels over the canvas, redrawn each frame the view moves. */
	let labelsSvg: SVGSVGElement;
	/** Where each label sits in the model: its arrow's free end, a little past it. */
	let labelAt: Float32Array | null = null;
	/** The node under the pointer, captioned when the view is not picking. */
	let hovered = $state<number | null>(null);
	let hoverPending = false;
	/** Nodes at one place, for the caption; built once per view's nodes and only when first asked. */
	let groupsFor: { nodes: Float32Array; groups: Map<number, number[]> } | null = null;
	function caption(n: number): string {
		if (!groupsFor || groupsFor.nodes !== view.nodes) groupsFor = { nodes: view.nodes, groups: coincidentGroups(view.nodes) };
		return nodeCaption(n, view.node_ids, groupsFor.groups);
	}
	/**
	 * The slider's top, typed as the peak deflection at its right end in the display units, the
	 * unit the slider's own readout uses: the two read alike (Brandon, 2026-11-10). It was a bare
	 * multiple of `AMP_UNIT`, which a full slider's inches did not match. Held as that multiple,
	 * 0.1 to 1000; the slider is pulled down to it when it was above.
	 */
	function setAmplitudeMax(text: string) {
		const value = Number(text);
		const perUnit = perAmplitude * display.factor;
		if (!Number.isFinite(value) || !(perUnit > 0)) return;
		amplitudeMax = Math.min(1000, Math.max(0.1, value / perUnit));
		if (amplitude > amplitudeMax) amplitude = amplitudeMax;
	}
	/**
	 * A true shape's farthest travel, the node it is at and every node's travel, in
	 * `view.true_shape.unit`: what the readout, the hover caption and the legend say, whatever the
	 * drawing's magnification.
	 */
	let truth = $state<{ peak: number; node: number; travel: Float32Array } | null>(null);
	/** The farthest true travel in the view's length, when the true shape is lengths: the slider then magnifies it. */
	const trueLength = $derived(view.true_shape?.length && truth && truth.peak > 0 ? truth.peak : null);
	/** The slider's top typed as a magnification; held as a multiple of `AMP_UNIT` up to 1000, as a length is. */
	function setMagnificationMax(text: string) {
		const value = Number(text);
		if (!Number.isFinite(value) || !(value > 0) || !trueLength) return;
		amplitudeMax = Math.min(1000, (value * trueLength) / perAmplitude);
		if (amplitude > amplitudeMax) amplitude = amplitudeMax;
	}
	/** Draw the shape as it truly moves, a magnification of 1, on a slider that runs to 2. */
	function trueSize() {
		if (!trueLength) return;
		amplitude = trueLength / perAmplitude;
		amplitudeMax = Math.min(1000, 2 * amplitude);
	}
	/** A node's true travel and its real part's components (the paused frame), for the hover caption. */
	function trueAt(n: number): string {
		if (!truth || !view.true_shape || !current || n >= truth.travel.length) return '';
		const r = current.shape;
		const parts = ['x', 'y', 'z'].map((axis, k) => `${axis} ${formatNumber(r[3 * n + k], 3)}`).join(', ');
		return `: ${formatNumber(truth.travel[n], 4)} ${view.true_shape.unit} (${parts})`;
	}
	/** Play, or pause: a swept shape paused stops at its fullest deflection (`PEAK_PHASE`), the frame it is paused to be read at. */
	function togglePlay() {
		playing = !playing;
		paused = !playing;
		if (!playing && !motion) {
			phase = PEAK_PHASE;
			dirty = true;
		}
	}
	let fps = $state<number | null>(null);
	let failure = $state<string | null>(null);

	const nodeCount = $derived(view.nodes.length / 3);
	const triCount = $derived((view.triangles?.length ?? 0) / 3);
	const current = $derived(view.modes[Math.min(Math.max(0, mode), view.modes.length - 1)]);
	const motion = $derived(view.motion);
	/** Whether anything moves: a geometry on its own has no play, amplitude, ghost or legend to offer. */
	const moves = $derived(view.modes.length > 0 || !!motion);
	/**
	 * The overlay drawn: the one the matrix picked, or with `view.paired` the one paired with the
	 * mode shown, as a Matched Modes object's pairs step together (Brandon, 2026-11-14).
	 */
	const overlaid = $derived(
		view.paired && view.overlays?.length
			? overlay === null
				? null
				: Math.min(Math.max(0, mode), view.overlays.length - 1)
			: (overlay ?? null)
	);
	const shown = $derived(overlaid !== null && view.overlays ? view.overlays[overlaid] : undefined);
	const samples = $derived(motion ? sampleCount(motion) : 0);
	let speedIndex = $state(NORMAL_SPEED);
	/** The sample shown, for the scrubber and the time readout. */
	let sample = $state(0);

	/** The lowest and highest coordinate along each axis of the undeformed nodes and of any point layers. */
	function span(): { lo: number[]; hi: number[] } {
		return pointSpan([view.nodes, ...(view.points ?? []).map((layer) => layer.xyz), ...(view.segments ?? []).map((layer) => layer.xyz)]);
	}

	/** The deflection an amplitude of 1 draws: a share of the whole model's diagonal (`amplitudeUnit`), whatever the view is framed on. */
	const perAmplitude = $derived(amplitudeUnit(view));

	const peak = $derived(amplitude * perAmplitude);

	/** The model's extents along each axis, for the bounds box and its labels. */
	const extents = $derived.by(() => span());

	/** Display scaling of the model unit: meters shown as millimeters below one meter. */
	const display = $derived.by(() => {
		if (view.unit === 'm' && peak < 1) return { factor: 1000, unit: 'mm' };
		return { factor: 1, unit: view.unit };
	});
	/** The slider's top as the peak deflection there, in the display units. */
	const topPeak = $derived(amplitudeMax * perAmplitude * display.factor);

	// three.js objects (not reactive)
	let renderer: WebGLRenderer | null = null;
	let scene: Scene;
	let boundsBox: Box3Helper | null = null;
	let camera: StageCamera;
	let controls: TrackballControls;
	let geometry: BufferGeometry;
	let lineGeometry: BufferGeometry | null = null;
	/** The lines that lie on a face (the elements' edges), drawn dark over the surface. */
	let edgeGeometry: BufferGeometry | null = null;
	let shapeAttr: BufferAttribute;
	let shapeImagAttr: BufferAttribute;
	let colorAttr: BufferAttribute;
	let surface: Mesh;
	/** The tracelines and bar elements, the lines off the faces, drawn `LINE_WIDTH` wide. */
	let outline: LineSegments2 | null = null;
	let edges: LineSegments | null = null;
	let ghostSurface: Mesh;
	let ghostOutline: LineSegments | null = null;
	/** The view's `arrows`: a solid arrow at each DOF, in its axis's color, drawn still unless they `follow` nodes. */
	let dofArrows: InstancedMesh | null = null;
	/** Arrows that follow nodes: each one's place and its label's at rest, and how far each has gone. */
	let arrowRest: Matrix4[] | null = null;
	let labelRest: Float32Array | null = null;
	let arrowGone: Float32Array | null = null;
	/** The orientation axes, drawn in the corner of the canvas after the model. */
	let orientation: ReturnType<typeof triadScene> | null = null;
	/** The view's coordinate systems (`frames`), drawn as the gimbal is: X red, Y green, Z blue arrows. */
	let frameGroup: Group | null = null;
	function buildFrames() {
		if (!view.frames?.length) return;
		frameGroup = new Group();
		for (const frame of view.frames) {
			const origin = new Vector3().fromArray(frame.origin);
			frame.axes.forEach((axis, k) => {
				const dir = new Vector3().fromArray(axis).normalize();
				const head = frame.length * 0.22;
				const neck = origin.clone().addScaledVector(dir, frame.length - head);
				const shaft = new BufferGeometry().setFromPoints([origin, neck]);
				// drawn over the model, as the gimbal is: a system at a part's middle is inside it
				frameGroup!.add(new LineSegments(shaft, new LineBasicMaterial({ color: AXIS_COLORS[k], depthTest: false })));
				const cone = new Mesh(new ConeGeometry(head * 0.32, head, 16), new MeshBasicMaterial({ color: AXIS_COLORS[k], depthTest: false }));
				cone.position.copy(neck).addScaledVector(dir, head / 2);
				cone.quaternion.setFromUnitVectors(new Vector3(0, 1, 0), dir);
				frameGroup!.add(cone);
			});
		}
		frameGroup.traverse((o) => {
			o.frustumCulled = false;
			o.renderOrder = 5;
		});
		scene.add(frameGroup);
	}

	/** The view's `bodies`: sensor solids, each point taking its node's motion. */
	let bodies: Mesh | null = null;
	/** The view's `points` layers: the nodes no line or face is drawn through, which stay put. */
	let pointLayers: Points[] = [];
	/** The sprite a layer of `shape: 'sphere'` draws its points with, made on first use. */
	let ball: DataTexture | null = null;
	function ballTexture(): DataTexture {
		if (!ball) {
			ball = new DataTexture(sphereSprite(), 64, 64, RGBAFormat, UnsignedByteType);
			ball.magFilter = ball.minFilter = LinearFilter;
			ball.needsUpdate = true;
		}
		return ball;
	}
	/** The view's `segments` layers: free line segments, each layer in its own color, which stay put. */
	let segmentLayers: LineSegments2[] = [];
	let bodyShapeAttr: BufferAttribute | null = null;
	let bodyShapeImagAttr: BufferAttribute | null = null;
	let overlayGeometry: BufferGeometry | null = null;
	let overlayAttr: BufferAttribute;
	let overlayImagAttr: BufferAttribute;
	let overlaySurface: Mesh | null = null;
	let overlayOutline: LineSegments2 | null = null;
	let overlayEdges: LineSegments | null = null;
	/** The surfaces not in use, drawn muted over the model, when clicks leave surfaces out. */
	let mutedSurface: Mesh | null = null;
	/** The nodes picked and the one under the cursor. */
	let marks: Points | null = null;
	/** Every node as a dot, while clicks place points or pick nodes, so a node with no element still shows. */
	let dots: Points | null = null;
	/** The nodes no element draws, as dots that move with a mode or a motion. */
	let looseDots: Points | null = null;
	let leftOut: Points | null = null;
	/** A second set of places, drawn in their own color and not clicked (`pick.others`): a mate's other side, held and not. */
	let otherOn: Points | null = null;
	let otherOff: Points | null = null;
	let markGeometry: BufferGeometry | null = null;
	/** The elements in their own colors (`element_colors`), over the gray surface. */
	let elementColors: Mesh | null = null;
	let coloredLines: LineSegments | null = null;
	/** The faces of the elements colored by stress, a corner per vertex so each face keeps its element's color, moving with their nodes. */
	let stressMesh: Mesh | null = null;
	let stressShape: BufferAttribute | null = null;
	let stressShapeImag: BufferAttribute | null = null;
	let stressColor: BufferAttribute | null = null;
	/** Each element's summed tensor and its scalar at the instant drawn. */
	let stressTensors = new Float32Array(0);
	let stressValues = new Float32Array(0);
	/** The mode and point of its cycle the stress colors were last formed at, so a still frame forms them once. */
	let stressAt = '';
	/** The selectable elements' faces, not drawn, that a click in Select mode is matched against, and each triangle's element. */
	let elementPick: Mesh | null = null;
	let elementOwner: number[] = [];
	/** The faces and edges of the elements marked (`mark_sets` with `faces` and `edges`), drawn over the model. */
	let lit: Mesh | null = null;
	let litEdges: LineSegments | null = null;
	const materials: Material[] = [];
	/**
	 * The deflection's two parts, and for the surface's colors: the largest travel at the scale
	 * drawn (`uPeak`), the colormap as a texture (`uMap`), and whether to color by deflection at
	 * all (`uScalar`). Each node's color is its offset at this instant over the largest any node
	 * reaches, looked up per pixel, as the earlier toolset colored a mode: the whole colormap runs
	 * across a face, not a blend of its corners' colors, and the colors swing with the shape
	 * (Brandon, 2026-11-14).
	 */
	const uniforms = {
		uRe: { value: 0 },
		uIm: { value: 0 },
		uPeak: { value: 1 },
		uMap: { value: colormapTexture() },
		uScalar: { value: 0 }
	};
	let maxMag = 1;
	let raf = 0;
	let phase = paused ? PEAK_PHASE : 0;
	let lastTime = 0;
	let dirty = true;
	let frames = 0;
	let fpsWindowStart = 0;
	let resizeObs: ResizeObserver | null = null;
	/** The box the model is framed by: the drawn nodes with the bodies and frames around them. */
	let fitBox = new Box3();
	/** The way the view opens looking from, and which way is up: `view.home`'s (the geometry's own, or the one a recording asked for), else from the front right, Z up. */
	function homePose(): { dir: Vector3; up: Vector3 } {
		return poseOf(view.home);
	}
	/** Playback position in samples, fractional so a slow speed still advances. */
	let position = 0;
	let shownSample = -1;
	let moved = new Uint32Array(0);

	/** The colormap as a 256-step texture, read in sRGB so the shader gets linear colors. */
	function colormapTexture(): DataTexture {
		const texture = new DataTexture(colormapBytes(256), 256, 1, RGBAFormat, UnsignedByteType);
		texture.colorSpace = SRGBColorSpace;
		texture.magFilter = LinearFilter;
		texture.minFilter = LinearFilter;
		texture.needsUpdate = true;
		return texture;
	}

	/**
	 * Inject the deformation into a built-in material's vertex shader; with `scalar`, color the
	 * fragments by the deflection at this instant (`uniforms`) in place of the vertex colors.
	 */
	function displaced<M extends Material>(material: M, scalar = false): M {
		material.onBeforeCompile = (shader) => {
			shader.uniforms.uRe = uniforms.uRe;
			shader.uniforms.uIm = uniforms.uIm;
			shader.vertexShader = shader.vertexShader
				.replace(
					'#include <common>',
					'#include <common>\nattribute vec3 shape;\nattribute vec3 shapeImag;\nuniform float uRe;\nuniform float uIm;' +
						(scalar ? '\nuniform float uPeak;\nvarying float vTravel;' : '')
				)
				.replace(
					'#include <begin_vertex>',
					'#include <begin_vertex>\nvec3 offsetNow = shape * uRe + shapeImag * uIm;\ntransformed += offsetNow;' +
						(scalar ? '\nvTravel = length(offsetNow) / uPeak;' : '')
				);
			if (!scalar) return;
			shader.uniforms.uPeak = uniforms.uPeak;
			shader.uniforms.uMap = uniforms.uMap;
			shader.uniforms.uScalar = uniforms.uScalar;
			shader.fragmentShader = shader.fragmentShader
				.replace('#include <common>', '#include <common>\nuniform sampler2D uMap;\nuniform float uScalar;\nvarying float vTravel;')
				.replace(
					'#include <color_fragment>',
					'#include <color_fragment>\nif (uScalar > 0.5) diffuseColor.rgb = texture2D(uMap, vec2(clamp(vTravel, 0.0, 1.0), 0.5)).rgb;'
				);
		};
		material.customProgramCacheKey = () => (scalar ? 'sds-displaced-scalar' : 'sds-displaced');
		materials.push(material);
		return material;
	}

	function plain<M extends Material>(material: M): M {
		materials.push(material);
		return material;
	}

	function srgbToLinear(c: number) {
		return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
	}

	/** The color of a node at `t` of the scale, or the surface's one color when coloring is off. */
	function paint(colors: Float32Array, n: number, t: number, rgb: [number, number, number]) {
		if (colored && !stressShown) colormap(t, rgb);
		else {
			rgb[0] = 0.62;
			rgb[1] = 0.66;
			rgb[2] = 0.72;
		}
		colors[3 * n] = srgbToLinear(rgb[0]);
		colors[3 * n + 1] = srgbToLinear(rgb[1]);
		colors[3 * n + 2] = srgbToLinear(rgb[2]);
	}

	/** The caller's own node colors, over whatever the shape or the motion painted. */
	function paintColors() {
		if (!renderer || !colors) return;
		const out = colorAttr.array as Float32Array;
		const n = Math.min(out.length, colors.length);
		for (let i = 0; i < n; i++) out[i] = srgbToLinear(colors[i]);
		colorAttr.needsUpdate = true;
		dirty = true;
	}

	function loadMode() {
		if (renderer && !current) paintColors();
		if (!renderer || !current) return;
		const re = current.shape;
		const im = current.shape_imag;
		(shapeAttr.array as Float32Array).set(re);
		if (im) (shapeImagAttr.array as Float32Array).set(im);
		else (shapeImagAttr.array as Float32Array).fill(0);
		const travel = new Float32Array(re.length / 3);
		maxMag = nodeTravel(re, im, travel) || 1;
		const far = furthest(travel);
		truth = view.true_shape && far >= 0 ? { peak: travel[far], node: far, travel } : null;
		const colors = colorAttr.array as Float32Array;
		const rgb: [number, number, number] = [0, 0, 0];
		for (let n = 0; n < travel.length; n++) paint(colors, n, travel[n] / maxMag, rgb);
		shapeAttr.needsUpdate = true;
		shapeImagAttr.needsUpdate = true;
		colorAttr.needsUpdate = true;
		followBodies(true);
		followStress(true);
		stressAt = '';
		dirty = true;
		paintColors();
	}

	/** Give the stress faces' corners their nodes' offsets: the real part, and the imaginary too when `both`. */
	function followStress(both: boolean) {
		if (!stress || !stressShape || !stressShapeImag) return;
		followed(shapeAttr.array as Float32Array, stress.triangles, stressShape.array as Float32Array);
		stressShape.needsUpdate = true;
		if (both) {
			followed(shapeImagAttr.array as Float32Array, stress.triangles, stressShapeImag.array as Float32Array);
			stressShapeImag.needsUpdate = true;
		}
	}

	/** The top of the color scale: the motion's, or the mode's shown. */
	function stressMax(): number {
		if (!stress) return 1;
		return motion ? stress.max[0] : (stress.max[Math.min(Math.max(0, mode), stress.max.length - 1)] ?? stress.max[0]);
	}

	/** Color each stress face by its element's scalar now (`stressValues`), on the scale stated or found. */
	function paintStress() {
		if (!stress || !stressColor) return;
		const out = stressColor.array as Float32Array;
		const max = stressMax();
		const isSigned = signed(stress.scalar);
		const rgb: [number, number, number] = [0, 0, 0];
		for (let f = 0; f < stress.owner.length; f++) {
			colormap(scaleAt(stressValues[stress.owner[f]], max, isSigned), rgb);
			const r = srgbToLinear(rgb[0]);
			const g = srgbToLinear(rgb[1]);
			const b = srgbToLinear(rgb[2]);
			for (let c = 0; c < 3; c++) {
				out[9 * f + 3 * c] = r;
				out[9 * f + 3 * c + 1] = g;
				out[9 * f + 3 * c + 2] = b;
			}
		}
		stressColor.needsUpdate = true;
		dirty = true;
	}

	/** Carry the arrows that follow nodes, and their labels, to where those nodes are now. */
	function rideArrows() {
		const follow = view.arrows?.follow;
		if (!follow || !dofArrows || !arrowRest || !labelRest || !labelAt || !arrowGone) return;
		riddenOffsets(follow, shapeAttr.array, shapeImagAttr.array, uniforms.uRe.value, uniforms.uIm.value, arrowGone);
		moveArrows(dofArrows, arrowRest, arrowGone);
		for (let i = 0; i < labelAt.length; i++) labelAt[i] = labelRest[i] + arrowGone[i];
	}

	/** Give the bodies their nodes' offsets: the real part, and the imaginary too when `both`. */
	function followBodies(both: boolean) {
		if (!view.bodies || !bodyShapeAttr || !bodyShapeImagAttr) return;
		followed(shapeAttr.array as Float32Array, view.bodies.follow, bodyShapeAttr.array as Float32Array);
		bodyShapeAttr.needsUpdate = true;
		if (both) {
			followed(shapeImagAttr.array as Float32Array, view.bodies.follow, bodyShapeImagAttr.array as Float32Array);
			bodyShapeImagAttr.needsUpdate = true;
		}
	}

	/**
	 * Load the chosen overlay, rotated by its pair's phase and scaled so its largest travel is the
	 * mode's, or hide it when none is chosen.
	 */
	function loadOverlay() {
		if (!renderer || !overlaySurface) return;
		const o = shown;
		const visible = !!o && !!current;
		overlaySurface.visible = visible;
		if (overlayOutline) overlayOutline.visible = visible;
		if (overlayEdges) overlayEdges.visible = visible;
		dirty = true;
		if (!o || !current) return;
		const columns = view.overlays!.length;
		const phi = view.overlay_phase ? view.overlay_phase[Math.min(mode, view.modes.length - 1) * columns + overlaid!] : 0;
		alignedShape(o.shape, o.shape_imag, phi, maxMag, overlayAttr.array as Float32Array, overlayImagAttr.array as Float32Array);
		overlayAttr.needsUpdate = true;
		overlayImagAttr.needsUpdate = true;
	}

	/** Ready the buffers for measured motion: every node at rest and colored as such. */
	function loadMotion() {
		if (!renderer || !motion) return;
		maxMag = motion.peak || 1;
		moved = movedNodes(motion);
		(shapeAttr.array as Float32Array).fill(0);
		(shapeImagAttr.array as Float32Array).fill(0);
		const colors = colorAttr.array as Float32Array;
		const rgb: [number, number, number] = [0, 0, 0];
		for (let n = 0; n < colors.length / 3; n++) paint(colors, n, 0, rgb);
		shapeImagAttr.needsUpdate = true;
		followBodies(true);
		shownSample = -1;
		showSample(Math.floor(position));
	}

	/** Write sample k's offsets and the moved nodes' colors. */
	function showSample(k: number) {
		if (!motion) return;
		const offsets = shapeAttr.array as Float32Array;
		writeFrame(motion, k, moved, offsets);
		const colors = colorAttr.array as Float32Array;
		const rgb: [number, number, number] = [0, 0, 0];
		for (const n of moved) paint(colors, n, Math.hypot(offsets[3 * n], offsets[3 * n + 1], offsets[3 * n + 2]) / maxMag, rgb);
		shapeAttr.needsUpdate = true;
		colorAttr.needsUpdate = true;
		followBodies(false);
		if (stressMesh && stress && motion.modes) {
			followStress(false);
			motionTensors(stress, motion.values, samples, k, stressTensors);
			scalars(stressTensors, stress.scalar, stressValues);
			paintStress();
		}
		shownSample = k;
		sample = k;
		dirty = true;
		if (playhead) playheads.set(playhead, motion.start + k * motion.step, paneId);
	}

	/** Move playback to sample k, as the scrubber does. */
	function seek(k: number) {
		position = Math.min(Math.max(0, k), samples - 1);
	}

	function applyTheme() {
		if (!renderer) return;
		const ghostColor = new Color(cssVar('--text-3'));
		const lineColor = new Color(cssVar('--text-2'));
		(ghostSurface.material as MeshBasicMaterial).color = ghostColor;
		if (ghostOutline) (ghostOutline.material as LineBasicMaterial).color = ghostColor;
		if (outline) (outline.material as LineMaterial).color = lineColor;
		if (mutedSurface) (mutedSurface.material as MeshBasicMaterial).color = new Color(cssVar('--bg-4'));
		if (marks) (marks.material as PointsMaterial).color = new Color(cssVar('--blue-2'));
		// the theme's text color, which stands out on an element of any palette color
		if (lit) (lit.material as MeshBasicMaterial).color = new Color(cssVar('--text-1'));
		if (litEdges) (litEdges.material as LineBasicMaterial).color = new Color(cssVar('--text-1'));
		// beside a second set of places, the ones a click picks wear the accent
		if (dots) (dots.material as PointsMaterial).color = new Color(cssVar(view.pick?.others ? '--accent' : '--text-2'));
		if (leftOut) (leftOut.material as PointsMaterial).color = new Color(cssVar('--text-2'));
		// the colormap starts further in on the dark theme: the shader's copy is made again
		uniforms.uMap.value.dispose();
		uniforms.uMap.value = colormapTexture();
		if (stressMesh) paintStress();
		dirty = true;
	}

	function resetView() {
		if (!renderer) return;
		const { dir, up } = homePose();
		const { target, distance } = homeFit(view.home, fitBox, centre, dir, up, camera.fov, camera.aspect);
		controls.target.copy(target);
		camera.position.copy(target).addScaledVector(dir, distance);
		camera.up.copy(up);
		controls.update();
		dirty = true;
	}

	const centre = new Vector3();
	/** The model's size as this view framed it, kept with its camera. */
	let framedRadius = 0;

	function init() {
		try {
			// the drawing is kept after each frame so a printed report can capture the canvas
			renderer = new WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'high-performance', preserveDrawingBuffer: true });
		} catch {
			failure = 'The 3-D view needs WebGL, which is not available in this browser.';
			return;
		}
		renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
		renderer.setClearColor(0x000000, 0);
		canvasHost.appendChild(renderer.domElement);
		renderer.domElement.addEventListener('webglcontextlost', (e) => {
			e.preventDefault();
			failure = 'The graphics context was lost. Switch workspaces and back to rebuild the view.';
		});

		scene = new Scene();
		camera = new StageCamera(32, 1, 0.001, 1000);
		camera.up.copy(homePose().up);

		// Geometry: one position buffer shared by the surface, outline and ghosts.
		geometry = new BufferGeometry();
		const position = new BufferAttribute(view.nodes, 3);
		shapeAttr = new BufferAttribute(new Float32Array(view.nodes.length), 3);
		shapeImagAttr = new BufferAttribute(new Float32Array(view.nodes.length), 3);
		// a neutral gray until a mode or a motion colors the nodes: a geometry on its own is not
		// at the bottom of the colormap, which reads as black on a dark background
		colorAttr = new BufferAttribute(new Float32Array(view.nodes.length).fill(srgbToLinear(REST_GRAY)), 3);
		geometry.setAttribute('position', position);
		geometry.setAttribute('shape', shapeAttr);
		geometry.setAttribute('shapeImag', shapeImagAttr);
		geometry.setAttribute('color', colorAttr);
		// no triangles is no surface: unindexed, every three points would be drawn as one
		// (a coordinate system's axes filled in as a gray wedge)
		geometry.setIndex(new BufferAttribute(view.triangles ?? new Uint32Array(0), 1));
		geometry.computeBoundingSphere();
		const sphere = geometry.boundingSphere!.clone();
		const others: Box3[] = [];
		if (view.bodies && view.bodies.nodes.length) {
			// bodies drawn in their own color (a solid being edited) are framed too, alone or not
			others.push(new Box3().setFromBufferAttribute(new BufferAttribute(view.bodies.nodes, 3)));
		}
		for (const layer of view.points ?? []) {
			// points are framed with the model, or alone when nothing else is drawn
			if (layer.xyz.length) others.push(new Box3().setFromBufferAttribute(new BufferAttribute(layer.xyz, 3)));
		}
		for (const layer of view.segments ?? []) {
			if (layer.xyz.length) others.push(new Box3().setFromBufferAttribute(new BufferAttribute(layer.xyz, 3)));
		}
		for (const frame of view.frames ?? []) {
			// a coordinate system's arrows, framed with the model
			const box = new Box3().setFromCenterAndSize(new Vector3().fromArray(frame.origin), new Vector3(0, 0, 0));
			for (const axis of frame.axes) box.expandByPoint(new Vector3().fromArray(axis).multiplyScalar(frame.length).add(new Vector3().fromArray(frame.origin)));
			others.push(box);
		}
		fitBox = view.nodes.length ? new Box3().setFromBufferAttribute(position) : (others.shift() ?? new Box3(new Vector3(), new Vector3()));
		if (others.length || !view.nodes.length) {
			// with no nodes the box is the first of the others, and the sphere is that box's
			for (const other of others) fitBox.union(other);
			fitBox.getBoundingSphere(sphere);
		}
		centre.copy(sphere.center);
		const radius = Math.max(sphere.radius, 1e-6);
		framedRadius = radius;
		camera.near = radius / 100;
		camera.far = radius * 100;
		camera.updateProjectionMatrix();

		const { lo: spanLo, hi: spanHi } = span();
		boundsBox = new Box3Helper(new Box3(new Vector3().fromArray(spanLo), new Vector3().fromArray(spanHi)), 0x8b949e);
		boundsBox.visible = bounds;
		scene.add(boundsBox);

		// the faces a little back, so the elements' edges drawn on them win the depth test
		surface = new Mesh(
			geometry,
			displaced(new MeshLambertMaterial({ vertexColors: true, side: DoubleSide, flatShading: true, polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1 }), true)
		);
		surface.frustumCulled = false;
		scene.add(surface);

		ghostSurface = new Mesh(
			geometry,
			plain(new MeshBasicMaterial({ transparent: true, opacity: 0.1, depthWrite: false, side: DoubleSide }))
		);
		ghostSurface.visible = false;
		ghostSurface.renderOrder = 2;
		scene.add(ghostSurface);

		if (view.overlays?.length) {
			// the same nodes and faces, moved by the overlay's own shape attributes; or, when the
			// overlays are a second geometry's shapes, that geometry's own faces and lines
			const own = view.overlay_triangles !== undefined || view.overlay_lines !== undefined;
			const faces = own ? view.overlay_triangles : view.triangles;
			const edges = own ? view.overlay_lines : view.lines;
			overlayAttr = new BufferAttribute(new Float32Array(view.nodes.length), 3);
			overlayImagAttr = new BufferAttribute(new Float32Array(view.nodes.length), 3);
			overlayGeometry = new BufferGeometry();
			overlayGeometry.setAttribute('position', position);
			overlayGeometry.setAttribute('shape', overlayAttr);
			overlayGeometry.setAttribute('shapeImag', overlayImagAttr);
			// with no faces there is nothing for the surface to draw: an empty index, not every third node
			overlayGeometry.setIndex(new BufferAttribute(faces ?? new Uint32Array(0), 1));
			overlaySurface = new Mesh(
				overlayGeometry,
				displaced(new MeshBasicMaterial({ color: OVERLAY_COLOR, transparent: true, opacity: 0.45, depthWrite: false, side: DoubleSide }))
			);
			overlaySurface.frustumCulled = false;
			overlaySurface.renderOrder = 3;
			overlaySurface.visible = false;
			scene.add(overlaySurface);
			if (edges && edges.length) {
				// its tracelines and bars as wide as the mode's; the edges on its faces stay thin
				const { onFaces, apart } = splitOnFaces(edges, faces);
				if (apart.length) {
					overlayOutline = wideLines(apart, view.nodes, overlayAttr, overlayImagAttr, uniforms, { color: OVERLAY_COLOR });
					materials.push(overlayOutline.material);
					overlayOutline.visible = false;
					scene.add(overlayOutline);
				}
				if (onFaces.length) {
					const g = new BufferGeometry();
					g.setAttribute('position', position);
					g.setAttribute('shape', overlayAttr);
					g.setAttribute('shapeImag', overlayImagAttr);
					g.setIndex(new BufferAttribute(onFaces, 1));
					overlayEdges = new LineSegments(g, displaced(new LineBasicMaterial({ color: OVERLAY_COLOR })));
					overlayEdges.frustumCulled = false;
					overlayEdges.visible = false;
					scene.add(overlayEdges);
				}
			}
		}

		if (view.arrows && view.arrows.axes.length) {
			// DOF arrows: solids that stay put while the model moves, each in its axis's color
			dofArrows = arrowMesh(view.arrows);
			scene.add(dofArrows);
			labelAt = labelPoints(view.arrows);
			if (view.arrows.follow) {
				// arrows that ride their nodes (a force on the node it pushes): where each rests
				arrowRest = arrowMatrices(view.arrows.tails, view.arrows.directions, view.arrows.lengths ?? view.arrows.length);
				labelRest = labelAt.slice();
				arrowGone = new Float32Array(labelAt.length);
			}
		}
		orientation = triadScene();

		if (view.bodies && view.bodies.triangles.length) {
			// sensor bodies: solids in their own colors, each point moving with its node
			const { nodes: bn, triangles: bt, colors: bc, follow } = view.bodies;
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(bn, 3));
			bodyShapeAttr = new BufferAttribute(new Float32Array(follow.length * 3), 3);
			bodyShapeImagAttr = new BufferAttribute(new Float32Array(follow.length * 3), 3);
			g.setAttribute('shape', bodyShapeAttr);
			g.setAttribute('shapeImag', bodyShapeImagAttr);
			const linear = new Float32Array(bc.length);
			for (let i = 0; i < bc.length; i++) linear[i] = srgbToLinear(bc[i] / 255);
			g.setAttribute('color', new BufferAttribute(linear, 3));
			g.setIndex(new BufferAttribute(bt, 1));
			bodies = new Mesh(g, displaced(new MeshLambertMaterial({ vertexColors: true, side: DoubleSide, flatShading: true })));
			bodies.frustumCulled = false;
			scene.add(bodies);
		}

		for (const layer of view.points ?? []) {
			// free points, each in its own color, at one size on screen however far away
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(layer.xyz, 3));
			g.setAttribute('color', new BufferAttribute(linearColors(layer.colors), 3));
			const sphere = layer.shape === 'sphere' ? { map: ballTexture(), alphaTest: 0.5 } : {};
			const cloud = new Points(g, plain(new PointsMaterial({ size: layer.size, sizeAttenuation: false, vertexColors: true, ...sphere })));
			cloud.frustumCulled = false;
			pointLayers.push(cloud);
			scene.add(cloud);
		}

		for (const layer of view.segments ?? []) {
			// free segments, a projection's node pairs: drawn over the surface, so a pair inside a
			// shell or under a face still shows
			const [r, gr, b] = layer.color.map((c) => srgbToLinear(c / 255));
			const drawn = fixedWideLines(layer.xyz, new Color(r, gr, b));
			plain(drawn.material as Material);
			segmentLayers.push(drawn);
			scene.add(drawn);
		}

		if (view.lines && view.lines.length) {
			// a line along a face's side is an element's edge, drawn dark on the surface as the
			// earlier toolset drew them; a beam or a marker keeps the line color, which reads
			// against the background (Brandon, 2026-11-11)
			const { onFaces, apart } = splitOnFaces(view.lines, view.triangles);
			const linked = (index: Uint32Array) => {
				const g = new BufferGeometry();
				g.setAttribute('position', position);
				g.setAttribute('shape', shapeAttr);
				g.setAttribute('shapeImag', shapeImagAttr);
				g.setIndex(new BufferAttribute(index, 1));
				return g;
			};
			lineGeometry = linked(view.lines);
			if (apart.length) {
				// colored by deflection as the faces are, so a geometry of tracelines alone shows a mode's colors
				outline = wideLines(apart, view.nodes, shapeAttr, shapeImagAttr, uniforms, { transparent: true, opacity: 0.9, scalar: uniforms });
				materials.push(outline.material);
				scene.add(outline);
			}
			if (onFaces.length) {
				edgeGeometry = linked(onFaces);
				edges = new LineSegments(edgeGeometry, displaced(new LineBasicMaterial({ color: EDGE_COLOR, transparent: true, opacity: 0.55 })));
				edges.frustumCulled = false;
				scene.add(edges);
			}
			ghostOutline = new LineSegments(
				lineGeometry,
				plain(new LineBasicMaterial({ transparent: true, opacity: 0.55, depthWrite: false }))
			);
			ghostOutline.visible = false;
			scene.add(ghostOutline);
		}

		if (view.pick?.target === 'faces' && view.pick.faces && view.triangles) {
			const kept = new Set(view.pick.kept ?? []);
			const muted: number[] = [];
			view.pick.faces.forEach((owner, t) => {
				if (!kept.has(owner)) muted.push(view.triangles![3 * t], view.triangles![3 * t + 1], view.triangles![3 * t + 2]);
			});
			if (muted.length) {
				const g = new BufferGeometry();
				g.setAttribute('position', position);
				g.setIndex(muted);
				mutedSurface = new Mesh(
					g,
					plain(new MeshBasicMaterial({ side: DoubleSide, polygonOffset: true, polygonOffsetFactor: -1, polygonOffsetUnits: -1 }))
				);
				mutedSurface.frustumCulled = false;
				scene.add(mutedSurface);
			}
		}
		const loose = view.modes.length || view.motion ? looseRows(view.nodes.length / 3, view.triangles, view.lines) : null;
		if (loose?.length && !view.pick) {
			// a measured point beside a few elements: no face or line carries its motion, so it
			// is a dot, deformed and colored as the faces are
			const g = new BufferGeometry();
			g.setAttribute('position', position);
			g.setAttribute('shape', shapeAttr);
			g.setAttribute('shapeImag', shapeImagAttr);
			g.setAttribute('color', colorAttr);
			g.setIndex(new BufferAttribute(loose, 1));
			looseDots = new Points(g, displaced(new PointsMaterial({ size: 6, sizeAttenuation: false, vertexColors: true })));
			looseDots.frustumCulled = false;
			scene.add(looseDots);
		}
		if (view.pick && view.pick.target !== 'faces') {
			const g = new BufferGeometry();
			g.setAttribute('position', position);
			const off = view.pick.off ?? 0;
			g.setDrawRange(0, (view.pick.ids?.length ?? view.nodes.length / 3) - off);
			// marked places show through the model, since a seam runs inside a solid
			const places = view.pick.off !== undefined;
			// marked places are drawn with the transparent layers, so render order alone puts them over a second set
			dots = new Points(g, plain(new PointsMaterial({ size: places ? 7 : 4, sizeAttenuation: false, depthTest: !places, transparent: places })));
			if (places) dots.renderOrder = 4;
			dots.frustumCulled = false;
			scene.add(dots);
			if (off) {
				// the places left out: still there to click, and dim so they read as out
				const dim = new BufferGeometry();
				dim.setAttribute('position', position);
				dim.setDrawRange((view.pick.ids?.length ?? 0) - off, off);
				leftOut = new Points(dim, plain(new PointsMaterial({ size: 6, sizeAttenuation: false, transparent: true, opacity: 0.35, depthTest: false })));
				leftOut.renderOrder = 4;
				leftOut.frustumCulled = false;
				scene.add(leftOut);
			}
			const [held, notHeld] = view.pick.others ?? [0, 0];
			const start = view.pick.ids?.length ?? 0;
			const layer = (from: number, count: number, size: number, alpha: number): Points | null => {
				if (!count) return null;
				const g2 = new BufferGeometry();
				g2.setAttribute('position', position);
				g2.setDrawRange(from, count);
				const points = new Points(g2, plain(new PointsMaterial({ color: OVERLAY_COLOR, size, sizeAttenuation: false, transparent: true, opacity: alpha, depthTest: false })));
				// under the places a click picks, which sit on them where the two sides coincide
				points.renderOrder = 3;
				points.frustumCulled = false;
				scene.add(points);
				return points;
			};
			otherOn = layer(start, held, 9, 0.9);
			otherOff = layer(start + held, notHeld, 8, 0.3);
		}
		if (view.pick?.target === 'nodes' || (view.marks && view.node_ids) || view.mark_sets?.length) {
			markGeometry = new BufferGeometry();
			markGeometry.setAttribute('position', new BufferAttribute(new Float32Array(0), 3));
			marks = new Points(markGeometry, plain(new PointsMaterial({ size: 9, sizeAttenuation: false, depthTest: false })));
			marks.renderOrder = 5;
			marks.frustumCulled = false;
			scene.add(marks);
		}
		if (view.element_colors?.triangles.length) {
			const { triangles, triangle_colors } = view.element_colors;
			// a triangle a color: each corner its own vertex, so neighbors of another color keep theirs
			const xyz = new Float32Array(3 * triangles.length);
			const rgb = new Float32Array(3 * triangles.length);
			for (let v = 0; v < triangles.length; v++) {
				xyz.set(view.nodes.subarray(3 * triangles[v], 3 * triangles[v] + 3), 3 * v);
				const t = Math.floor(v / 3);
				for (let c = 0; c < 3; c++) rgb[3 * v + c] = srgbToLinear(triangle_colors[3 * t + c] / 255);
			}
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(xyz, 3));
			g.setAttribute('color', new BufferAttribute(rgb, 3));
			elementColors = new Mesh(g, plain(new MeshLambertMaterial({ vertexColors: true, side: DoubleSide, flatShading: true })));
			elementColors.frustumCulled = false;
			scene.add(elementColors);
		}
		if (view.element_colors?.lines.length) {
			const { lines, line_colors } = view.element_colors;
			const xyz = new Float32Array(3 * lines.length);
			const rgb = new Float32Array(3 * lines.length);
			for (let v = 0; v < lines.length; v++) {
				xyz.set(view.nodes.subarray(3 * lines[v], 3 * lines[v] + 3), 3 * v);
				const l = Math.floor(v / 2);
				for (let c = 0; c < 3; c++) rgb[3 * v + c] = srgbToLinear(line_colors[3 * l + c] / 255);
			}
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(xyz, 3));
			g.setAttribute('color', new BufferAttribute(rgb, 3));
			coloredLines = new LineSegments(g, plain(new LineBasicMaterial({ vertexColors: true })));
			coloredLines.frustumCulled = false;
			scene.add(coloredLines);
		}
		if (stress?.triangles.length) {
			// each face its element's color: every corner its own vertex, riding its node's offset
			const { triangles } = stress;
			const xyz = new Float32Array(3 * triangles.length);
			for (let v = 0; v < triangles.length; v++) xyz.set(view.nodes.subarray(3 * triangles[v], 3 * triangles[v] + 3), 3 * v);
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(xyz, 3));
			stressShape = new BufferAttribute(new Float32Array(xyz.length), 3);
			stressShapeImag = new BufferAttribute(new Float32Array(xyz.length), 3);
			stressColor = new BufferAttribute(new Float32Array(xyz.length).fill(srgbToLinear(REST_GRAY)), 3);
			g.setAttribute('shape', stressShape);
			g.setAttribute('shapeImag', stressShapeImag);
			g.setAttribute('color', stressColor);
			// drawn just in front of the surface they lie on, so the two never fight over a pixel
			stressMesh = new Mesh(
				g,
				displaced(
					new MeshLambertMaterial({ vertexColors: true, side: DoubleSide, flatShading: true, polygonOffset: true, polygonOffsetFactor: -1, polygonOffsetUnits: -1 })
				)
			);
			stressMesh.frustumCulled = false;
			scene.add(stressMesh);
			stressTensors = new Float32Array(stress.elements * COMPONENTS);
			stressValues = new Float32Array(stress.elements);
		}
		const selectable = view.mark_sets?.find((set) => set.clicks);
		if (selectable?.faces) {
			const { index, owner } = setTriangles(selectable);
			const g = new BufferGeometry();
			g.setAttribute('position', new BufferAttribute(view.nodes, 3));
			g.setIndex(index);
			elementPick = new Mesh(g, plain(new MeshBasicMaterial({ side: DoubleSide })));
			elementPick.visible = false;
			elementOwner = owner;
		}
		if (view.mark_sets?.some((set) => set.faces || set.edges)) {
			// over the model and through it, so an element inside a solid shows when its row is selected
			const at = new BufferAttribute(view.nodes, 3);
			const faces = new BufferGeometry();
			faces.setAttribute('position', at);
			faces.setIndex([]);
			lit = new Mesh(faces, plain(new MeshBasicMaterial({ side: DoubleSide, transparent: true, opacity: 0.6, depthTest: false, depthWrite: false })));
			lit.renderOrder = 4;
			lit.frustumCulled = false;
			scene.add(lit);
			const lines = new BufferGeometry();
			lines.setAttribute('position', at);
			lines.setIndex([]);
			litEdges = new LineSegments(lines, plain(new LineBasicMaterial({ depthTest: false })));
			litEdges.renderOrder = 4;
			litEdges.frustumCulled = false;
			scene.add(litEdges);
		}

		// A headlight that follows the camera keeps shading even while orbiting.
		scene.add(new AmbientLight(0xffffff, 1.05));
		const head = new DirectionalLight(0xffffff, 2.1);
		head.position.set(0.45, 0.9, 1);
		camera.add(head);
		scene.add(camera);

		controls = new TrackballControls(camera, renderer.domElement);
		// ahead of the camera's own listener and of every click the view takes
		canvasHost.addEventListener('pointerdown', pressCube, { capture: true });
		controls.zoomSpeed = 0.9;
		controls.addEventListener('change', () => (dirty = true));

		// the pane's shape first: the fit depends on it
		resize();
		const pose = kept && stillFramed(kept.radius, sphere.radius) ? kept : undefined;
		if (pose) {
			camera.position.fromArray(pose.position);
			camera.up.fromArray(pose.up);
			controls.target.fromArray(pose.target);
			// the camera kept from the last view may stand farther off than this one's own
			// depth reaches: the model must not fall past the far plane
			const reach = camera.position.distanceTo(centre) + Math.max(sphere.radius, 1e-6);
			if (reach * 2 > camera.far) {
				camera.far = reach * 2;
				camera.updateProjectionMatrix();
			}
			controls.update();
		} else resetView();
		buildFrames();
		buildGizmo();
		applyTheme();
		loadMode();
		loadOverlay();
		loadMotion();

		resizeObs = new ResizeObserver(resize);
		resizeObs.observe(canvasHost);
		resize();

		lastTime = performance.now();
		fpsWindowStart = lastTime;
		raf = requestAnimationFrame(loop);
	}

	function resize() {
		if (!renderer) return;
		const w = Math.max(1, canvasHost.clientWidth);
		const h = Math.max(1, canvasHost.clientHeight);
		renderer.setSize(w, h, false);
		renderer.domElement.style.width = '100%';
		renderer.domElement.style.height = '100%';
		camera.aspect = w / h;
		camera.updateProjectionMatrix();
		dirty = true;
	}

	const tmp = new Vector3();
	const corner = new Vector3();
	/** Place the box's ticks, values and titles on the picture, on the edge of each axis that lies outermost; nothing while the axes are off. */
	/** Past this many arrows the labels are not written: they would cover the model. */
	const LABEL_LIMIT = 600;
	/** Write each DOF arrow's label at its free end; nothing while the labels are off. */
	function updateLabels() {
		if (!labelsSvg) return;
		const labels = view.arrows?.labels;
		if (!dofLabels || !labelAt || !labels || labels.length > LABEL_LIMIT) {
			if (labelsSvg.firstChild) labelsSvg.replaceChildren();
			return;
		}
		const w = Math.max(1, canvasHost.clientWidth);
		const h = Math.max(1, canvasHost.clientHeight);
		labelsSvg.setAttribute('viewBox', `0 0 ${w} ${h}`);
		let drawn = '';
		for (const { x, y, text } of labelPlaces(labelAt, labels, toScreen, w, h)) {
			drawn += `<text x="${x.toFixed(1)}" y="${y.toFixed(1)}">${escapeText(text)}</text>`;
		}
		labelsSvg.innerHTML = drawn;
	}
	/** A point of the model in normalized device coordinates, through the camera. */
	function toScreen(x: number, y: number, z: number): [number, number, number] {
		corner.set(x, y, z).project(camera);
		return [corner.x, corner.y, corner.z];
	}
	/** Past this many nodes the numbers are not offered: every node is projected on each frame the view moves. */
	const NUMBERED_MODEL = 300_000;
	/** Write each node's number beside it, on the nodes in the picture; nothing while they are off or too many. */
	function updateNumbers() {
		if (!numbersSvg) return;
		const ids = view.node_ids;
		const all = numbersShown && !!ids && ids.length <= NUMBERED_MODEL;
		const under = marking && hoverNode !== null && ids && hoverNode < ids.length ? hoverNode : null;
		if (!ids || (!all && under === null)) {
			if (numbersSvg.firstChild) numbersSvg.replaceChildren();
			if (tooManyNumbers) tooManyNumbers = false;
			return;
		}
		const w = Math.max(1, canvasHost.clientWidth);
		const h = Math.max(1, canvasHost.clientHeight);
		// each number rides its node as the shape moves it, as a following arrow does
		const real = shapeAttr?.array ?? [];
		const imag = shapeImagAttr?.array ?? [];
		const re = uniforms.uRe.value;
		const im = uniforms.uIm.value;
		const place = (n: number): [number, number, boolean] => {
			const [x, y, z] = nodeNow(view.nodes, real, imag, re, im, n);
			corner.set(x, y, z).project(camera);
			return [((corner.x + 1) / 2) * w, ((1 - corner.y) / 2) * h, corner.z > -1 && corner.z < 1];
		};
		let drawn = '';
		let rows: number[] | null = [];
		if (all) {
			const count = ids.length;
			const screen = new Float32Array(2 * count);
			const visible = new Array<boolean>(count);
			for (let n = 0; n < count; n++) [screen[2 * n], screen[2 * n + 1], visible[n]] = place(n);
			rows = numbered(screen, visible, count, w, h);
			for (const n of rows ?? []) if (n !== under) drawn += `<text x="${(screen[2 * n] + 5).toFixed(1)}" y="${(screen[2 * n + 1] - 5).toFixed(1)}">${ids[n]}</text>`;
		}
		if (tooManyNumbers !== (rows === null)) tooManyNumbers = rows === null;
		if (under !== null) {
			// the node under the pointer, whatever else is written
			const [x, y] = place(under);
			drawn += `<text class="under" x="${(x + 6).toFixed(1)}" y="${(y - 6).toFixed(1)}">${ids[under]}</text>`;
		}
		numbersSvg.setAttribute('viewBox', `0 0 ${w} ${h}`);
		numbersSvg.innerHTML = drawn;
	}
	const escapeText = (text: string) => text.replace(/[&<>]/g, (c) => (c === '&' ? '&amp;' : c === '<' ? '&lt;' : '&gt;'));

	function updateAxes() {
		if (!axesSvg) return;
		if (!bounds || !boundsBox) {
			if (axesSvg.firstChild) axesSvg.replaceChildren();
			return;
		}
		const w = Math.max(1, canvasHost.clientWidth);
		const h = Math.max(1, canvasHost.clientHeight);
		axesSvg.setAttribute('viewBox', `0 0 ${w} ${h}`);
		const { lo, hi } = extents;
		const onPicture = (): Point => ({ x: ((corner.x + 1) / 2) * w, y: ((1 - corner.y) / 2) * h });
		const corners: Point[] = [];
		for (let i = 0; i < 8; i++) {
			corner.set(i & 1 ? hi[0] : lo[0], i & 2 ? hi[1] : lo[1], i & 4 ? hi[2] : lo[2]).project(camera);
			corners.push(onPicture());
		}
		corner.set((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, (lo[2] + hi[2]) / 2).project(camera);
		const centre = onPicture();
		const unit = view.unit === 'undefined' ? '' : ` ${view.unit}`;
		// a label `by` pixels out from `p`, kept on the canvas by its anchor and its width (about 6.5 px a character)
		const at = (p: Point, out: Point, by: number, anchor: string, text: string) => {
			const half = 3.3 * text.length;
			const least = anchor === 'start' ? 3 : anchor === 'end' ? 3 + 2 * half : 3 + half;
			const most = anchor === 'start' ? w - 3 - 2 * half : anchor === 'end' ? w - 3 : w - 3 - half;
			const x = Math.min(most, Math.max(least, p.x + out.x * by));
			const y = Math.min(h - 8, Math.max(8, p.y + out.y * by));
			return `x="${x.toFixed(1)}" y="${y.toFixed(1)}" text-anchor="${anchor}"`;
		};
		let drawn = '';
		labeledEdges(corners, centre).forEach((edge, k) => {
			const a = corners[edge.from];
			const b = corners[edge.to];
			// a tick every 70 px or so, and only the ends of an edge seen short
			const { values, decimals } = niceTicks(lo[k], hi[k], Math.max(1, Math.min(5, Math.floor(Math.hypot(b.x - a.x, b.y - a.y) / 70))));
			const anchor = Math.abs(edge.out.x) < 0.35 ? 'middle' : edge.out.x > 0 ? 'start' : 'end';
			for (const v of values) {
				const p = along(a, b, lo[k], hi[k], v);
				drawn += `<line x1="${p.x.toFixed(1)}" y1="${p.y.toFixed(1)}" x2="${(p.x + edge.out.x * 5).toFixed(1)}" y2="${(p.y + edge.out.y * 5).toFixed(1)}"/>`;
				const text = v.toFixed(decimals);
				drawn += `<text ${at(p, edge.out, 9, anchor, text)} dominant-baseline="middle">${text}</text>`;
			}
			const title = `${'XYZ'[k]}${unit}`;
			drawn += `<text class="title" ${at(along(a, b, 0, 1, 0.5), edge.out, 30, 'middle', title)} dominant-baseline="middle">${title}</text>`;
		});
		axesSvg.innerHTML = drawn;
	}

	function loop(now: number) {
		raf = requestAnimationFrame(loop);
		if (!renderer) return;
		const dt = Math.min(0.1, (now - lastTime) / 1000);
		lastTime = now;
		const moved = controls.update();
		if (motion) {
			if (playing && samples) position = (position + advance(samples, dt, SPEEDS[speedIndex])) % samples;
		} else if (playing) {
			phase = (phase + dt / CYCLE_S) % 1;
			dirty = true;
		}
		deflect();
		if (!dirty && !moved) {
			fpsWindowStart = now;
			frames = 0;
			return;
		}
		dirty = false;
		renderer.render(scene, camera);
		if (triad && orientation) {
			drawViewCube(renderer, orientation, triad, camera.quaternion);
			placeCubeLetters(triad, camera.quaternion);
		}
		const nowSquare = isSquare(camera.position, controls.target);
		if (nowSquare !== square) square = nowSquare;
		updateAxes();
		updateLabels();
		updateNumbers();
		frames++;
		if (now - fpsWindowStart >= 500) {
			fps = playing ? Math.round((frames * 1000) / (now - fpsWindowStart)) : fps;
			frames = 0;
			fpsWindowStart = now;
		}
	}

	/** The deflection and its colors at the playback position or phase now, into the uniforms. */
	function deflect() {
		let re: number;
		let im: number;
		if (motion) {
			const k = Math.floor(position);
			if (k !== shownSample) showSample(k);
			re = peak / maxMag;
			im = 0;
		} else {
			// Re(shape exp(i (theta - pi/2))): a real shape starts at rest and swings as sin(theta)
			const scale = peak / maxMag;
			const theta = 2 * Math.PI * phase;
			const [s, c] = sweep(phase);
			re = scale * s;
			im = scale * c;
			if (stressMesh && stress && current) {
				// the stress is the mode's own, at this point of its cycle: the amplitude only magnifies the drawing
				const at = `${mode}:${theta}`;
				if (at !== stressAt) {
					modeTensors(stress, Math.min(Math.max(0, mode), view.modes.length - 1), Math.sin(theta), Math.cos(theta), stressTensors);
					scalars(stressTensors, stress.scalar, stressValues);
					paintStress();
					stressAt = at;
				}
			}
		}
		if (uniforms.uRe.value !== re || uniforms.uIm.value !== im) {
			uniforms.uRe.value = re;
			uniforms.uIm.value = im;
			dirty = true;
		}
		// a node's color is its offset now over the farthest any node goes: `peak` at this scale
		const byDeflection = colored && !colors && !stressShown && (!!motion || !!current) ? 1 : 0;
		if (uniforms.uScalar.value !== byDeflection || uniforms.uPeak.value !== (peak || 1)) {
			uniforms.uScalar.value = byDeflection;
			uniforms.uPeak.value = peak || 1;
			dirty = true;
		}
		if (dirty) rideArrows();
	}

	/**
	 * A recording made frame by frame with no window (`hertzforge record`): the frames `width` by
	 * `height` pixels, the amplitude `scale` times the pane's own, the camera looking along `eye`
	 * at the model's centre with `up` up (the pane's own view when absent), the mode `modeAt` for a
	 * shape set, playback paused, and the plot's own background painted in as Record paints it.
	 */
	export function recordSetup(o: { width: number; height: number; scale?: number; modeAt?: number; labels?: boolean }) {
		if (!renderer) throw new Error('the 3-D view is not drawn yet');
		playing = false;
		recordLabels = !!o.labels;
		resizeObs?.disconnect();
		renderer.setPixelRatio(1);
		renderer.setSize(o.width, o.height, false);
		camera.aspect = o.width / o.height;
		camera.updateProjectionMatrix();
		if (o.scale !== undefined) amplitude = o.scale;
		if (o.modeAt !== undefined) mode = Math.min(Math.max(0, o.modeAt), view.modes.length - 1);
		// the view's own opening camera (`home`), fitted to the video's frame: the whole model, or
		// the part `home.frame` names
		resetView();
		renderer.setClearColor(plotBackground(renderer.domElement), 1);
		dirty = true;
	}

	/** What a recording steps through: the samples of measured motion, or a mode's cycle. */
	export function recordInfo(): { motion: boolean; samples: number; start: number; step: number; unit: string } {
		return motion
			? { motion: true, samples, start: motion.start, step: motion.step, unit: motion.unit }
			: { motion: false, samples: 0, start: 0, step: 0, unit: '' };
	}

	/**
	 * One frame of a recording as a PNG data URL: measured motion at sample `at` (taken down to a
	 * whole sample, as playback shows it), or a mode at `at` of its cycle.
	 */
	export function recordFrame(at: number): string {
		if (!renderer) throw new Error('the 3-D view is not drawn yet');
		if (motion) position = Math.min(Math.max(0, at), Math.max(0, samples - 1));
		else phase = ((at % 1) + 1) % 1;
		deflect();
		renderer.render(scene, camera);
		const labels = view.arrows?.labels;
		const writeLabels = recordLabels && !!labelAt && !!labels?.length;
		// the legend of an element coloring belongs in the frame: without it the colors read as nothing
		const writeLegend = stressShown && !!stress;
		if (!writeLabels && !writeLegend) return renderer.domElement.toDataURL('image/png');
		// the labels and the legend are written over the canvas in the pane, so a frame draws them
		// in itself, as the pane writes them: bold, in the text color, edged in the background's
		const picture = renderer.domElement;
		const out = document.createElement('canvas');
		out.width = picture.width;
		out.height = picture.height;
		const g = out.getContext('2d')!;
		g.drawImage(picture, 0, 0);
		const css = getComputedStyle(canvasHost);
		const size = Math.max(11, Math.round(out.height / 60));
		const ink = css.getPropertyValue('--text-1').trim() || css.color;
		g.lineJoin = 'round';
		g.lineWidth = Math.max(3, size / 4);
		g.strokeStyle = plotBackground(picture);
		g.fillStyle = ink;
		if (writeLabels) {
			g.font = `600 ${size}px ${css.fontFamily}`;
			g.textAlign = 'center';
			g.textBaseline = 'middle';
			for (const { x, y, text } of labelPlaces(labelAt!, labels!, toScreen, out.width, out.height)) {
				g.strokeText(text, x, y);
				g.fillText(text, x, y);
			}
		}
		if (writeLegend) drawLegend(g, size, css.fontFamily, out.height, ink);
		return out.toDataURL('image/png');
	}

	/**
	 * The color legend drawn into a recorded frame, at its bottom left as the pane shows it: the
	 * scalar and its unit, the colormap as a bar, and the scale's ends and middle under it.
	 */
	function drawLegend(g: CanvasRenderingContext2D, size: number, family: string, height: number, ink: string) {
		const width = 18 * size;
		const bar = Math.round(0.9 * size);
		const left = 1.5 * size;
		const bottom = height - 1.5 * size;
		const top = bottom - size - bar;
		g.textBaseline = 'alphabetic';
		g.font = `600 ${size}px ${family}`;
		g.textAlign = 'left';
		g.strokeText(legendTitle, left, top - 0.4 * size);
		g.fillText(legendTitle, left, top - 0.4 * size);
		const rgb: [number, number, number] = [0, 0, 0];
		const steps = 128;
		for (let i = 0; i < steps; i++) {
			colormap((i + 0.5) / steps, rgb);
			g.fillStyle = `rgb(${Math.round(rgb[0] * 255)} ${Math.round(rgb[1] * 255)} ${Math.round(rgb[2] * 255)})`;
			g.fillRect(left + (i * width) / steps, top, width / steps + 1, bar);
		}
		g.fillStyle = ink;
		g.font = `500 ${Math.round(0.9 * size)}px ${family}`;
		legendTicks.forEach((text, i) => {
			g.textAlign = i === 0 ? 'left' : i === legendTicks.length - 1 ? 'right' : 'center';
			const x = left + (i * width) / (legendTicks.length - 1);
			g.strokeText(text, x, bottom);
			g.fillText(text, x, bottom);
		});
	}

	onMount(init);

	// a linked plot's line, dragged, moves playback to it
	$effect(() => {
		const group = playhead;
		if (!group) return;
		const unsubscribe = playheads.subscribe(group, (state) => {
			if (motion && state.source !== paneId && state.x !== null) seek(sampleAt(motion, state.x));
		});
		return () => {
			unsubscribe();
			playheads.clear(group, paneId);
		};
	});

	// Mode or view changes: reload the shape buffer, and the overlay scaled to it.
	$effect(() => {
		void current;
		loadMode();
		void shown;
		loadOverlay();
	});

	$effect(() => {
		void theme.version;
		applyTheme();
	});

	$effect(() => {
		void colors;
		paintColors();
	});

	$effect(() => {
		if (!renderer) return;
		for (const m of [surface.material as MeshLambertMaterial]) {
			m.wireframe = wireframe;
			m.transparent = opacity < 1;
			m.opacity = opacity;
			m.depthWrite = opacity >= 1;
			m.needsUpdate = true;
		}
		ghostSurface.visible = ghost;
		if (ghostOutline) ghostOutline.visible = ghost;
		// the colors are the surface's: a wireframe shows the gray mesh, and a see-through model
		// keeps its colors at the surface's opacity, so the parts still read apart. The gray
		// surface is not drawn under them then: two see-through layers mix the colors to gray.
		if (elementColors) {
			const m = elementColors.material as MeshLambertMaterial;
			m.transparent = opacity < 1;
			m.opacity = opacity;
			m.depthWrite = opacity >= 1;
			m.needsUpdate = true;
			elementColors.visible = !wireframe;
		}
		surface.visible = !(elementColors && !wireframe && opacity < 1);
		if (stressMesh) stressMesh.visible = stressShown && !wireframe && opacity >= 1;
		dirty = true;
	});
	// every node shows as a dot only while clicks make elements of them (Add mode)
	$effect(() => {
		const on = !!pick;
		if (!renderer || !dots) return;
		dots.visible = on;
		dirty = true;
	});

	$effect(() => {
		void peak;
		dirty = true;
	});

	onDestroy(() => {
		if (dofArrows) {
			dofArrows.geometry.dispose();
			(dofArrows.material as Material).dispose();
		}
		orientation?.dispose();
		bodies?.geometry.dispose();
		for (const cloud of pointLayers) cloud.geometry.dispose();
		ball?.dispose();
		for (const drawn of segmentLayers) drawn.geometry.dispose();
		frameGroup?.traverse((o) => {
			if (o instanceof Mesh || o instanceof LineSegments) {
				o.geometry.dispose();
				(o.material as Material).dispose();
			}
		});
		cancelAnimationFrame(raf);
		resizeObs?.disconnect();
		if (!renderer) return;
		kept = { position: camera.position.toArray(), target: controls.target.toArray(), up: camera.up.toArray(), radius: framedRadius };
		handles?.detach();
		handles?.getHelper().removeFromParent();
		handles?.dispose();
		controls.dispose();
		geometry.dispose();
		lineGeometry?.dispose();
		edgeGeometry?.dispose();
		outline?.geometry.dispose();
		mutedSurface?.geometry.dispose();
		dots?.geometry.dispose();
		looseDots?.geometry.dispose();
		leftOut?.geometry.dispose();
		otherOn?.geometry.dispose();
		otherOff?.geometry.dispose();
		markGeometry?.dispose();
		lit?.geometry.dispose();
		litEdges?.geometry.dispose();
		elementColors?.geometry.dispose();
		stressMesh?.geometry.dispose();
		coloredLines?.geometry.dispose();
		elementPick?.geometry.dispose();
		overlayGeometry?.dispose();
		overlayOutline?.geometry.dispose();
		overlayEdges?.geometry.dispose();
		for (const m of materials) m.dispose();
		renderer.dispose();
		renderer.forceContextLoss();
		renderer.domElement.remove();
		renderer = null;
	});

	// What is marked on the model: the nodes picked toward an element, the nodes and the places marked with the table and the tree, and the node under the cursor.
	$effect(() => {
		if (!renderer || !markGeometry) return;
		const rows = [...new Set([...markedRows, ...picked, ...(hoverNode !== null ? [hoverNode] : [])])];
		const xyz = new Float32Array(3 * rows.length + setPlaces.length);
		rows.forEach((r, k) => xyz.set(view.nodes.subarray(3 * r, 3 * r + 3), 3 * k));
		xyz.set(setPlaces, 3 * rows.length);
		markGeometry.setAttribute('position', new BufferAttribute(xyz, 3));
		dirty = true;
	});
	$effect(() => {
		const { faces, edges } = setShapes;
		if (!renderer || !lit || !litEdges) return;
		lit.geometry.setIndex(faces);
		litEdges.geometry.setIndex(edges);
		dirty = true;
	});

	const raycaster = new Raycaster();
	const pointer = new Vector2();
	let pressedAt: [number, number] | null = null;

	/** The cursor's place in the canvas, in CSS pixels. */
	function at(e: PointerEvent): [number, number] {
		const box = canvasHost.getBoundingClientRect();
		return [e.clientX - box.left, e.clientY - box.top];
	}

	/** The pickable node nearest (x, y) on screen, as a row of `view.nodes`. */
	function nodeAt(x: number, y: number, over?: number): number | null {
		const count = over ?? Math.min(pick?.ids?.length ?? 0, nodeCount);
		const w = canvasHost.clientWidth;
		const h = canvasHost.clientHeight;
		const screen = new Float32Array(2 * count);
		const visible: boolean[] = [];
		for (let n = 0; n < count; n++) {
			tmp.set(view.nodes[3 * n], view.nodes[3 * n + 1], view.nodes[3 * n + 2]).project(camera);
			screen[2 * n] = ((tmp.x + 1) / 2) * w;
			screen[2 * n + 1] = ((1 - tmp.y) / 2) * h;
			visible.push(tmp.z < 1);
		}
		return nearestNode(screen, visible, count, x, y);
	}

	/** The element under (x, y), as its place in the selectable set: the face hit nearest the camera, else the side nearest on screen. */
	function elementAt(x: number, y: number): number | null {
		const set = elementSet;
		if (!set) return null;
		if (elementPick) {
			pointer.set((x / canvasHost.clientWidth) * 2 - 1, -(y / canvasHost.clientHeight) * 2 + 1);
			raycaster.setFromCamera(pointer, camera);
			const hit = raycaster.intersectObject(elementPick, false)[0];
			if (hit?.faceIndex != null) return elementOwner[hit.faceIndex] ?? null;
		}
		const count = view.nodes.length / 3;
		const w = canvasHost.clientWidth;
		const h = canvasHost.clientHeight;
		const screen = new Float32Array(2 * count);
		const visible: boolean[] = [];
		for (let n = 0; n < count; n++) {
			tmp.set(view.nodes[3 * n], view.nodes[3 * n + 1], view.nodes[3 * n + 2]).project(camera);
			screen[2 * n] = ((tmp.x + 1) / 2) * w;
			screen[2 * n + 1] = ((1 - tmp.y) / 2) * h;
			visible.push(tmp.z < 1);
		}
		return nearestEdge(set, screen, visible, x, y);
	}

	/** The value an `arrows` pick sends for the DOF arrow under (x, y), or null where no arrow there picks anything. */
	function arrowValue(x: number, y: number): number | null {
		if (!dofArrows) return null;
		pointer.set((x / canvasHost.clientWidth) * 2 - 1, -(y / canvasHost.clientHeight) * 2 + 1);
		raycaster.setFromCamera(pointer, camera);
		return arrowPicked(dofArrows, raycaster, pick?.values);
	}

	/** Aim the raycaster through (x, y) and return what it meets on the model's faces. */
	function aim(x: number, y: number) {
		pointer.set((x / canvasHost.clientWidth) * 2 - 1, -(y / canvasHost.clientHeight) * 2 + 1);
		raycaster.setFromCamera(pointer, camera);
		return view.triangles ? raycaster.intersectObject(surface, false)[0] : undefined;
	}

	function commitNodes() {
		const p = pick;
		if (!p?.ids || !p.param || picked.length < (clicks.count === 1 ? 1 : 2)) return;
		onpick?.({ ...chosen, [p.param]: idList(picked.map((r) => p.ids![r])) });
		picked = [];
	}

	function click(x: number, y: number, add = false) {
		const p = pick;
		if (!renderer) return;
		if (!p) {
			if (elementSet) {
				// Select mode: the element under the cursor is marked, with its row in the table
				const k = elementAt(x, y);
				mark(elementSet.link, markedBy(marked(elementSet.link), k === null ? null : elementSet.ids[k], add));
				return;
			}
			// no click of the view's own: it marks the node, with the table and the tree
			if (!marking || !view.node_ids) return;
			const row = nodeAt(x, y, view.node_ids.length);
			const ids = markedBy(marked(marking), row === null ? null : view.node_ids[row], add);
			mark(marking, ids, row !== null && ids.length === 1 ? row : undefined);
			return;
		}
		if (p.target === 'nodes') {
			const row = nodeAt(x, y);
			if (row === null) return;
			picked = picked.includes(row) ? picked.filter((r) => r !== row) : [...picked, row];
			if (clicks.count && picked.length === clicks.count) commitNodes();
			return;
		}
		if (p.target === 'arrows') {
			const value = arrowValue(x, y);
			if (value !== null && p.param) onpick?.({ [p.param]: value });
			return;
		}
		const hit = aim(x, y);
		if (p.target === 'faces') {
			const owner = hit?.faceIndex != null ? p.faces?.[hit.faceIndex] : undefined;
			if (owner !== undefined && owner >= 0) onpick?.(toggledSurface(p.params, p.kept ?? [], p.out!, p.back!, owner));
			return;
		}
		let point: [number, number, number];
		if (hit) point = [hit.point.x, hit.point.y, hit.point.z];
		else {
			const count = nodeCount;
			const w = canvasHost.clientWidth;
			const h = canvasHost.clientHeight;
			let anchor: [number, number, number] = [centre.x, centre.y, centre.z];
			let nearest = Infinity;
			for (let n = 0; n < count; n++) {
				tmp.set(view.nodes[3 * n], view.nodes[3 * n + 1], view.nodes[3 * n + 2]).project(camera);
				const d = (((tmp.x + 1) / 2) * w - x) ** 2 + (((1 - tmp.y) / 2) * h - y) ** 2;
				if (d < nearest) {
					nearest = d;
					anchor = [view.nodes[3 * n], view.nodes[3 * n + 1], view.nodes[3 * n + 2]];
				}
			}
			const o = raycaster.ray.origin;
			const d = raycaster.ray.direction;
			point = placedPoint([o.x, o.y, o.z], [d.x, d.y, d.z], anchor, modelPlane(view.nodes, count));
		}
		const [scale, offset] = p.to_si ?? [1, 0];
		onpick?.({ x: point[0] * scale + offset, y: point[1] * scale + offset, z: point[2] * scale + offset });
	}

	function onPointerDown(e: PointerEvent) {
		// read at the press: the handles clear their axis on release, before the click would be asked
		pressedAt = e.button === 0 && !handles?.axis ? at(e) : null;
	}

	function onPointerUp(e: PointerEvent) {
		const start = pressedAt;
		pressedAt = null;
		if (!start || e.button !== 0) return;
		const [x, y] = at(e);
		if (Math.hypot(x - start[0], y - start[1]) <= CLICK_SLOP) click(x, y, e.metaKey || e.ctrlKey || e.shiftKey);
	}

	function onPointerMove(e: PointerEvent) {
		if (e.buttons) return;
		if (pick?.target === 'nodes') {
			hoverNode = nodeAt(...at(e));
			return;
		}
		if (pick?.target === 'arrows') {
			overArrow = arrowValue(...at(e)) !== null;
			return;
		}
		// the caption outside picking: once a frame, and only on a model small enough to project
		// every node on each move (a large one is looked at, not read node by node)
		if (!view.node_ids || nodeCount > HOVER_LIMIT || hoverPending) return;
		hoverPending = true;
		const [x, y] = at(e);
		requestAnimationFrame(() => {
			hoverPending = false;
			hovered = nodeAt(x, y, Math.min(nodeCount, view.node_ids?.length ?? nodeCount));
			// on the nodes' own views the one a click would mark is ringed and numbered
			if (marking) hoverNode = hovered;
		});
	}

	$effect(() => {
		void colored;
		if (!renderer) return;
		if (motion) loadMotion();
		else loadMode();
	});
	$effect(() => {
		if (boundsBox) {
			boundsBox.visible = bounds;
			dirty = true;
		}
	});

	/** Move to the next or previous mode, staying within the view's modes. */
	function step(by: number) {
		mode = Math.min(view.modes.length - 1, Math.max(0, mode + by));
	}

	function onKey(e: KeyboardEvent) {
		if (e.target instanceof HTMLInputElement || e.metaKey || e.ctrlKey || e.altKey) return;
		const k = e.key.toLowerCase();
		if (k === ' ') togglePlay();
		else if (k === 'w') wireframe = !wireframe;
		else if (k === 'g') ghost = !ghost;
		else if (k === 'r') resetView();
		else if (e.key === 'ArrowDown' && view.modes.length > 1) step(1);
		else if (e.key === 'ArrowUp' && view.modes.length > 1) step(-1);
		else if (e.key === 'Enter' && pick?.target === 'nodes') commitNodes();
		else if (e.key === 'Escape' && picked.length) picked = [];
		else if (e.key === 'Escape' && marking && marked(marking).length) mark(marking, []);
		else if (e.key === 'Escape' && !pick && elementSet && marked(elementSet.link).length) mark(elementSet.link, []);
		else if ((e.key === 'Delete' || e.key === 'Backspace') && !pick && elementSet?.remove && ongizmo && marked(elementSet.link).length)
			ongizmo(elementSet.remove, { ids: idList([...marked(elementSet.link)]) });
		else return;
		e.preventDefault();
	}

	const legendTitle = $derived(
		stressShown && stress
			? `${stress.label}${stress.unit ? ` (${stress.unit})` : ''}${stress.stated ? ', stated scale' : ''}`
			: motion
				? `${motion.quantity}${motion.value_unit ? ` (${motion.value_unit})` : ''}`
				: view.true_shape
					? `${view.true_shape.label} (${view.true_shape.unit})`
					: `Displacement (${display.unit})`
	);

	const legendTicks = $derived(
		stressShown && stress
			? legendValues(stress.max[motion ? 0 : Math.min(Math.max(0, mode), stress.max.length - 1)] ?? stress.max[0], signed(stress.scalar)).map((v) => formatNumber(v, 3))
			: [0, 0.5, 1].map((t) => formatNumber(motion ? t * motion.peak : truth && view.true_shape ? t * truth.peak : t * peak * display.factor, 3))
	);
</script>

<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
<div
	class="shape3d"
	data-testid="view-shape3d"
	tabindex="0"
	role="group"
	aria-label="{view.title}. Space plays or pauses, W toggles wireframe, G toggles the undeformed ghost, R resets the view, Up and Down step through the modes."
	onkeydown={onKey}
>
	<!-- svelte-ignore a11y_no_static_element_interactions (clicks are also the keyboard's: Enter commits, Escape clears) -->
	<div
		class="canvas"
		class:picking={!!pick && pick.target !== 'arrows'}
		class:over-arrow={overArrow}
		data-testid="shape3d-canvas"
		bind:this={canvasHost}
		onpointerdown={onPointerDown}
		onpointerup={onPointerUp}
		onpointermove={onPointerMove}
		onpointerleave={() => (hoverNode = null)}
	>
		<svg class="axes" bind:this={axesSvg} data-testid="shape3d-axes" aria-hidden="true"></svg>
		<svg class="axes doflabels" bind:this={labelsSvg} data-testid="shape3d-dof-labels" aria-hidden="true"></svg>
		<svg class="axes doflabels numbers" bind:this={numbersSvg} data-testid="shape3d-node-numbers" aria-hidden="true"></svg>
		{#if tooManyNumbers}<span class="toomany" data-testid="shape3d-numbers-zoom">Zoom in to read the node numbers</span>{/if}
	</div>

	{#if view.gizmo && ongizmo}
		<div class="pickbar gizmobar" data-testid="shape3d-gizmo" role="toolbar" aria-label="What the handles do">
			{#if view.gizmo.turn}
				<button class="btn sm" class:primary={gizmoMode === 'translate'} data-testid="gizmo-move" onclick={() => setGizmoMode('translate')}>Move</button>
				<button class="btn sm" class:primary={gizmoMode === 'rotate'} data-testid="gizmo-turn" onclick={() => setGizmoMode('rotate')}>Turn</button>
				<span class:num={!!gizmoSaid} data-testid="gizmo-said">{gizmoSaid ?? (gizmoMode === 'rotate' ? 'Drag a ring: whole degrees, or 15° steps with Shift' : 'Drag an arrow or a ring')}</span>
			{:else}
				<span class:num={!!gizmoSaid} data-testid="gizmo-said">{gizmoSaid ?? 'Drag the arrow'}</span>
			{/if}
		</div>
	{/if}

	{#if twoModes || pick}
		<div class="pickbar" data-testid="shape3d-pick" role="status">
			{#if twoModes}
				<span class="seg" role="radiogroup" aria-label="What a click does">
					<button role="radio" data-testid="shape3d-select-mode" aria-checked={!pick} class:on={!pick} onclick={() => { setAdding(false); picked = []; }} title="Click elements to select them">Select</button>
					<button role="radio" data-testid="shape3d-add-mode" aria-checked={!!pick} class:on={!!pick} onclick={() => setAdding(true)} title="Click nodes to make elements">Add</button>
				</span>
			{/if}
			{#if pick}
				{#each pick.settings ?? [] as setting (setting.param)}
					<label class="setting">{setting.label}
						<select data-testid="shape3d-setting-{setting.param}" value={String(chosen[setting.param] ?? pick.params[setting.param] ?? '')} onchange={(e) => { chosen = { ...chosen, [setting.param]: typeof setting.options[0]?.value === 'number' ? Number(e.currentTarget.value) : e.currentTarget.value }; picked = []; }}>
							{#each setting.options as option (option.value)}<option value={String(option.value)}>{option.label}</option>{/each}
						</select>
					</label>
				{/each}
				<span data-testid="shape3d-pick-hint">{clicks.hint}</span>
			{:else}
				<span data-testid="shape3d-pick-hint">Click an element to select it, Cmd-click to add more; Delete removes them</span>
			{/if}
			{#if pick && picked.length}
				<span class="num" data-testid="shape3d-picked">Picked {idList(picked.map((r) => pick.ids?.[r] ?? r))}</span>
				{#if !clicks.count}<button class="btn sm" data-testid="shape3d-pick-done" onclick={commitNodes} title="Make the elements (Enter)">Done</button>{/if}
				<button class="btn ghost sm" onclick={() => (picked = [])} title="Clear the picks (Escape)">Clear</button>
			{/if}
		</div>
	{/if}

	{#if failure}
		<div class="failure" role="alert">{failure}</div>
	{/if}

	<div class="top">
		<div class="toolbar" role="toolbar" aria-label="Mode shape display">
			{#if moves}
			<button
				class="btn icon sm"
				data-testid="shape3d-play"
				onclick={togglePlay}
				aria-pressed={playing}
				title={playing ? 'Pause (Space)' : 'Play (Space)'}
				aria-label={playing ? 'Pause' : 'Play'}
			>
				{#if playing}
					<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M5 3.5v9M11 3.5v9" stroke="currentColor" stroke-width="2" stroke-linecap="round" /></svg>
				{:else}
					<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M5 3.2v9.6L12.6 8z" fill="currentColor" /></svg>
				{/if}
			</button>
			{#if trueLength}
				<!-- a true shape in lengths: the slider magnifies it, 1 drawing it as it truly moves -->
				<label class="amp">
					<span class="lbl">Magnify</span>
					<input type="range" data-testid="shape3d-amplitude" min="0" max={amplitudeMax} step="any" bind:value={amplitude} aria-valuetext="Magnified {formatFixed(magnification(peak, trueLength), 3)} times" />
					<span class="ampval num" data-testid="shape3d-magnification">×{formatFixed(magnification(peak, trueLength), 3)}</span>
				</label>
				<label class="scale" title="The slider's top: the magnification at its right end">
					<span class="lbl">to ×</span>
					<input class="field mono num" data-testid="shape3d-magnify-max" type="number" min="0" step="any" value={Number(magnification(amplitudeMax * perAmplitude, trueLength).toPrecision(3))} onchange={(e) => setMagnificationMax(e.currentTarget.value)} aria-label="The slider's top, the magnification at its right end" />
				</label>
				<button class="btn ghost sm" data-testid="shape3d-true-size" title="Draw the shape as it truly moves: a magnification of 1" onclick={trueSize}>1×</button>
			{:else}
				<label class="amp">
					<span class="lbl">Amplitude</span>
					<input type="range" data-testid="shape3d-amplitude" min="0" max={amplitudeMax} step="any" bind:value={amplitude} aria-valuetext="Amplitude {formatFixed(amplitude, 3)}, peak {formatFixed(peak * display.factor, 3)} {display.unit}" />
					<span class="ampval num">{formatFixed(peak * display.factor, 3)} {display.unit}</span>
				</label>
				<label class="scale" title="The slider's top: the peak deflection at its right end">
					<span class="lbl">to</span>
					<input class="field mono num" data-testid="shape3d-amplitude-max" type="number" min="0" step="any" value={Number(topPeak.toPrecision(3))} onchange={(e) => setAmplitudeMax(e.currentTarget.value)} aria-label="The slider's top, the peak deflection at its right end" />
					<span class="lbl">{display.unit}</span>
				</label>
			{/if}
			{/if}
			<div class="seg" role="radiogroup" aria-label="Surface style">
				<button role="radio" data-testid="shape3d-surface" aria-checked={!wireframe} class:on={!wireframe} onclick={() => (wireframe = false)} title="Surface (W)">Surface</button>
				<button role="radio" data-testid="shape3d-wireframe" aria-checked={wireframe} class:on={wireframe} onclick={() => (wireframe = true)} title="Wireframe (W)">Wireframe</button>
			</div>
			{#if !wireframe}
				<label class="amp opacity" title="How solid the surface is drawn; lower it to see through to what is inside">
					<span class="lbl">Opacity</span>
					<input type="range" data-testid="shape3d-opacity" min="0.1" max="1" step="0.01" bind:value={opacity} aria-valuetext="{Math.round(opacity * 100)} %" />
				</label>
			{/if}
			{#if moves}
			<button class="btn sm toggle" data-testid="shape3d-ghost" class:on={ghost} aria-pressed={ghost} onclick={() => (ghost = !ghost)} title="Undeformed ghost (G)">
				<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><rect x="2" y="5" width="12" height="6" rx="1" fill="none" stroke="currentColor" stroke-width="1.3" stroke-dasharray="2 1.6" /></svg>
				Ghost
			</button>
			{/if}
			{#if moves}
			<button class="btn sm toggle" data-testid="shape3d-color" class:on={colored} aria-pressed={colored} onclick={() => (colored = !colored)} title={stress ? `Color the elements by ${stress.quantity}` : 'Color by deflection'}>Color</button>
			{/if}
			<button class="btn sm toggle" data-testid="shape3d-bounds" class:on={bounds} aria-pressed={bounds} onclick={() => (bounds = !bounds)} title="Plot axes: a box at the model's bounds, one edge per axis ticked and titled">Axes</button>
			{#if view.node_ids && view.node_ids.length <= NUMBERED_MODEL}
				<button class="btn sm toggle" data-testid="shape3d-node-numbers-toggle" class:on={numbersShown} aria-pressed={numbersShown} onclick={toggleNodeNumbers} title="Node numbers: each node's number beside it, once few enough are in the picture to read">Node Numbers</button>
			{/if}
			{#if view.arrows?.labels.length}
				<button class="btn sm toggle" data-testid="shape3d-dof-labels-toggle" class:on={dofLabels} aria-pressed={dofLabels} onclick={toggleDofLabels} title="DOF labels: each arrow's DOF written at its free end">DOF Labels</button>
			{/if}
{#if moves}<button class="btn ghost sm copyimg" data-testid="shape3d-record" onclick={record} disabled={recording}
				title="Record {RECORD_S.toFixed(1)} s of the animation as a video">{recording ? 'Recording' : 'Record'}</button>{/if}
			<button class="btn ghost sm copyimg" data-testid="shape3d-copy-image" onclick={copyImage} title="Copy the 3-D view as an image">{copiedImage === 'copied' ? 'Copied' : copiedImage === 'saved' ? 'Saved as PNG' : 'Copy Image'}</button>
			<button class="btn icon sm" data-testid="shape3d-reset" onclick={resetView} title="Reset view (R)" aria-label="Reset view">
				<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3 8a5 5 0 105-5H5.5M5.5 1.2V5H9.3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" /></svg>
			</button>
			{#if motion}
				<span class="speed">
					<button class="btn icon sm" data-testid="shape3d-slower" disabled={speedIndex <= 0} onclick={() => speedIndex--} title="Slower" aria-label="Slower">
						<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M3.5 8h9" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" /></svg>
					</button>
					<span class="speedval num" data-testid="shape3d-speed" aria-live="polite">{SPEEDS[speedIndex]}x</span>
					<button class="btn icon sm" data-testid="shape3d-faster" disabled={speedIndex >= SPEEDS.length - 1} onclick={() => speedIndex++} title="Faster" aria-label="Faster">
						<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M3.5 8h9M8 3.5v9" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" /></svg>
					</button>
				</span>
			{/if}
		</div>

		{#if motion && samples}
			<div class="scrub">
				<input
					type="range"
					data-testid="shape3d-time"
					min="0"
					max={samples - 1}
					step="1"
					value={sample}
					oninput={(e) => seek(Number(e.currentTarget.value))}
					aria-label={motion.label}
					aria-valuetext="{formatFixed(motion.start + sample * motion.step, 4)} {motion.unit}"
				/>
				<span class="num">{motion.label} {formatFixed(motion.start + sample * motion.step, 4)} {motion.unit}</span>
			</div>
		{/if}
		<!-- what the view says about itself (a score map's mean, the elements past those drawn), with or
		     without a motion: it was drawn only under a motion's scrub bar, so a still view's said nothing -->
		{#if view.note}<div class="note" data-testid="shape3d-note">{view.note}</div>{/if}

		{#if current}
			<div class="modetag">
				{#if view.modes.length > 1 && (!view.overlays || view.paired)}
					<!-- a view shown outside a workspace with a mode table steps here, and paired modes step
					     with their overlays; a MAC pair is chosen in its matrix -->
					<span class="stepper">
						<button class="btn icon sm" data-testid="shape3d-previous" disabled={mode <= 0} onclick={() => step(-1)} title="Previous mode (Up)" aria-label="Previous mode">
							<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M10 3.5L5.5 8l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" /></svg>
						</button>
						<button class="btn icon sm" data-testid="shape3d-next" disabled={mode >= view.modes.length - 1} onclick={() => step(1)} title="Next mode (Down)" aria-label="Next mode">
							<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M6 3.5L10.5 8 6 12.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" /></svg>
						</button>
					</span>
				{/if}
				<span class="m">{current.label ?? `Mode ${current.index}`}</span>
				<span class="num">{formatFixed(current.frequency_hz, 4)} Hz</span>
				{#if truth && view.true_shape}<span class="num" data-testid="shape3d-true-peak">peak {formatNumber(truth.peak, 4)} {view.true_shape.unit} at {caption(truth.node)}</span>{/if}
				{#if current.damping != null}<span class="num dim">{formatFixed(current.damping * 100, 3)} % damping</span>{/if}
				{#if shown}
					<span class="ov" data-testid="shape3d-overlay"
						><span class="swatch" aria-hidden="true"></span>{shown.label ?? `Mode ${shown.index}`}
						<span class="num">{formatFixed(shown.frequency_hz, 4)} Hz</span></span
					>
				{/if}
			</div>
		{/if}
	</div>

	<div class="bottom">
		{#if colors && legend}
			<div class="legend" aria-label="Color legend">{@render legend()}</div>
		{:else if view.legend}
			<!-- the scale the service colored the view on (a comparison's scores), through the colors it used -->
			<div class="legend" aria-label="Color legend">
				<div class="ltitle" data-testid="shape3d-legend-title">{view.legend.title}</div>
				<div class="bar" data-testid="shape3d-legend-bar" style:background="linear-gradient(to right, {view.legend.colors.join(', ')})"></div>
				<div class="ticks num" data-testid="shape3d-legend-ticks">
					{#each [view.legend.low, (view.legend.low + view.legend.high) / 2, view.legend.high] as t, i (i)}<span>{formatNumber(t, 3)}</span>{/each}
				</div>
			</div>
		{:else if (moves || stressShown) && colored}
		<div class="legend" aria-label="Color legend">
			<div class="ltitle" data-testid="shape3d-legend-title">{legendTitle}</div>
			<div class="bar" style:background={colormapGradient()}></div>
			<div class="ticks num" data-testid="shape3d-legend-ticks">
				{#each legendTicks as t, i (i)}<span>{t}</span>{/each}
			</div>
		</div>
		{/if}

		<div class="corner">
			<svg class="triad" bind:this={triad} viewBox="0 0 48 48" width="72" height="72" aria-hidden="true" data-testid="shape3d-triad">
				<!-- the letters and the quarter-turn arrows only: the axes' arrows are solids drawn into the canvas behind them (`drawViewCube`), in the gimbal's colors: X red, Y green, Z blue -->
				<text class="x" x="45" y="27" fill={AXIS_HEX[0]}>X</text>
				<text class="y" x="24" y="6" fill={AXIS_HEX[1]}>Y</text>
				<text class="z" x="33" y="36" fill={AXIS_HEX[2]}>Z</text>
				{#if square}
					<!-- the quarter turns about the line of sight: clockwise at the top right, counterclockwise at the top left (`turnArrowUnder` takes the press) -->
					{#each TURNS as turn (turn)}
						{@const paths = turnArrowPaths(turn)}
						<g class="turn" data-testid="shape3d-turn-{turn > 0 ? 'clockwise' : 'counterclockwise'}"><path class="band" d={paths.band} /><path class="head" d={paths.head} /></g>
					{/each}
				{/if}
			</svg>

			<div class="stats num" aria-live="off">
				{#if hovered !== null && !pick}
					<span class="hovercap" data-testid="shape3d-hover">{caption(hovered)}{trueAt(hovered)}</span>
				{/if}
				<span class="fps" data-testid="shape3d-fps" class:paused={!playing}>{playing ? (fps === null ? '-- fps' : `${fps} fps`) : 'Paused'}</span>
				<span>{formatCount(nodeCount)} nodes</span>
				<span>{formatCount(triCount)} triangles</span>
			</div>
		</div>
	</div>
</div>

<style>
	.copyimg {
		flex: none;
		font-size: var(--text-2xs, 11px);
	}

	.shape3d {
		position: relative;
		height: 100%;
		min-height: 280px;
		background:
			radial-gradient(ellipse at 50% 35%, var(--bg-3), transparent 70%),
			var(--bg-plot);
		border: 1px solid var(--line-1);
		border-radius: var(--radius-md);
		overflow: hidden;
	}

	.shape3d:focus-visible {
		outline-offset: -2px;
	}

	.canvas {
		position: absolute;
		inset: 0;
	}

	.canvas :global(canvas) {
		display: block;
		touch-action: none;
	}

	.canvas.picking {
		cursor: crosshair;
	}

	.canvas.over-arrow {
		cursor: pointer;
	}

	.axes {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		overflow: visible;
		pointer-events: none;
	}

	.axes :global(line) {
		stroke: var(--text-2);
		stroke-width: 1;
	}

	.axes :global(text) {
		font-family: var(--font-mono);
		font-size: 11px;
		fill: var(--text-2);
	}

	/* a DOF's label, outlined in the plot's background so it reads over the model */
	.doflabels :global(text) {
		fill: var(--text-1);
		font-size: 11px;
		font-weight: 600;
		text-anchor: middle;
		dominant-baseline: middle;
		paint-order: stroke;
		stroke: var(--bg-1);
		stroke-width: 3px;
		stroke-linejoin: round;
	}

	.toomany {
		position: absolute;
		bottom: 8px;
		left: 50%;
		transform: translateX(-50%);
		padding: 2px 8px;
		border-radius: 4px;
		background: var(--bg-1);
		color: var(--text-2);
		font-size: 11px;
		pointer-events: none;
	}

	.numbers :global(text) {
		font-weight: 500;
		text-anchor: start;
	}

	.numbers :global(text.under) {
		fill: var(--blue-2);
		font-size: 13px;
		font-weight: 700;
	}

	.axes :global(text.title) {
		font-size: 12px;
		fill: var(--text-1);
	}

	.pickbar {
		position: absolute;
		left: 50%;
		bottom: 30px;
		translate: -50% 0;
		display: flex;
		align-items: center;
		gap: var(--sp-2);
		max-width: calc(100% - 2 * var(--sp-3));
		padding: 4px var(--sp-2);
		white-space: nowrap;
		font-size: var(--text-xs);
		color: var(--text-2);
		background: color-mix(in srgb, var(--bg-1) 88%, transparent);
		border: 1px solid var(--line-1);
		border-radius: var(--radius-md);
	}
	/* where the view takes a click as well, the handle's bar sits over the click's, not behind it */
	.gizmobar:has(~ .pickbar) {
		bottom: 62px;
	}
	.pickbar:has(.setting) {
		/* Add mode's settings and hint wrap rather than run past the view */
		flex-wrap: wrap;
		justify-content: center;
		row-gap: 4px;
	}
	.pickbar .setting {
		display: inline-flex;
		align-items: center;
		gap: 4px;
	}
	.pickbar select {
		font: inherit;
		color: var(--text-1);
		background: var(--bg-2);
		border: 1px solid var(--line-1);
		border-radius: var(--radius-sm);
		padding: 1px 4px;
	}

	.top,
	.bottom {
		position: absolute;
		left: var(--sp-2);
		right: var(--sp-3);
		display: flex;
		flex-wrap: wrap;
		justify-content: space-between;
		gap: var(--sp-2) var(--sp-4);
		pointer-events: none;
	}

	.top {
		top: var(--sp-2);
		align-items: flex-start;
	}

	.bottom {
		bottom: var(--sp-2);
		left: var(--sp-3);
		align-items: flex-end;
	}

	.toolbar {
		pointer-events: auto;
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: var(--sp-2);
		padding: 4px;
		background: color-mix(in srgb, var(--bg-1) 88%, transparent);
		border: 1px solid var(--line-1);
		border-radius: var(--radius-md);
		backdrop-filter: blur(6px);
	}

	.scale {
		display: inline-flex;
		align-items: center;
		gap: 3px;
	}

	.scale input {
		width: 6ch;
		padding: 1px 4px;
		font-size: var(--text-xs);
	}

	.hovercap {
		color: var(--text-1);
	}

	.amp {
		display: inline-flex;
		align-items: center;
		gap: var(--sp-2);
		padding: 0 var(--sp-1);
		font-size: var(--text-xs);
		color: var(--text-2);
	}

	.amp input {
		width: 110px;
	}

	.opacity input {
		width: 70px;
	}

	.ampval {
		min-width: 7.5ch;
		color: var(--text-1);
		text-align: right;
	}

	.seg {
		display: inline-flex;
		padding: 2px;
		background: var(--bg-2);
		border: 1px solid var(--line-2);
		border-radius: var(--radius-md);
	}

	.seg button {
		height: 20px;
		padding: 0 var(--sp-2);
		font-size: var(--text-xs);
		color: var(--text-2);
		background: transparent;
		border: 0;
		border-radius: 4px;
	}

	.seg button.on {
		color: var(--text-1);
		background: var(--bg-4);
		box-shadow: inset 0 0 0 1px var(--line-3);
	}

	.toggle.on {
		color: var(--text-1);
		background: var(--blue-weak);
		border-color: var(--blue-line);
	}

	.speed {
		display: inline-flex;
		align-items: center;
		gap: 2px;
	}

	.speedval {
		min-width: 4.5ch;
		font-size: var(--text-xs);
		color: var(--text-1);
		text-align: center;
	}

	.scrub {
		pointer-events: auto;
		display: flex;
		align-items: center;
		gap: var(--sp-2);
		margin-top: 6px;
		padding: 4px var(--sp-2);
		font-size: var(--text-xs);
		color: var(--text-1);
		background: color-mix(in srgb, var(--bg-1) 88%, transparent);
		border: 1px solid var(--line-1);
		border-radius: var(--radius-md);
	}

	.scrub input {
		width: 220px;
	}

	.note {
		padding-top: 6px;
		font-size: var(--text-xs);
		color: var(--text-3);
	}

	.modetag {
		padding-top: 6px;
		display: flex;
		align-items: baseline;
		gap: var(--sp-3);
		font-size: var(--text-sm);
		color: var(--text-1);
		pointer-events: none;
	}

	.stepper {
		display: inline-flex;
		gap: 2px;
		pointer-events: auto;
	}

	.ov {
		display: inline-flex;
		align-items: baseline;
		gap: 6px;
		color: var(--text-1);
	}

	.swatch {
		align-self: center;
		width: 10px;
		height: 10px;
		background: #e69f00;
		border-radius: 2px;
	}

	.modetag .m {
		font-weight: var(--weight-strong);
	}

	.dim {
		color: var(--text-3);
	}

	.legend {
		width: 200px;
		padding-bottom: 2px;
	}

	.corner {
		display: flex;
		flex-direction: column;
		align-items: flex-end;
		gap: 2px;
	}

	.ltitle {
		margin-bottom: 4px;
		font-size: var(--text-2xs);
		color: var(--text-2);
	}

	.bar {
		height: 9px;
		border-radius: 2px;
		box-shadow: inset 0 0 0 1px rgba(0, 0, 0, 0.25);
	}

	.ticks {
		display: flex;
		justify-content: space-between;
		margin-top: 3px;
		font-size: var(--text-2xs);
		color: var(--text-2);
	}

	.triad {
		margin-right: -6px;
	}

	.triad .turn .band {
		fill: none;
		stroke: var(--text-2);
		stroke-width: 1.6;
	}

	.triad .turn .head {
		fill: var(--text-2);
	}

	.triad text {
		font-family: var(--font-mono);
		font-size: 6.5px;
		font-weight: 600;
		text-anchor: middle;
	}

	.stats {
		display: flex;
		gap: var(--sp-3);
		font-size: var(--text-2xs);
		color: var(--text-3);
	}

	.fps {
		min-width: 6.5ch;
		color: var(--text-1);
		text-align: right;
	}

	.fps.paused {
		color: var(--text-3);
	}

	.failure {
		position: absolute;
		inset: 0;
		display: grid;
		place-items: center;
		padding: var(--sp-6);
		color: var(--text-2);
		text-align: center;
	}
</style>
