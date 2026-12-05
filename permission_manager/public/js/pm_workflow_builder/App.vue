<!-- permission_manager/public/js/pm_workflow_builder/App.vue
     Layout of the builder: properties on the left, the Vue Flow canvas in the middle, and a
     right panel (checks / simulator / automation / rows) that the canvas toolbar opens.
     The canvas is rebuilt from the store whenever `structure` changes; node positions flow
     back to the store when a drag ends. Send-back routes stay folded away unless asked for or
     selected, so the forward flow reads left to right. -->
<script setup>
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ConnectionMode, MarkerType, Panel, VueFlow, useVueFlow } from "@vue-flow/core";
import { Background } from "@vue-flow/background";
import StateNode from "./components/StateNode.vue";
import RouteEdge from "./components/RouteEdge.vue";
import PropertiesPanel from "./components/PropertiesPanel.vue";
import SidePanel from "./components/SidePanel.vue";
import { isBackRoute } from "./model.js";

const store = inject("store");
const s = store.state;
const root = ref(null);
const canvas = ref(null);
const flowId = `pm-wfb-${Math.random().toString(36).slice(2, 8)}`;
const {
	setNodes,
	setEdges,
	onConnect,
	onNodeDragStop,
	onNodeClick,
	onEdgeClick,
	onPaneClick,
	onPaneReady,
	onNodesInitialized,
	fitView,
	getViewport,
	setCenter,
	findNode,
} = useVueFlow({ id: flowId });

const MARKER = { type: MarkerType.ArrowClosed, width: 16, height: 16, color: "#98a1a9" };
const MARKER_BACK = { type: MarkerType.ArrowClosed, width: 16, height: 16, color: "#f87171" };
const FIT = { padding: 0.15, maxZoom: 1 };
// fit once, when the states are measured AND the pane can move (fitView is a no-op before)
const ready = { pane: false, nodes: false, fitted: false };
function firstFit() {
	if (ready.fitted || !ready.pane || !ready.nodes) return;
	ready.fitted = true;
	fitView(FIT);
}

const foldedCount = computed(() => store.fold.value.folded.size);
const problems = computed(() => s.lint.filter((f) => f.severity !== "info").length);
const sideTabs = computed(() => [
	{ id: "checks", label: __("Checks"), badge: problems.value },
	{ id: "simulate", label: __("Simulate"), badge: 0 },
	{ id: "automation", label: __("Automation"), badge: 0 },
	{ id: "rows", label: __("Rows"), badge: 0 },
]);

function rebuildEdges() {
	const sel = s.selection;
	setEdges(
		s.routes
			.filter((r) => store.routeShown(r))
			.map((r) => ({
				id: r.key,
				type: "route",
				source: r.from,
				target: r.to,
				data: r,
				markerEnd: isBackRoute(r) ? MARKER_BACK : MARKER,
				selected: !!sel && sel.type === "route" && sel.key === r.key,
			}))
	);
}

function rebuild() {
	const sel = s.selection;
	setNodes(
		s.states.map((st) => ({
			id: st._key,
			type: "state",
			position: { x: st.x || 0, y: st.y || 0 },
			data: st,
			selected: !!sel && sel.type === "state" && sel.key === st._key,
		}))
	);
	rebuildEdges();
}

watch(
	() => s.structure,
	() => nextTick(rebuild)
);

// folded routes come and go with the selection, the toggle and the simulated path
watch([() => s.selection, () => s.showBack, () => s.simHighlight, () => store.fold.value], () =>
	nextTick(rebuildEdges)
);

// keep the canvas selection in step with the store (clicks in the panels select too)
watch(
	() => s.selection,
	(sel) => {
		s.states.forEach((st) => {
			const n = findNode(st._key);
			if (n) n.selected = !!sel && sel.type === "state" && sel.key === st._key;
		});
	}
);

onConnect(({ source, target }) => {
	if (source && target) store.addRoute(source, target);
});
onNodeDragStop((e) => {
	const nodes = e.nodes && e.nodes.length ? e.nodes : [e.node];
	store.moved(nodes.map((n) => ({ id: n.id, x: Math.round(n.position.x), y: Math.round(n.position.y) })));
});
onNodeClick(({ node }) => store.select({ type: "state", key: node.id }));
onEdgeClick(({ edge }) => store.select({ type: "route", key: edge.id }));
onPaneClick(() => store.select(null));
onPaneReady(() => {
	ready.pane = true;
	firstFit();
});
onNodesInitialized(() => {
	ready.nodes = true;
	firstFit();
});

store.ui.fit = () => fitView(FIT);
store.ui.fitTo = (keys) => {
	if (keys.length) fitView({ ...FIT, padding: 0.3, nodes: keys, duration: 300 });
};
store.ui.focus = (sel) => {
	let key = sel.key;
	if (sel.type === "route") key = store.routeByKey(sel.key)?.from;
	const st = store.stateByKey(key);
	if (st) setCenter((st.x || 0) + 100, (st.y || 0) + 35, { zoom: Math.max(getViewport().zoom, 0.9), duration: 300 });
};

function addStateAtCentre() {
	const vp = getViewport();
	const rect = canvas.value ? canvas.value.getBoundingClientRect() : { width: 800, height: 600 };
	const x = (rect.width / 2 - vp.x) / vp.zoom - 100;
	const y = (rect.height / 2 - vp.y) / vp.zoom - 35;
	store.addState({ x: Math.round(x), y: Math.round(y) });
}

function typing(e) {
	const t = e.target;
	return t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));
}

function onKey(e) {
	if (!document.body.contains(canvas.value)) return;
	if (!canvas.value.offsetParent) return; // page not shown
	const mod = e.ctrlKey || e.metaKey;
	if (mod && e.key.toLowerCase() === "s") {
		e.preventDefault();
		store.save();
		return;
	}
	if (typing(e)) return;
	if (mod && e.key.toLowerCase() === "z") {
		e.preventDefault();
		e.shiftKey ? store.redo() : store.undo();
	} else if (mod && e.key.toLowerCase() === "y") {
		e.preventDefault();
		store.redo();
	} else if ((e.key === "Delete" || e.key === "Backspace") && s.selection && s.canWrite) {
		e.preventDefault();
		store.deleteSelection();
	} else if (e.key === "Escape" && s.selection) {
		store.select(null);
	}
}

// Clicking a state focuses it, and the browser then scrolls the canvas container to show it,
// although that container hides its overflow. The canvas pans by its own transform; a
// scrolled container only shifts the toolbars and the drawing out of line, so undo it.
function unscroll(e) {
	const el = e.target;
	if (!(el instanceof Element)) return;
	const pinned = el === root.value || el.classList.contains("vue-flow") || el.classList.contains("pmwfb-canvas");
	if (pinned && (el.scrollLeft || el.scrollTop)) {
		el.scrollLeft = 0;
		el.scrollTop = 0;
	}
}

onMounted(() => {
	document.addEventListener("keydown", onKey);
	root.value.addEventListener("scroll", unscroll, true);
});
onBeforeUnmount(() => {
	document.removeEventListener("keydown", onKey);
	root.value?.removeEventListener("scroll", unscroll, true);
});
</script>

<template>
	<div ref="root" class="pmwfb" :class="{ 'no-right': !s.rightOpen }">
		<div v-if="s.loading" class="pmwfb-msg text-muted">{{ __("Loading workflow...") }}</div>
		<div v-else-if="s.error" class="pmwfb-msg text-danger">{{ s.error }}</div>
		<template v-else>
			<aside class="pmwfb-left">
				<PropertiesPanel />
			</aside>
			<main ref="canvas" class="pmwfb-canvas">
				<VueFlow
					:id="flowId"
					:connection-mode="ConnectionMode.Loose"
					:nodes-draggable="s.canWrite"
					:nodes-connectable="s.canWrite"
					:delete-key-code="null"
					:connection-radius="30"
					:min-zoom="0.2"
					:max-zoom="2"
					:default-viewport="{ zoom: 0.9 }"
				>
					<template #node-state="props">
						<StateNode :id="props.id" :data="props.data" :selected="props.selected" />
					</template>
					<template #edge-route="props">
						<RouteEdge v-bind="props" />
					</template>
					<Background pattern-color="#c8ccd0" :gap="16" />
					<Panel position="top-left" class="pmwfb-toolbar">
						<template v-if="s.canWrite">
							<button class="btn btn-xs btn-default" @click="addStateAtCentre">+ {{ __("State") }}</button>
							<button class="btn btn-xs btn-default" :title="__('Arrange the states left to right')" @click="store.layout()">
								{{ __("Tidy up") }}
							</button>
							<span class="sep"></span>
							<button class="btn btn-xs btn-default" :disabled="!s.canUndo" :title="__('Undo (Ctrl+Z)')" @click="store.undo()">
								{{ __("Undo") }}
							</button>
							<button class="btn btn-xs btn-default" :disabled="!s.canRedo" :title="__('Redo (Ctrl+Y)')" @click="store.redo()">
								{{ __("Redo") }}
							</button>
							<button class="btn btn-xs btn-default" :disabled="!s.dirty" @click="store.reset()">
								{{ __("Discard") }}
							</button>
							<span class="sep"></span>
						</template>
						<span v-else class="ro">{{ __("Read only") }}</span>
						<button
							v-if="foldedCount"
							class="btn btn-xs"
							:class="s.showBack ? 'btn-primary' : 'btn-default'"
							:title="__('Reject and send-back routes are hidden so the main flow is easy to follow. Select a state to see its own.')"
							@click="s.showBack = !s.showBack"
						>
							{{ s.showBack ? __("Hide send-backs") : __("Show send-backs ({0})", [foldedCount]) }}
						</button>
						<button class="btn btn-xs btn-default" :title="__('Fit the whole workflow on screen')" @click="fitView(FIT)">
							{{ __("Fit") }}
						</button>
					</Panel>
					<Panel v-if="!s.rightOpen" position="top-right" class="pmwfb-toolbar">
						<button v-for="t in sideTabs" :key="t.id" class="btn btn-xs btn-default" @click="store.openPanel(t.id)">
							{{ t.label }}
							<span v-if="t.badge" class="count">{{ t.badge }}</span>
						</button>
					</Panel>
					<Panel position="bottom-left" class="pmwfb-legend">
						<span class="lg draft">{{ __("Draft") }}</span>
						<span class="lg submitted">{{ __("Submitted") }}</span>
						<span class="lg cancelled">{{ __("Cancelled") }}</span>
						<span class="lg back">{{ __("sends back") }}</span>
						<span v-if="foldedCount && !s.showBack" class="lg fold">&#8617; {{ __("hidden send-backs") }}</span>
					</Panel>
				</VueFlow>
			</main>
			<aside v-if="s.rightOpen" class="pmwfb-right">
				<SidePanel />
			</aside>
		</template>
	</div>
</template>

<style lang="scss">
@import "@vue-flow/core/dist/style.css";
@import "@vue-flow/core/dist/theme-default.css";

.pm-wfb-page .page-body.container,
.pm-wfb-page .page-head > .container {
	width: 100% !important;
	max-width: 100% !important;
}
.pm-wfb-page .layout-main-section {
	border: 0 !important;
	background: transparent !important;
	padding: 0 !important;
}
.pm-wfb-page .layout-main-section-wrapper {
	margin-bottom: 0;
}
</style>

<style scoped lang="scss">
.pmwfb {
	display: grid;
	grid-template-columns: 300px minmax(0, 1fr) 380px;
	height: calc(100vh - var(--navbar-height, 48px) - var(--page-head-height, 64px) - 40px);
	min-height: 520px;
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-md);
	background: var(--fg-color);
	overflow: hidden;

	&.no-right {
		grid-template-columns: 300px minmax(0, 1fr);
	}
}
.pmwfb-msg {
	grid-column: 1 / -1;
	padding: 40px;
	text-align: center;
}
.pmwfb-left {
	border-right: 1px solid var(--border-color);
	overflow: hidden;
	min-height: 0;
}
.pmwfb-right {
	border-left: 1px solid var(--border-color);
	overflow: hidden;
	min-height: 0;
}
.pmwfb-canvas {
	position: relative;
	min-width: 0;
	min-height: 0;
	background: var(--bg-color);

	// not a scroll container at all, so focusing a state cannot scroll it (see unscroll)
	:deep(.vue-flow) {
		overflow: clip;
	}
}
.pmwfb-toolbar {
	display: flex;
	gap: 4px;
	flex-wrap: wrap;
	align-items: center;
	padding: 4px;
	border-radius: var(--border-radius);
	background: var(--fg-color);
	box-shadow: var(--shadow-sm);

	.sep {
		width: 1px;
		align-self: stretch;
		margin: 2px 2px;
		background: var(--border-color);
	}
	.ro {
		font-size: var(--text-xs);
		padding: 2px 6px;
		color: var(--text-muted);
	}
	.count {
		display: inline-block;
		min-width: 16px;
		margin-left: 3px;
		padding: 0 4px;
		border-radius: 8px;
		background: var(--orange-500, #f97316);
		color: #fff;
		font-size: 10px;
		line-height: 15px;
		text-align: center;
	}
}
.pmwfb-legend {
	display: flex;
	gap: 10px;
	flex-wrap: wrap;
	align-items: center;
	font-size: var(--text-xs);
	color: var(--text-muted);
	padding: 4px 8px;
	border-radius: var(--border-radius);
	background: var(--fg-color);
	box-shadow: var(--shadow-sm);

	.lg::before {
		content: "";
		display: inline-block;
		width: 10px;
		height: 10px;
		margin-right: 4px;
		vertical-align: -1px;
		border-radius: 3px;
		border: 1px solid var(--gray-500, #98a1a9);
		border-left-width: 3px;
		background: var(--fg-color);
	}
	.lg.submitted::before {
		border-color: var(--green-600, #16a34a);
		background: var(--bg-green, #e9f8ee);
	}
	.lg.cancelled::before {
		border-color: var(--red-500, #ef4444);
		background: var(--bg-red, #fdecec);
	}
	.lg.back::before {
		width: 16px;
		border-radius: 0;
		height: 0;
		border: 0;
		border-top: 2px dashed var(--red-400, #f87171);
	}
	.lg.fold {
		color: var(--red-600, #dc2626);
	}
	.lg.fold::before {
		display: none;
	}
}
</style>
