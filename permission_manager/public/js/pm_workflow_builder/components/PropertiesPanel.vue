<!-- permission_manager/public/js/pm_workflow_builder/components/PropertiesPanel.vue
     The left panel: the workflow's own settings when nothing is selected, else the selected
     state or route. A route lists its rows (one per approver / condition); rows generated from
     PM Approval Group are read-only, since the next rebuild would undo an edit made here. -->
<script setup>
import { computed, inject } from "vue";
import { DOC_STATUS, isBackRoute } from "../model.js";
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

const stateGroups = [
	["state", "doc_status", "edit_permission_type", "allow_edit", "is_optional_state", "avoid_status_override"],
	["send_email", "next_action_email_template", "message", "update_field", "update_value", "company"],
	["notify_on_enter", "notify_recipients", "notify_creator", "sla_reminder_days", "sla_escalate_days", "sla_escalate_to"],
];
const groupTitles = ["State", "On entering", "Automation"];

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

const connections = computed(() => {
	if (s.selection?.type !== "state") return { into: [], out: [] };
	const key = s.selection.key;
	const name = (k) => store.stateByKey(k)?.state || "?";
	return {
		into: s.routes.filter((r) => r.to === key && r.from !== key).map((r) => ({ r, label: `${name(r.from)} → ${r.action || "?"}` })),
		out: s.routes.filter((r) => r.from === key).map((r) => ({ r, label: `${r.action || "?"} → ${name(r.to)}` })),
	};
});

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
					{{ __("Select a state or a route on the canvas to edit it. Drag from a state's edge dot to another state to add a route.") }}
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
				<div v-if="s.canWrite" class="actions">
					<button v-if="!isStart" class="btn btn-xs btn-default" @click="store.setStart(selected._key)">
						{{ __("Make it the start state") }}
					</button>
					<button class="btn btn-xs btn-danger" @click="store.removeState(selected._key)">
						{{ __("Delete state") }}
					</button>
				</div>
				<template v-for="(group, gi) in stateGroups" :key="gi">
					<div class="group">{{ __(groupTitles[gi]) }}</div>
					<FieldList
						doctype="PM Workflow Document State"
						:fields="group"
						:doc="selected"
						:doc-key="selected._key + ':' + s.structure"
						:read-only="!s.canWrite"
						:overrides="stateOverrides"
						:structural="['state', 'doc_status', 'notify_on_enter', 'sla_reminder_days', 'sla_escalate_days', 'is_optional_state']"
					/>
				</template>
				<div class="group">{{ __("Routes") }}</div>
				<div v-if="!connections.into.length && !connections.out.length" class="text-muted small">
					{{ __("No route touches this state.") }}
				</div>
				<div v-for="c in connections.into" :key="'i' + c.r.key" class="conn" @click="store.select({ type: 'route', key: c.r.key })">
					<span class="dir">{{ __("in") }}</span> {{ c.label }}
				</div>
				<div v-for="c in connections.out" :key="'o' + c.r.key" class="conn" @click="store.select({ type: 'route', key: c.r.key })">
					<span class="dir out">{{ __("out") }}</span> {{ c.label }}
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
	padding: 3px 6px;
	border-radius: var(--border-radius-sm);
	cursor: pointer;
}
.conn:hover {
	background: var(--gray-100);
}
.dir {
	display: inline-block;
	min-width: 28px;
	font-size: 10px;
	text-transform: uppercase;
	color: var(--text-muted);
}
.dir.out {
	color: var(--blue-600, #2563eb);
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
.alert-gen {
	font-size: var(--text-xs);
	padding: 6px 8px;
	border-radius: var(--border-radius-sm);
	background: var(--bg-yellow, #fff8e1);
	margin-bottom: 8px;
}
</style>
