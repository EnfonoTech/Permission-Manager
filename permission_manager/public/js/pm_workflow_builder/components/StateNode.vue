<!-- permission_manager/public/js/pm_workflow_builder/components/StateNode.vue
     A state as a card: its name, who acts at it (the approvers of the routes out of it), its
     document status when not Draft, and small marks: hidden send-back routes (↩ n), automation,
     checks.
     While a state or route is selected, cards it does not touch fade. -->
<script setup>
import { computed, inject } from "vue";
import { Handle } from "@vue-flow/core";
import { statusLabel, whoActs } from "../model.js";

const props = defineProps({
	id: { type: String, required: true },
	data: { type: Object, required: true },
	selected: { type: Boolean, default: false },
});

const store = inject("store");
const s = store.state;
const sides = ["top", "right", "bottom", "left"];

const isStart = computed(() => s.states[0] && s.states[0]._key === props.id);
const kind = computed(() => ({ 0: "draft", 1: "submitted", 2: "cancelled" })[String(props.data.doc_status ?? "0")] || "draft");
const sim = computed(() => {
	if (!s.simHighlight) return "";
	return s.simHighlight.states.has(props.id) ? "sim-on" : "sim-off";
});
const problems = computed(() => {
	const name = (props.data.state || "").trim();
	if (!name) return 0;
	return s.lint.filter((f) => f.state === name && f.severity !== "info").length;
});
const hasSla = computed(() => +props.data.sla_reminder_days || +props.data.sla_escalate_days);
const who = computed(() => whoActs(props.id, s.routes));
const whoText = computed(() => {
	const w = who.value;
	if (!w.length) return "";
	return w.length === 1 ? w[0] : `${w[0]} +${w.length - 1}`;
});
const fold = computed(() => store.fold.value);
// folded routes touching this state that are not drawn right now
const folded = computed(
	() => s.routes.filter((r) => (r.from === props.id || r.to === props.id) && !store.routeShown(r)).length
);
const side = computed(() => fold.value.backRegion.has(props.id));
const lost = computed(() => !fold.value.reach.has(props.id) && !side.value);
const dim = computed(() => {
	const sel = s.selection;
	if (!sel || s.simHighlight) return false;
	if (sel.type === "state") {
		if (sel.key === props.id) return false;
		return !s.routes.some(
			(r) => (r.from === sel.key && r.to === props.id) || (r.to === sel.key && r.from === props.id)
		);
	}
	const r = store.routeByKey(sel.key);
	return !r || (r.from !== props.id && r.to !== props.id);
});
const foldTitle = computed(() =>
	__("{0} send-back route(s) hidden. Select this state, or Show send-backs, to see them.", [folded.value])
);
</script>

<template>
	<div
		class="pmwfb-state"
		:class="[kind, sim, { start: isStart, sel: selected, optional: +data.is_optional_state, ghost: data._ghost, dim, side, lost }]"
	>
		<span v-if="isStart" class="tag start-tag">{{ __("Start") }}</span>
		<span v-if="problems" class="tag warn-tag" :title="__('Checks found something here')">{{ problems }}</span>
		<div class="st-name">{{ data.state || __("Pick a state") }}</div>
		<div v-if="whoText" class="who" :title="__('Acts here: {0}', [who.join(', ')])">{{ whoText }}</div>
		<span v-if="folded" class="tag fold-tag" :title="foldTitle">&#8617; {{ folded }}</span>
		<div v-if="kind !== 'draft' || +data.notify_on_enter || hasSla || lost" class="meta">
			<span v-if="kind !== 'draft'" class="status">{{ statusLabel(data.doc_status) }}</span>
			<span v-if="+data.notify_on_enter" class="mark" :title="__('Notifies when entered')">{{ __("notify") }}</span>
			<span v-if="hasSla" class="mark" :title="__('Own reminder / escalation')">{{ __("SLA") }}</span>
			<span v-if="lost" class="mark lost-mark" :title="__('No route from the start state leads here')">{{ __("unreachable") }}</span>
		</div>
		<Handle
			v-for="h in sides"
			:key="h"
			:id="h"
			type="source"
			:position="h"
			class="pmwfb-handle"
			:class="'h-' + h"
		/>
	</div>
</template>

<style scoped>
.pmwfb-state {
	position: relative;
	width: 200px;
	padding: 9px 12px 8px;
	border-radius: 10px;
	background: var(--fg-color);
	border: 1px solid var(--gray-400, #c0c6cc);
	border-left: 4px solid var(--gray-500, #98a1a9);
	box-shadow: var(--shadow-sm);
	color: var(--text-color);
	transition: opacity 0.15s ease, box-shadow 0.15s ease;
}
.pmwfb-state .st-name {
	font-weight: 600;
	font-size: var(--text-md);
	line-height: 1.3;
	word-break: break-word;
}
.pmwfb-state .who {
	margin-top: 2px;
	font-size: var(--text-sm);
	color: var(--text-muted);
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.pmwfb-state .who::before {
	content: "\1F464";
	font-size: 10px;
	margin-right: 4px;
	filter: grayscale(1);
	opacity: 0.7;
}
.pmwfb-state .meta {
	display: flex;
	flex-wrap: wrap;
	gap: 4px;
	align-items: center;
	margin-top: 5px;
	font-size: var(--text-xs);
	color: var(--text-muted);
}
.pmwfb-state .mark {
	padding: 0 6px;
	border-radius: 8px;
	background: var(--bg-blue, #e7f1ff);
	color: var(--blue-600, #2563eb);
	line-height: 16px;
}
.pmwfb-state .status {
	font-weight: 600;
	color: var(--green-700, #15803d);
}
.pmwfb-state.cancelled .status {
	color: var(--red-600, #dc2626);
}
.pmwfb-state .mark.lost-mark {
	background: var(--bg-orange, #fff3e8);
	color: var(--orange-600, #ea580c);
}
.pmwfb-state.submitted {
	border-left-color: var(--green-600, #16a34a);
	background: var(--bg-green, #e9f8ee);
}
.pmwfb-state.cancelled {
	border-left-color: var(--red-500, #ef4444);
	background: var(--bg-red, #fdecec);
}
.pmwfb-state.start {
	border-left-color: var(--blue-500, #3b82f6);
}
.pmwfb-state.side {
	border-left-color: var(--red-400, #f87171);
	border-style: dashed;
	border-left-style: solid;
}
.pmwfb-state.lost {
	border-color: var(--orange-400, #fb923c);
	border-style: dashed;
}
.pmwfb-state.optional .st-name {
	font-style: italic;
}
.pmwfb-state.ghost {
	border-style: dashed;
	border-color: var(--red-500, #ef4444);
}
.pmwfb-state.sel {
	outline: 2px solid var(--primary);
	outline-offset: 2px;
	box-shadow: var(--shadow-md);
}
.pmwfb-state.dim {
	opacity: 0.3;
}
.pmwfb-state.sim-on {
	box-shadow: 0 0 0 3px var(--blue-300, #93c5fd), var(--shadow-base);
}
.pmwfb-state.sim-off {
	opacity: 0.3;
}
.tag {
	position: absolute;
	top: -9px;
	font-size: 10px;
	line-height: 16px;
	padding: 0 6px;
	border-radius: 8px;
	font-weight: 600;
}
.start-tag {
	left: 10px;
	background: var(--gray-800, #1f2937);
	color: #fff;
}
.warn-tag {
	right: 10px;
	background: var(--orange-500, #f97316);
	color: #fff;
}
.fold-tag {
	top: auto;
	bottom: -9px;
	right: 10px;
	background: var(--fg-color);
	border: 1px solid var(--red-300, #fca5a5);
	color: var(--red-600, #dc2626);
	line-height: 14px;
}
.pmwfb-handle {
	width: 10px;
	height: 10px;
	border-radius: 50%;
	background: var(--primary);
	border: 2px solid var(--fg-color);
	opacity: 0;
	transition: opacity 0.15s ease;
}
.pmwfb-state:hover .pmwfb-handle,
.pmwfb-state.sel .pmwfb-handle {
	opacity: 1;
}
</style>
