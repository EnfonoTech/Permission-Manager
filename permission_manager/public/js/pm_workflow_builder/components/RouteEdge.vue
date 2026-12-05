<!-- permission_manager/public/js/pm_workflow_builder/components/RouteEdge.vue
     One route (every row sharing state, action and next state) drawn as one edge.
     Floating: it leaves and enters whichever side of a state faces the other, and routes
     between the same two states bow apart so a Reject never sits on top of an Approve.
     The label is the gray action box of Frappe's builder with the approvers under it. -->
<script setup>
import { computed, inject } from "vue";
import { BaseEdge, EdgeLabelRenderer } from "@vue-flow/core";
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

function box(node) {
	const p = node.computedPosition || node.position || { x: 0, y: 0 };
	const w = node.dimensions?.width || 150;
	const h = node.dimensions?.height || 46;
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

const geo = computed(() => {
	const a = box(props.sourceNode);
	const b = box(props.targetNode);
	if (props.source === props.target) {
		const x1 = a.cx + 22;
		const x2 = a.cx - 22;
		const y = a.y;
		return { path: `M ${x1} ${y} C ${x1 + 60} ${y - 85}, ${x2 - 60} ${y - 85}, ${x2} ${y}`, lx: a.cx, ly: y - 66 };
	}
	const mx = (a.cx + b.cx) / 2;
	const my = (a.cy + b.cy) / 2;
	const dx = b.cx - a.cx;
	const dy = b.cy - a.cy;
	const len = Math.hypot(dx, dy) || 1;
	const cx = mx + (-dy / len) * bow.value * 2;
	const cy = my + (dx / len) * bow.value * 2;
	const p1 = edgePoint(a, cx, cy);
	const p2 = edgePoint(b, cx, cy);
	return {
		path: `M ${p1.x} ${p1.y} Q ${cx} ${cy} ${p2.x} ${p2.y}`,
		lx: 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x,
		ly: 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y,
	};
});

const back = computed(() => isBackRoute(props.data));
const locked = computed(() => props.data.rows.length && props.data.rows.every((t) => +t.is_generated));
const partlyLocked = computed(() => !locked.value && props.data.rows.some((t) => +t.is_generated));
const conditional = computed(() => props.data.rows.some((t) => (t.condition || "").trim()));
const who = computed(() => approverSummary(props.data));
const sim = computed(() => {
	if (!s.simHighlight) return "";
	return s.simHighlight.routes.has(props.id) ? "sim-on" : "sim-off";
});
const style = computed(() => ({
	stroke: props.selected ? "var(--primary)" : back.value ? "var(--red-400, #f87171)" : "var(--gray-600)",
	strokeWidth: props.selected || sim.value === "sim-on" ? 2.4 : 1.4,
	strokeDasharray: back.value ? "6 4" : undefined,
	opacity: sim.value === "sim-off" ? 0.25 : 1,
}));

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
			:class="[sim, { sel: selected, back }]"
			:style="{ transform: `translate(-50%, -50%) translate(${geo.lx}px, ${geo.ly}px)` }"
			@click.stop="pick"
		>
			<div class="act">
				<span>{{ data.action || __("No action") }}</span>
				<span v-if="conditional" class="flag" :title="__('Has a condition')">{{ __("if") }}</span>
				<span v-if="locked" class="flag" :title="__('Generated from PM Approval Group')">{{ __("gen") }}</span>
				<span v-else-if="partlyLocked" class="flag" :title="__('Some rows are generated')">{{ __("gen*") }}</span>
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
	text-align: center;
	z-index: 5;
}
.pmwfb-route .act {
	display: inline-flex;
	align-items: center;
	gap: 4px;
	padding: 3px 9px;
	border-radius: 5px;
	background: var(--gray-600, #6b6b6b);
	color: #fff;
	font-size: var(--text-sm);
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
	background: rgba(255, 255, 255, 0.22);
}
.pmwfb-route .who {
	margin-top: 3px;
	display: inline-block;
	padding: 1px 7px;
	border-radius: 10px;
	background: var(--fg-color);
	border: 1px solid var(--border-color);
	color: var(--text-muted);
	font-size: var(--text-xs);
	white-space: nowrap;
	max-width: 220px;
	overflow: hidden;
	text-overflow: ellipsis;
}
.pmwfb-route .n {
	color: var(--text-light);
}
.pmwfb-route.sel .act {
	outline: 2px solid var(--primary);
	outline-offset: 1px;
}
.pmwfb-route.sim-on .act {
	box-shadow: 0 0 0 3px var(--blue-300, #93c5fd);
}
.pmwfb-route.sim-off {
	opacity: 0.3;
}
</style>
