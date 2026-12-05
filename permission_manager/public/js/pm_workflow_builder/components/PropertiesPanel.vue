<!-- permission_manager/public/js/pm_workflow_builder/components/PropertiesPanel.vue
     The left panel: the workflow's own settings when nothing is selected, else the selected
     state or route. A state shows where the document can go from it and how it gets there,
     with its rarer settings folded away. A route lists its rows (one per approver /
     condition); rows generated from PM Approval Group are read-only, since the next rebuild
     would undo an edit made here. -->
<script setup>
import { computed, inject, ref, watch } from "vue";
import { DOC_STATUS, approverSummary, isBackRoute } from "../model.js";
import FieldList from "./FieldList.vue";
import ConditionBuilder from "./ConditionBuilder.vue";

const store = inject("store");
const s = store.state;

const HEADER_FIXED = ["workflow_name", "document_type", "workflow_state_field", "states", "transitions", "workflow_data"];
const LAYOUT = ["Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table", "Table MultiSelect", "Fold", "Heading"];

const headerFields = computed(() =>
	(frappe.get_meta("PM Workflow")?.fields || [])
		.filter((df) => !LAYOUT.includes(df.fieldtype) && !HEADER_FIXED.includes(df.fieldname))
		.map((df) => df.fieldname)
);

const selected = computed(() => {
	const sel = s.selection;
	if (!sel) return null;
	return sel.type === "state" ? store.stateByKey(sel.key) : store.routeByKey(sel.key);
});

const stateMain = ["state", "doc_status", "edit_permission_type", "allow_edit"];
const stateMore = [
	"is_optional_state",
	"avoid_status_override",
	"send_email",
	"next_action_email_template",
	"message",
	"update_field",
	"update_value",
	"company",
];
const stateAuto = ["notify_on_enter", "notify_recipients", "notify_creator", "sla_reminder_days", "sla_escalate_days", "sla_escalate_to"];

const stateOverrides = computed(() => ({
	doc_status: {
		fieldtype: "Select",
		options: DOC_STATUS.map((d) => ({ value: d.value, label: __(d.label) })),
		description: "",
	},
	update_field: {
		fieldtype: "Select",
		options: [""].concat(s.docFields.map((f) => f.fieldname)).join("\n"),
	},
	edit_permission_type: { reqd: 0 },
	allow_edit: { reqd: 0 },
}));

const rowMain = ["approver_type", "allowed", "use_approver_matrix", "matrix_level", "matrix_fallback_role"];
const rowFlags = [
	"priority",
	"allow_self_approval",
	"require_comment",
	"require_attachment",
	"is_return_for_correction",
	"send_email_to_creator",
	"company",
];

const stateOptions = computed(() =>
	s.states.map((x) => ({ value: x._key, label: x.state || __("(unnamed state)") }))
);

const isStart = computed(() => selected.value && s.states[0] && s.states[0]._key === selected.value._key);

const stateName = (key) => store.stateByKey(key)?.state || __("(unnamed state)");

// routes out of / into the selected state, forward ones first
const connections = computed(() => {
	if (s.selection?.type !== "state") return { into: [], out: [] };
	const key = s.selection.key;
	const item = (r, other) => ({ r, other: stateName(other), back: isBackRoute(r), who: approverSummary(r) });
	const order = (a, b) => a.back - b.back;
	return {
		out: s.routes.filter((r) => r.from === key).map((r) => item(r, r.to)).sort(order),
		into: s.routes.filter((r) => r.to === key && r.from !== key).map((r) => item(r, r.from)).sort(order),
	};
});

const newTarget = ref("");
watch(
	() => s.selection,
	() => (newTarget.value = "")
);
function addRouteHere() {
	if (!newTarget.value || !selected.value) return;
	store.addRoute(selected.value._key, newTarget.value);
	newTarget.value = "";
}

const routeLocked = computed(() => selected.value?.rows?.some((t) => +t.is_generated));

function approvalGroupLink() {
	frappe.set_route("List", "PM Approval Group");
}
</script>

<template>
	<div class="pmwfb-props">
		<!-- workflow -->
		<template v-if="!selected">
			<div class="title">{{ __("Workflow") }}</div>
			<div class="body">
				<div class="facts">
					<div><span class="text-muted">{{ __("Name") }}</span> {{ s.header.workflow_name }}</div>
					<div><span class="text-muted">{{ __("Document Type") }}</span> {{ s.header.document_type }}</div>
					<div><span class="text-muted">{{ __("State Field") }}</span> {{ s.header.workflow_state_field }}</div>
					<div>
						<span class="text-muted">{{ __("Size") }}</span>
						{{ __("{0} states, {1} routes, {2} rows", [s.states.length, s.routes.length, s.routes.reduce((n, r) => n + r.rows.length, 0)]) }}
					</div>
				</div>
				<p class="hint text-muted">
					{{ __("Click a state to see who acts there and where the document can go next. Click a route's label to change who can take it. To add a route, drag from a state's dot to another state, or use New route on a state.") }}
				</p>
				<FieldList
					doctype="PM Workflow"
					:fields="headerFields"
					:doc="s.header"
					doc-key="header"
					:read-only="!s.canWrite"
				/>
			</div>
		</template>

		<!-- state -->
		<template v-else-if="s.selection.type === 'state'">
			<div class="title">
				{{ __("State") }}
				<span v-if="isStart" class="badge">{{ __("Start") }}</span>
			</div>
			<div class="body">
				<FieldList
					doctype="PM Workflow Document State"
					:fields="stateMain"
					:doc="selected"
					:doc-key="selected._key + ':' + s.structure"
					:read-only="!s.canWrite"
					:overrides="stateOverrides"
					:structural="['state', 'doc_status']"
				/>

				<div class="group">{{ __("Where it can go from here") }}</div>
				<div v-if="!connections.out.length" class="text-muted small">
					{{ __("No route out: documents stop here.") }}
				</div>
				<div
					v-for="c in connections.out"
					:key="'o' + c.r.key"
					class="conn"
					:title="__('Edit this route')"
					@click="store.select({ type: 'route', key: c.r.key })"
				>
					<div class="line">
						<span class="act" :class="{ back: c.back }">{{ c.r.action || __("No action") }}</span>
						<span class="arrow">&rarr;</span>
						<span class="other">{{ c.other }}</span>
					</div>
					<div class="who">{{ c.who }}</div>
				</div>
				<div v-if="s.canWrite" class="add-route">
					<select v-model="newTarget" class="form-control input-xs">
						<option value="">{{ __("New route to...") }}</option>
						<option v-for="o in stateOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
					</select>
					<button class="btn btn-xs btn-default" :disabled="!newTarget" @click="addRouteHere">{{ __("Add") }}</button>
				</div>

				<div class="group">{{ __("How documents get here") }}</div>
				<div v-if="!connections.into.length" class="text-muted small">
					{{ isStart ? __("Documents start here.") : __("No route leads here.") }}
				</div>
				<div
					v-for="c in connections.into"
					:key="'i' + c.r.key"
					class="conn"
					:title="__('Edit this route')"
					@click="store.select({ type: 'route', key: c.r.key })"
				>
					<div class="line">
						<span class="other">{{ c.other }}</span>
						<span class="arrow">&rarr;</span>
						<span class="act" :class="{ back: c.back }">{{ c.r.action || __("No action") }}</span>
					</div>
					<div class="who">{{ c.who }}</div>
				</div>

				<details class="more section">
					<summary>{{ __("More settings") }}</summary>
					<FieldList
						doctype="PM Workflow Document State"
						:fields="stateMore"
						:doc="selected"
						:doc-key="selected._key + ':more:' + s.structure"
						:read-only="!s.canWrite"
						:overrides="stateOverrides"
						:structural="['is_optional_state']"
					/>
				</details>
				<details class="more section">
					<summary>{{ __("Notify and remind") }}</summary>
					<FieldList
						doctype="PM Workflow Document State"
						:fields="stateAuto"
						:doc="selected"
						:doc-key="selected._key + ':auto:' + s.structure"
						:read-only="!s.canWrite"
						:overrides="stateOverrides"
						:structural="['notify_on_enter', 'sla_reminder_days', 'sla_escalate_days']"
					/>
				</details>

				<div v-if="s.canWrite" class="actions">
					<button v-if="!isStart" class="btn btn-xs btn-default" @click="store.setStart(selected._key)">
						{{ __("Make it the start state") }}
					</button>
					<button class="btn btn-xs btn-danger" @click="store.removeState(selected._key)">
						{{ __("Delete state") }}
					</button>
				</div>
			</div>
		</template>

		<!-- route -->
		<template v-else>
			<div class="title">
				{{ __("Route") }}
				<span v-if="isBackRoute(selected)" class="badge back">{{ __("sends back") }}</span>
			</div>
			<div class="body">
				<div class="story">
					<span class="act" :class="{ back: isBackRoute(selected) }">{{ selected.action || __("No action") }}</span>
					{{ __("moves the document from") }}
					<a href="#" @click.prevent="store.select({ type: 'state', key: selected.from })">{{ stateName(selected.from) }}</a>
					{{ __("to") }}
					<a href="#" @click.prevent="store.select({ type: 'state', key: selected.to })">{{ stateName(selected.to) }}</a>.
				</div>
				<div v-if="routeLocked" class="alert-gen">
					{{ __("Rows marked generated come from PM Approval Group and are rebuilt from it; change them there.") }}
					<a href="#" @click.prevent="approvalGroupLink">{{ __("Open PM Approval Group") }}</a>
				</div>
				<FieldList
					:key="selected.key + ':action:' + s.structure"
					doctype="PM Workflow Transition"
					:fields="['action']"
					:doc="selected"
					:doc-key="selected.key + ':' + s.structure"
					:read-only="!s.canWrite || routeLocked"
					:structural="['action']"
				/>
				<div class="ends">
					<label class="text-muted small">{{ __("From") }}</label>
					<select
						class="form-control input-sm"
						:value="selected.from"
						:disabled="!s.canWrite || routeLocked"
						@change="store.rewire(selected, 'from', $event.target.value)"
					>
						<option v-for="o in stateOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
					</select>
					<label class="text-muted small">{{ __("To") }}</label>
					<select
						class="form-control input-sm"
						:value="selected.to"
						:disabled="!s.canWrite || routeLocked"
						@change="store.rewire(selected, 'to', $event.target.value)"
					>
						<option v-for="o in stateOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
					</select>
				</div>

				<div class="group">
					{{ __("Who can do it ({0} rows)", [selected.rows.length]) }}
				</div>
				<p class="hint text-muted">
					{{ __("Each row is one way through this route: an approver, and the condition under which they get it. The engine reads rows top to bottom.") }}
				</p>
				<div
					v-for="(row, i) in selected.rows"
					:key="row._key + ':' + s.structure"
					class="row-card"
					:class="{ gen: +row.is_generated }"
				>
					<div class="row-head">
						<span class="n">#{{ i + 1 }}</span>
						<span v-if="+row.is_generated" class="badge">{{ __("generated") }}</span>
						<span class="spacer"></span>
						<template v-if="s.canWrite">
							<button class="btn btn-xs btn-default" :title="__('Duplicate')" @click="store.addRow(selected, row)">
								{{ __("Copy") }}
							</button>
							<button
								v-if="!+row.is_generated"
								class="btn btn-xs btn-default"
								:title="__('Remove')"
								@click="store.removeRow(selected, row)"
							>
								&times;
							</button>
						</template>
					</div>
					<FieldList
						doctype="PM Workflow Transition"
						:fields="rowMain"
						:doc="row"
						:doc-key="row._key + ':' + s.structure"
						:read-only="!s.canWrite || !!+row.is_generated"
						:structural="['allowed', 'use_approver_matrix', 'matrix_level', 'is_return_for_correction']"
					/>
					<ConditionBuilder
						:key="row._key + ':cond:' + s.structure"
						:row="row"
						:read-only="!s.canWrite || !!+row.is_generated"
					/>
					<details class="more">
						<summary>{{ __("Options") }}</summary>
						<FieldList
							doctype="PM Workflow Transition"
							:fields="rowFlags"
							:doc="row"
							:doc-key="row._key + ':flags:' + s.structure"
							:read-only="!s.canWrite || !!+row.is_generated"
							:structural="['is_return_for_correction']"
						/>
					</details>
				</div>
				<div v-if="s.canWrite" class="actions">
					<button class="btn btn-xs btn-default" @click="store.addRow(selected)">+ {{ __("Add row") }}</button>
					<button v-if="!routeLocked" class="btn btn-xs btn-danger" @click="store.removeRoute(selected.key)">
						{{ __("Delete route") }}
					</button>
				</div>
			</div>
		</template>
	</div>
</template>

<style scoped>
.pmwfb-props {
	height: 100%;
	display: flex;
	flex-direction: column;
}
.title {
	font-size: var(--text-lg);
	font-weight: 600;
	padding: var(--padding-sm) var(--padding-md);
	border-bottom: 1px solid var(--border-color);
	display: flex;
	align-items: center;
	gap: 8px;
}
.body {
	padding: var(--padding-sm) var(--padding-md) var(--padding-lg);
	overflow-y: auto;
	flex: 1 1 auto;
}
.badge {
	font-size: 10px;
	font-weight: 600;
	padding: 1px 6px;
	border-radius: 8px;
	background: var(--gray-200);
	color: var(--text-color);
}
.badge.back {
	background: var(--bg-red, #fdecec);
	color: var(--red-600, #dc2626);
}
.facts {
	font-size: var(--text-sm);
	display: grid;
	gap: 2px;
	margin-bottom: var(--margin-sm);
}
.facts .text-muted {
	display: inline-block;
	min-width: 96px;
}
.hint {
	font-size: var(--text-xs);
	margin: 4px 0 10px;
}
.group {
	margin: 14px 0 6px;
	font-size: var(--text-xs);
	font-weight: 600;
	text-transform: uppercase;
	letter-spacing: 0.04em;
	color: var(--text-muted);
	border-bottom: 1px solid var(--border-color);
	padding-bottom: 3px;
}
.actions {
	display: flex;
	gap: 6px;
	flex-wrap: wrap;
	margin: 6px 0 10px;
}
.conn {
	font-size: var(--text-sm);
	padding: 5px 8px;
	margin-bottom: 4px;
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-md);
	cursor: pointer;
}
.conn:hover {
	background: var(--gray-50, #f9fafb);
	border-color: var(--gray-400, #c0c6cc);
}
.conn .line {
	display: flex;
	flex-wrap: wrap;
	align-items: center;
	gap: 5px;
}
.conn .arrow {
	color: var(--text-muted);
}
.conn .other {
	font-weight: 500;
}
.conn .who {
	margin-top: 2px;
	font-size: var(--text-xs);
	color: var(--text-muted);
}
.act {
	display: inline-block;
	padding: 0 7px;
	border-radius: 4px;
	background: var(--gray-600, #6b6b6b);
	color: #fff;
	font-size: var(--text-xs);
	line-height: 18px;
	white-space: nowrap;
}
.act.back {
	background: var(--red-500, #ef4444);
}
.add-route {
	display: flex;
	gap: 6px;
	margin: 6px 0 4px;
}
.story {
	font-size: var(--text-sm);
	line-height: 1.7;
	padding: 6px 8px;
	margin-bottom: 10px;
	border-radius: var(--border-radius-md);
	background: var(--gray-50, #f9fafb);
}
.story a {
	font-weight: 600;
}
details.section {
	margin-top: 12px;
	border-top: 1px solid var(--border-color);
	padding-top: 8px;
}
.ends {
	display: grid;
	grid-template-columns: auto 1fr;
	gap: 6px 8px;
	align-items: center;
	margin-bottom: 8px;
}
.ends label {
	margin: 0;
}
.row-card {
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-md);
	padding: 8px;
	margin-bottom: 10px;
	background: var(--fg-color);
}
.row-card.gen {
	background: var(--gray-50, #f9fafb);
}
.row-head {
	display: flex;
	align-items: center;
	gap: 6px;
	margin-bottom: 6px;
}
.row-head .n {
	font-weight: 600;
	font-size: var(--text-sm);
}
.row-head .spacer {
	flex: 1;
}
.more summary {
	cursor: pointer;
	font-size: var(--text-sm);
	color: var(--text-muted);
	margin-bottom: 6px;
}
.actions:last-child {
	margin-top: 16px;
}
.alert-gen {
	font-size: var(--text-xs);
	padding: 6px 8px;
	border-radius: var(--border-radius-sm);
	background: var(--bg-yellow, #fff8e1);
	margin-bottom: 8px;
}
</style>
