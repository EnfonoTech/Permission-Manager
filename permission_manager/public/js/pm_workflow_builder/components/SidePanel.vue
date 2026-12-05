<!-- permission_manager/public/js/pm_workflow_builder/components/SidePanel.vue
     The right panel: Checks, Simulate, Automation and the raw Rows. Closed by default; the
     canvas toolbar opens it. -->
<script setup>
import { computed, inject } from "vue";
import ChecksPanel from "./ChecksPanel.vue";
import SimulatorPanel from "./SimulatorPanel.vue";
import AutomationPanel from "./AutomationPanel.vue";
import RowsPanel from "./RowsPanel.vue";

const store = inject("store");
const s = store.state;

const problems = computed(() => s.lint.filter((f) => f.severity !== "info").length);
const rowCount = computed(() => s.routes.reduce((n, r) => n + r.rows.length, 0));
const tabs = computed(() => [
	{ id: "checks", label: __("Checks"), badge: problems.value || "" },
	{ id: "simulate", label: __("Simulate"), badge: "" },
	{ id: "automation", label: __("Automation"), badge: "" },
	{ id: "rows", label: __("Rows"), badge: rowCount.value },
]);
</script>

<template>
	<div class="pmwfb-side">
		<div class="tabs">
			<button
				v-for="t in tabs"
				:key="t.id"
				class="tab"
				:class="{ active: s.panel === t.id }"
				@click="s.panel = t.id"
			>
				{{ t.label }}
				<span v-if="t.badge !== ''" class="badge" :class="{ warn: t.id === 'checks' }">{{ t.badge }}</span>
			</button>
			<span class="spacer"></span>
			<button class="tab tab-close" :title="__('Close panel')" @click="s.rightOpen = false">&times;</button>
		</div>
		<div class="content">
			<ChecksPanel v-if="s.panel === 'checks'" />
			<SimulatorPanel v-else-if="s.panel === 'simulate'" />
			<AutomationPanel v-else-if="s.panel === 'automation'" />
			<RowsPanel v-else />
		</div>
	</div>
</template>

<style scoped>
.pmwfb-side {
	height: 100%;
	display: flex;
	flex-direction: column;
}
.tabs {
	display: flex;
	border-bottom: 1px solid var(--border-color);
	padding: 0 6px;
	flex: 0 0 auto;
}
.tab {
	border: 0;
	background: none;
	padding: 10px 8px 8px;
	font-size: var(--text-sm);
	color: var(--text-muted);
	border-bottom: 2px solid transparent;
	margin-bottom: -1px;
}
.tab.active {
	color: var(--text-color);
	border-bottom-color: var(--primary);
	font-weight: 600;
}
.spacer {
	flex: 1;
}
.tab.tab-close {
	font-size: var(--text-lg);
	line-height: 1;
	padding: 8px 6px;
}
.tab.tab-close:hover {
	color: var(--text-color);
}
.badge {
	font-size: 10px;
	padding: 0 5px;
	border-radius: 8px;
	background: var(--gray-200);
	color: var(--text-color);
	margin-left: 2px;
}
.badge.warn {
	background: var(--orange-500, #f97316);
	color: #fff;
}
.content {
	padding: var(--padding-sm) var(--padding-md) var(--padding-lg);
	overflow-y: auto;
	flex: 1 1 auto;
}
</style>
