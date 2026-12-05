<!-- permission_manager/public/js/pm_workflow_builder/components/ChecksPanel.vue
     What the server checks find on the graph as it stands (saved or not). Click a finding to
     jump to the state or route it is about. Errors block a save. -->
<script setup>
import { computed, inject } from "vue";

const store = inject("store");
const s = store.state;
const ORDER = { error: 0, warning: 1, info: 2 };

const findings = computed(() => [...s.lint].sort((a, b) => ORDER[a.severity] - ORDER[b.severity]));
const count = (sev) => s.lint.filter((f) => f.severity === sev).length;
</script>

<template>
	<div class="pmwfb-checks">
		<div class="summary">
			<span class="pill error">{{ __("{0} errors", [count("error")]) }}</span>
			<span class="pill warning">{{ __("{0} warnings", [count("warning")]) }}</span>
			<span class="pill info">{{ __("{0} notes", [count("info")]) }}</span>
			<button class="btn btn-xs btn-default" :disabled="s.linting" @click="store.lintNow()">
				{{ s.linting ? __("Checking...") : __("Check again") }}
			</button>
		</div>
		<p class="text-muted small">
			{{ __("Run on the graph as it is on screen, saved or not. Errors stop a save; warnings are graphs that save but strand or mis-route documents.") }}
		</p>
		<div v-if="!findings.length" class="text-muted">{{ __("Nothing to report.") }}</div>
		<div
			v-for="(f, i) in findings"
			:key="i"
			class="finding"
			:class="[f.severity, { link: f.state || f.route }]"
			@click="store.focusFinding(f)"
		>
			<span class="dot"></span>
			<span class="msg">{{ f.message }}</span>
		</div>
	</div>
</template>

<style scoped>
.summary {
	display: flex;
	gap: 6px;
	align-items: center;
	flex-wrap: wrap;
	margin-bottom: 6px;
}
.summary .btn {
	margin-left: auto;
}
.pill {
	font-size: var(--text-xs);
	padding: 1px 8px;
	border-radius: 10px;
	background: var(--gray-100);
}
.pill.error {
	background: var(--bg-red, #fdecec);
	color: var(--red-600, #dc2626);
}
.pill.warning {
	background: var(--bg-orange, #fff1e6);
	color: var(--orange-600, #ea580c);
}
.finding {
	display: flex;
	gap: 8px;
	padding: 6px 4px;
	border-bottom: 1px solid var(--border-color);
	font-size: var(--text-sm);
	line-height: 1.4;
}
.finding.link {
	cursor: pointer;
}
.finding.link:hover {
	background: var(--gray-50, #f9fafb);
}
.dot {
	flex: 0 0 8px;
	height: 8px;
	margin-top: 5px;
	border-radius: 50%;
	background: var(--gray-400);
}
.finding.error .dot {
	background: var(--red-500, #ef4444);
}
.finding.warning .dot {
	background: var(--orange-500, #f97316);
}
.finding.info .dot {
	background: var(--blue-400, #60a5fa);
}
</style>
