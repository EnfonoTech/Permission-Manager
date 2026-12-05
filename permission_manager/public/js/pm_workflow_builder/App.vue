<!-- permission_manager/public/js/pm_workflow_builder/App.vue
     Layout of the builder: properties on the left, the Vue Flow canvas in the middle, checks /
     simulator / automation / rows on the right. The canvas is rebuilt from the store whenever
     `structure` changes; node positions flow back to the store when a drag ends. -->
<script setup>
import { inject, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ConnectionMode, MarkerType, Panel, VueFlow, useVueFlow } from "@vue-flow/core";
import { Background } from "@vue-flow/background";
import StateNode from "./components/StateNode.vue";
import RouteEdge from "./components/RouteEdge.vue";
import PropertiesPanel from "./components/PropertiesPanel.vue";
import SidePanel from "./components/SidePanel.vue";
import { isBackRoute } from "./model.js";

const store = inject("store");
const s = store.state;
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
	fitView,
	getViewport,
	setCenter,
	findNode,
} = useVueFlow({ id: flowId });

const MARKER = { type: MarkerType.ArrowClosed, width: 16, height: 16, color: "#687178" };
const MARKER_BACK = { type: MarkerType.ArrowClosed, width: 16, height: 16, color: "#f87171" };
let firstFit = true;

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
	setEdges(
		s.routes.map((r) => ({
			id: r.key,
			type: "route",
			source: r.from,
			target: r.to,
			data: r,
			markerEnd: isBackRoute(r) ? MARKER_BACK : MARKER,
			selected: !!sel && sel.type === "route" && sel.key === r.key,
		}))
	);
	if (firstFit && s.states.length) {
		firstFit = false;
		setTimeout(() => fitView({ padding: 0.2 }), 60);
	}
}

watch(
	() => s.structure,
	() => nextTick(rebuild)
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
	if (s.states.length) {
		firstFit = false;
		fitView({ padding: 0.2 });
	}
});

store.ui.fit = () => fitView({ padding: 0.2 });
store.ui.focus = (sel) => {
	let key = sel.key;
	if (sel.type === "route") key = store.routeByKey(sel.key)?.from;
	const st = store.stateByKey(key);
	if (st) setCenter((st.x || 0) + 80, (st.y || 0) + 25, { zoom: Math.max(getViewport().zoom, 0.9), duration: 300 });
};

function addStateAtCentre() {
	const vp = getViewport();
	const rect = canvas.value ? canvas.value.getBoundingClientRect() : { width: 800, height: 600 };
	const x = (rect.width / 2 - vp.x) / vp.zoom - 70;
	const y = (rect.height / 2 - vp.y) / vp.zoom - 20;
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
	}
}

onMounted(() => document.addEventListener("keydown", onKey));
onBeforeUnmount(() => document.removeEventListener("keydown", onKey));
</script>

<template>
	<div class="pmwfb" :class="{ 'no-right': !s.rightOpen }">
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
					fit-view-on-init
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
					<Background pattern-color="#aaa" :gap="10" />
					<Panel position="top-left" class="pmwfb-toolbar">
						<template v-if="s.canWrite">
							<button class="btn btn-xs btn-default" @click="addStateAtCentre">+ {{ __("State") }}</button>
							<button class="btn btn-xs btn-default" @click="store.layout()">{{ __("Auto layout") }}</button>
							<button class="btn btn-xs btn-default" :disabled="!s.canUndo" :title="__('Undo (Ctrl+Z)')" @click="store.undo()">
								{{ __("Undo") }}
							</button>
							<button class="btn btn-xs btn-default" :disabled="!s.canRedo" :title="__('Redo (Ctrl+Y)')" @click="store.redo()">
								{{ __("Redo") }}
							</button>
							<button class="btn btn-xs btn-default" :disabled="!s.selection" @click="store.deleteSelection()">
								{{ __("Delete") }}
							</button>
							<button class="btn btn-xs btn-default" :disabled="!s.dirty" @click="store.reset()">
								{{ __("Discard") }}
							</button>
						</template>
						<span v-else class="ro">{{ __("Read only") }}</span>
						<button class="btn btn-xs btn-default" @click="fitView({ padding: 0.2 })">{{ __("Fit") }}</button>
					</Panel>
					<Panel position="top-right" class="pmwfb-toolbar">
						<button class="btn btn-xs btn-default" @click="s.rightOpen = !s.rightOpen">
							{{ s.rightOpen ? __("Hide panel") : __("Show panel") }}
						</button>
					</Panel>
					<Panel position="bottom-left" class="pmwfb-legend">
						<span class="lg draft">{{ __("Draft") }}</span>
						<span class="lg submitted">{{ __("Submitted") }}</span>
						<span class="lg cancelled">{{ __("Cancelled") }}</span>
						<span class="lg back">{{ __("sends back") }}</span>
						<span class="lg hint">{{ __("Drag from a state's dot to another state to add a route") }}</span>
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
	grid-template-columns: 320px minmax(0, 1fr) 380px;
	height: calc(100vh - var(--navbar-height, 48px) - var(--page-head-height, 64px) - 40px);
	min-height: 520px;
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-md);
	background: var(--fg-color);
	overflow: hidden;

	&.no-right {
		grid-template-columns: 320px minmax(0, 1fr);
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
}
.pmwfb-toolbar {
	display: flex;
	gap: 4px;
	flex-wrap: wrap;
	padding: 4px;
	border-radius: var(--border-radius);
	background: var(--fg-color);
	box-shadow: var(--shadow-sm);

	.ro {
		font-size: var(--text-xs);
		padding: 2px 6px;
		color: var(--text-muted);
	}
}
.pmwfb-legend {
	display: flex;
	gap: 8px;
	flex-wrap: wrap;
	align-items: center;
	font-size: var(--text-xs);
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
		border-radius: 50%;
		border: 1px solid var(--gray-600);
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
		border-radius: 0;
		height: 0;
		border: 0;
		border-top: 2px dashed var(--red-400, #f87171);
	}
	.lg.hint {
		color: var(--text-muted);
	}
	.lg.hint::before {
		display: none;
	}
}
</style>
