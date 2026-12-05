<!-- permission_manager/public/js/pm_workflow_builder/components/StateNode.vue
     A state: the pill of Frappe's workflow builder, coloured by docstatus, with a Start tag
     on the state new documents begin in and small marks for its automation. -->
<script setup>
import { computed, inject } from "vue";
import { Handle } from "@vue-flow/core";
import { statusLabel } from "../model.js";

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
</script>

<template>
	<div
		class="pmwfb-state"
		:class="[kind, sim, { start: isStart, sel: selected, optional: +data.is_optional_state, ghost: data._ghost }]"
	>
		<span v-if="isStart" class="tag start-tag">{{ __("Start") }}</span>
		<span v-if="problems" class="tag warn-tag" :title="__('Checks found something here')">{{ problems }}</span>
		<div class="label">{{ data.state || __("Pick a state") }}</div>
		<div class="meta">
			<span>{{ statusLabel(data.doc_status) }}</span>
			<span v-if="+data.notify_on_enter" class="mark" :title="__('Notifies when entered')">{{ __("notify") }}</span>
			<span v-if="hasSla" class="mark" :title="__('Own reminder / escalation')">{{ __("SLA") }}</span>
		</div>
		<Handle
			v-for="side in sides"
			:key="side"
			:id="side"
			type="source"
			:position="side"
			class="pmwfb-handle"
			:class="'h-' + side"
		/>
	</div>
</template>

<style scoped>
.pmwfb-state {
	position: relative;
	min-width: 130px;
	max-width: 190px;
	padding: 10px 22px 8px;
	border-radius: var(--border-radius-full, 999px);
	background: var(--fg-color);
	border: 1px solid var(--gray-600);
	box-shadow: var(--shadow-base);
	color: var(--text-color);
	text-align: center;
	transition: opacity 0.15s ease, box-shadow 0.15s ease;
}
.pmwfb-state .label {
	font-weight: 600;
	font-size: var(--text-md);
	line-height: 1.3;
	word-break: break-word;
}
.pmwfb-state .meta {
	display: flex;
	gap: 6px;
	justify-content: center;
	font-size: var(--text-xs);
	color: var(--text-muted);
	margin-top: 2px;
}
.pmwfb-state .mark {
	padding: 0 5px;
	border-radius: 8px;
	background: var(--bg-blue, #e7f1ff);
	color: var(--blue-600, #2563eb);
}
.pmwfb-state.submitted {
	border-color: var(--green-600, #16a34a);
	background: var(--bg-green, #e9f8ee);
}
.pmwfb-state.cancelled {
	border-color: var(--red-500, #ef4444);
	background: var(--bg-red, #fdecec);
}
.pmwfb-state.optional .label {
	font-style: italic;
}
.pmwfb-state.ghost {
	border-style: dashed;
	border-color: var(--red-500, #ef4444);
}
.pmwfb-state.sel {
	outline: 2px solid var(--primary);
	outline-offset: 2px;
}
.pmwfb-state.sim-on {
	box-shadow: 0 0 0 3px var(--blue-300, #93c5fd), var(--shadow-base);
}
.pmwfb-state.sim-off {
	opacity: 0.35;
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
	left: 12px;
	background: var(--gray-800, #1f2937);
	color: #fff;
}
.warn-tag {
	right: 10px;
	background: var(--orange-500, #f97316);
	color: #fff;
}
.pmwfb-handle {
	width: 9px;
	height: 9px;
	border-radius: 50%;
	background: var(--gray-500);
	border: 2px solid var(--fg-color);
	opacity: 0;
	transition: opacity 0.15s ease;
}
.pmwfb-state:hover .pmwfb-handle,
.pmwfb-state.sel .pmwfb-handle {
	opacity: 1;
}
</style>
