<!-- permission_manager/public/js/pm_workflow_builder/components/RouteEdge.vue
     One route (every row sharing state, action and next state) drawn as one edge.
     Floating: it leaves and enters whichever side of a state faces the other. It bends around
     the states in its way, and routes between the same two states bow apart. The label is only
     the action; who can take it shows on hover and on the selected route (and on the cards).
     While a state or route is selected, routes it does not touch fade. -->
<script setup>
import { computed, inject } from "vue";
import { BaseEdge, EdgeLabelRenderer, useVueFlow } from "@vue-flow/core";
import { approverSummary, isBackRoute } from "../model.js";

const props = defineProps({
	id: { type: String, required: true },
	source: { type: String, required: true },
	target: { type: String, required: true },
	sourceNode: { type: Object, required: true },
	targetNode: { type: Object, required: true },
	data: { type: Object, required: true },
	markerEnd: { type: String, required: false },
	selected: { type: Boolean, default: false },
});

const store = inject("store");
const s = store.state;
const { getNodes } = useVueFlow();

const PAD = 14;
const STEP = 45;

function box(node) {
	const p = node.computedPosition || node.position || { x: 0, y: 0 };
	const w = node.dimensions?.width || 200;
	const h = node.dimensions?.height || 64;
	return { x: p.x, y: p.y, w, h, cx: p.x + w / 2, cy: p.y + h / 2 };
}

// where the line from the centre of `r` towards (tx, ty) leaves the box
function edgePoint(r, tx, ty) {
	const dx = tx - r.cx;
	const dy = ty - r.cy;
	if (!dx && !dy) return { x: r.cx, y: r.cy };
	const t = Math.min(r.w / 2 / Math.abs(dx || 1e-6), r.h / 2 / Math.abs(dy || 1e-6));
	return { x: r.cx + dx * t, y: r.cy + dy * t };
}

function crosses(p1, c, p2, boxes) {
	for (let i = 2; i <= 18; i++) {
		const t = i / 20;
		const u = 1 - t;
		const x = u * u * p1.x + 2 * u * t * c.x + t * t * p2.x;
		const y = u * u * p1.y + 2 * u * t * c.y + t * t * p2.y;
		for (const o of boxes) {
			if (x > o.x - PAD && x < o.x + o.w + PAD && y > o.y - PAD && y < o.y + o.h + PAD) return true;
		}
	}
	return false;
}

// routes between the same two states bow apart
const bow = computed(() => {
	const pair = [props.source, props.target].sort();
	const same = s.routes
		.filter((r) => r.from !== r.to && [r.from, r.to].sort().join("|") === pair.join("|"))
		.sort((a, b) => (a.key < b.key ? -1 : 1));
	if (same.length < 2) return 0;
	const i = same.findIndex((r) => r.key === props.id);
	const offset = (i - (same.length - 1) / 2) * 64;
	return props.source === pair[0] ? offset : -offset;
});

// which way to bend first when a state is in the way: alternate, so detours do not stack up
const lean = computed(() => (s.routes.findIndex((r) => r.key === props.id) % 2 ? -1 : 1));

const geo = computed(() => {
	const a = box(props.sourceNode);
	const b = box(props.targetNode);
	if (props.source === props.target) {
		const x1 = a.cx + 22;
		const x2 = a.cx - 22;
		const y = a.y;
		return { path: `M ${x1} ${y} C ${x1 + 60} ${y - 85}, ${x2 - 60} ${y - 85}, ${x2} ${y}`, lx: a.cx, ly: y - 66 };
	}
	const others = getNodes.value.filter((n) => n.id !== props.source && n.id !== props.target).map(box);
	const mx = (a.cx + b.cx) / 2;
	const my = (a.cy + b.cy) / 2;
	const dx = b.cx - a.cx;
	const dy = b.cy - a.cy;
	const len = Math.hypot(dx, dy) || 1;
	const nx = -dy / len;
	const ny = dx / len;
	const base = bow.value * 2;
	const sign = base ? Math.sign(base) : lean.value;
	const tries = [0];
	for (let k = 1; k <= 8; k++) tries.push(sign * k * STEP, -sign * k * STEP);
	let pick = null;
	for (const extra of tries) {
		const off = base + extra;
		const c = { x: mx + nx * off, y: my + ny * off };
		const p1 = edgePoint(a, c.x, c.y);
		const p2 = edgePoint(b, c.x, c.y);
		if (!crosses(p1, c, p2, others)) {
			pick = { c, p1, p2 };
			break;
		}
	}
	if (!pick) {
		const c = { x: mx + nx * base, y: my + ny * base };
		pick = { c, p1: edgePoint(a, c.x, c.y), p2: edgePoint(b, c.x, c.y) };
	}
	const { c, p1, p2 } = pick;
	return {
		path: `M ${p1.x} ${p1.y} Q ${c.x} ${c.y} ${p2.x} ${p2.y}`,
		lx: 0.25 * p1.x + 0.5 * c.x + 0.25 * p2.x,
		ly: 0.25 * p1.y + 0.5 * c.y + 0.25 * p2.y,
	};
});

const back = computed(() => isBackRoute(props.data));
const folded = computed(() => store.fold.value.folded.has(props.id));
const locked = computed(() => props.data.rows.length && props.data.rows.every((t) => +t.is_generated));
const partlyLocked = computed(() => !locked.value && props.data.rows.some((t) => +t.is_generated));
const conditional = computed(() => props.data.rows.some((t) => (t.condition || "").trim()));
const who = computed(() => approverSummary(props.data));
const sim = computed(() => {
	if (!s.simHighlight) return "";
	return s.simHighlight.routes.has(props.id) ? "sim-on" : "sim-off";
});
const dim = computed(() => {
	const sel = s.selection;
	if (!sel || s.simHighlight) return false;
	if (sel.type === "state") return props.source !== sel.key && props.target !== sel.key;
	return sel.key !== props.id;
});
const style = computed(() => ({
	stroke: props.selected ? "var(--primary)" : back.value ? "var(--red-400, #f87171)" : "var(--gray-500, #98a1a9)",
	strokeWidth: props.selected || sim.value === "sim-on" ? 2.4 : 1.5,
	strokeDasharray: back.value || folded.value ? "6 4" : undefined,
	opacity: sim.value === "sim-off" || dim.value ? 0.18 : 1,
}));
const title = computed(() => {
	const n = props.data.rows.length;
	let t = `${props.data.action || __("No action")}: ${who.value}`;
	if (n > 1) t += ` (${__("{0} rows", [n])})`;
	if (conditional.value) t += ` · ${__("has a condition")}`;
	if (locked.value || partlyLocked.value) t += ` · ${__("generated from PM Approval Group")}`;
	return t;
});

function pick() {
	store.select({ type: "route", key: props.id });
}
</script>

<script>
export default { inheritAttrs: false };
</script>

<template>
	<BaseEdge :id="id" :path="geo.path" :marker-end="markerEnd" :style="style" :interaction-width="18" />
	<EdgeLabelRenderer>
		<div
			class="pmwfb-route nodrag nopan"
			:class="[sim, { sel: selected, back, dim }]"
			:style="{ transform: `translate(-50%, -50%) translate(${geo.lx}px, ${geo.ly}px)` }"
			:title="title"
			@click.stop="pick"
		>
			<div class="act">
				<span>{{ data.action || __("No action") }}</span>
				<span v-if="conditional" class="flag">{{ __("if") }}</span>
				<span v-if="locked || partlyLocked" class="flag">{{ __("auto") }}</span>
			</div>
			<div class="who">{{ who }}<span v-if="data.rows.length > 1" class="n"> · {{ data.rows.length }}</span></div>
		</div>
	</EdgeLabelRenderer>
</template>

<style scoped>
.pmwfb-route {
	position: absolute;
	pointer-events: all;
	cursor: pointer;
	z-index: 5;
}
.pmwfb-route .act {
	display: inline-flex;
	align-items: center;
	gap: 4px;
	padding: 2px 8px;
	border-radius: 5px;
	background: var(--gray-600, #6b6b6b);
	color: #fff;
	font-size: var(--text-xs);
	font-weight: 500;
	white-space: nowrap;
	box-shadow: var(--shadow-sm);
}
.pmwfb-route.back .act {
	background: var(--red-500, #ef4444);
}
.pmwfb-route .flag {
	font-size: 10px;
	padding: 0 4px;
	border-radius: 4px;
	background: rgba(255, 255, 255, 0.25);
}
.pmwfb-route .who {
	display: none;
	position: absolute;
	top: 100%;
	left: 50%;
	transform: translateX(-50%);
	margin-top: 3px;
	padding: 1px 7px;
	border-radius: 10px;
	background: var(--fg-color);
	border: 1px solid var(--border-color);
	color: var(--text-color);
	font-size: var(--text-xs);
	white-space: nowrap;
	box-shadow: var(--shadow-sm);
}
.pmwfb-route:hover,
.pmwfb-route.sel {
	z-index: 10;
}
.pmwfb-route:hover .who,
.pmwfb-route.sel .who {
	display: block;
}
.pmwfb-route .n {
	color: var(--text-muted);
}
.pmwfb-route.sel .act {
	outline: 2px solid var(--primary);
	outline-offset: 1px;
}
.pmwfb-route.dim {
	opacity: 0.25;
}
.pmwfb-route.sim-on .act {
	box-shadow: 0 0 0 3px var(--blue-300, #93c5fd);
}
.pmwfb-route.sim-off {
	opacity: 0.25;
}
</style>
